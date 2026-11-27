"""Чтение входящей почты по IMAP (ТЗ 3.2).

Зеркало :mod:`cbmail.smtp.sender`: там отправка, здесь приём. Из трёх способов
интеграции, перечисленных в ТЗ 3.2 (штатный API Zimbra, IMAP/SMTP, прямой
доступ к БД почтового сервера), выбран IMAP — он не требует административного
доступа к внутренностям Zimbra и работает одинаково на любом почтовом сервере,
если Заказчик позже решит сменить его.

Разделение ролей такое же, как у отправки: этот модуль ТОЛЬКО достаёт письма и
превращает их в :class:`IncomingMessage`. Что с ними делать — регистрировать,
привязывать к исходящим, писать в журнал — решает
:mod:`cbmail.services.mailbox_reader`, и именно поэтому его можно проверить
тестами на :class:`FakeMailbox`, без живого сервера.
"""

from __future__ import annotations

import email
import imaplib
import logging
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import Message
from typing import Protocol

logger = logging.getLogger(__name__)

DEFAULT_IMAP_PORT = 993
DEFAULT_TIMEOUT = 30

#: Сколько писем разбираем за один заход. Предел нужен не ради памяти, а ради
#: времени: обход почты идёт в том же минутном тике, что и диспетчер рассылок,
#: и затянувшийся разбор задержал бы отправку.
DEFAULT_BATCH = 50


class MailboxError(Exception):
    """Не удалось прочитать почту. Всегда временная: сеть может восстановиться."""


@dataclass(frozen=True, slots=True)
class ImapCredentials:
    host: str
    username: str
    password: str
    port: int = DEFAULT_IMAP_PORT
    use_ssl: bool = True
    folder: str = "INBOX"
    timeout: int = DEFAULT_TIMEOUT

    @property
    def configured(self) -> bool:
        return bool(self.host and self.username)


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    """Входящее письмо в том виде, в каком оно нужно канцелярии."""

    uid: str
    message_id: str
    subject: str
    from_email: str
    to_email: str
    headers: dict[str, str] = field(default_factory=dict)


class Mailbox(Protocol):
    """Источник входящих писем.

    Канцелярия работает через этот интерфейс, поэтому её логику можно проверить
    на поддельном ящике — без Zimbra, которой у нас пока нет.
    """

    def fetch_unseen(self, limit: int = DEFAULT_BATCH) -> list[IncomingMessage]: ...

    def mark_seen(self, uid: str) -> None: ...


def parse_message(uid: str, raw: bytes) -> IncomingMessage:
    """Разобрать сырое письмо. Чистая функция — проверяется без сети."""
    parsed = email.message_from_bytes(raw)
    headers = {str(name): _decode(value) for name, value in parsed.items()}
    return IncomingMessage(
        uid=uid,
        message_id=_decode(parsed.get("Message-ID")),
        subject=_decode(parsed.get("Subject")),
        from_email=_address(parsed, "From"),
        to_email=_address(parsed, "To"),
        headers=headers,
    )


def _decode(value: object) -> str:
    """Привести заголовок к обычной строке.

    Тема и имена в письмах приезжают в MIME-кодировке
    (``=?utf-8?B?...?=``); без раскодирования в журнале канцелярии вместо темы
    была бы эта абракадабра.
    """
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except (UnicodeDecodeError, LookupError, ValueError):
        # Битая кодировка в заголовке — не повод терять письмо целиком.
        return str(value).strip()


def _address(message: Message, header: str) -> str:
    """Голый адрес из заголовка вида ``Иван <ivan@x.ru>``."""
    raw = _decode(message.get(header))
    if "<" in raw and ">" in raw:
        return raw[raw.rfind("<") + 1 : raw.rfind(">")].strip()
    return raw


@dataclass
class ImapMailbox:
    """Чтение через IMAP. Единственное место, которому нужен живой сервер."""

    credentials: ImapCredentials

    def fetch_unseen(self, limit: int = DEFAULT_BATCH) -> list[IncomingMessage]:
        with self._connect() as imap:
            # Ищем непрочитанные, а не «все с прошлого раза»: отметка
            # «прочитано» ставится нами же после успешной регистрации, поэтому
            # письмо, на котором мы упали, разберётся при следующем заходе.
            status, data = imap.search(None, "UNSEEN")
            if status != "OK":
                raise MailboxError(f"Поиск писем не удался: {status}")

            uids = (data[0] or b"").split()[:limit]
            messages: list[IncomingMessage] = []
            for uid in uids:
                # BODY.PEEK вместо BODY: обычное чтение само ставит «прочитано»,
                # и письмо, не дошедшее до регистрации, молча пропало бы.
                status, payload = imap.fetch(uid, "(BODY.PEEK[])")
                if status != "OK" or not payload or not isinstance(payload[0], tuple):
                    logger.warning("Письмо %s не прочитано: %s", uid, status)
                    continue
                messages.append(parse_message(uid.decode(), payload[0][1]))
            return messages

    def mark_seen(self, uid: str) -> None:
        with self._connect() as imap:
            imap.store(uid.encode(), "+FLAGS", "\\Seen")

    @contextmanager
    def _connect(self) -> Iterator[imaplib.IMAP4]:
        creds = self.credentials
        try:
            if creds.use_ssl:
                imap: imaplib.IMAP4 = imaplib.IMAP4_SSL(
                    creds.host,
                    creds.port,
                    ssl_context=ssl.create_default_context(),
                    timeout=creds.timeout,
                )
            else:
                imap = imaplib.IMAP4(creds.host, creds.port, timeout=creds.timeout)
            imap.login(creds.username, creds.password)
            imap.select(creds.folder)
        except (imaplib.IMAP4.error, OSError) as exc:
            raise MailboxError(f"Почтовый сервер недоступен: {exc}") from exc

        try:
            yield imap
        finally:
            # Закрываем молча: сервер мог отвалиться сам, и жаловаться на это
            # поверх уже случившейся ошибки нечего.
            with suppress(imaplib.IMAP4.error, OSError):
                imap.close()
            with suppress(imaplib.IMAP4.error, OSError):
                imap.logout()


@dataclass
class FakeMailbox:
    """Поддельный ящик для тестов и локального прогона без Zimbra."""

    messages: list[IncomingMessage] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)

    def fetch_unseen(self, limit: int = DEFAULT_BATCH) -> list[IncomingMessage]:
        return [m for m in self.messages if m.uid not in self.seen][:limit]

    def mark_seen(self, uid: str) -> None:
        self.seen.append(uid)
