"""Приём входящей почты в канцелярию (ТЗ 2.1-ВХ и 2.7).

Один проход: взять непрочитанные письма из ящика, поставить каждое на учёт с
номером ``ВХ-ГГГГ-NNNNNN`` и, если письмо — ответ на наше, привязать его к
исходному и закрыть срок ответа.

Почему это нужно именно так. Мета-ссылка (ТЗ 2.7) живёт в заголовках нашего
исходящего письма; распознать ответ может только тот, кто читает входящие.
Пока входящих в системе не было, вся эта машинерия работала вхолостую: токен в
письма ставился, а сопоставлять его было не с чем.

Отметка «прочитано» ставится ПОСЛЕ успешной записи в базу. Поэтому письмо, на
котором проход упал, разберётся при следующем заходе, а не потеряется.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbmail.core.config import get_settings
from cbmail.db.models import Correspondence
from cbmail.domain.correspondence import reply_link
from cbmail.services import correspondence as corr_svc
from cbmail.smtp.reader import (
    DEFAULT_BATCH,
    ImapCredentials,
    ImapMailbox,
    IncomingMessage,
    Mailbox,
    MailboxError,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PollResult:
    registered: int = 0   # входящих поставлено на учёт
    linked: int = 0       # из них привязано к нашим исходящим
    skipped: int = 0      # уже были на учёте
    failed: int = 0       # не удалось разобрать


def mailbox_from_settings() -> Mailbox | None:
    """Ящик из конфигурации. ``None`` — приём не настроен.

    Отсутствие настроек не ошибка: до получения доступа к Zimbra Заказчика
    система работает только на отправку, и ругаться на это каждую минуту в
    журнале незачем.
    """
    settings = get_settings()
    credentials = ImapCredentials(
        host=settings.correspondence_imap_host,
        port=settings.correspondence_imap_port,
        username=settings.correspondence_imap_user,
        password=settings.correspondence_imap_password,
        use_ssl=settings.correspondence_imap_ssl,
        folder=settings.correspondence_imap_folder,
    )
    return ImapMailbox(credentials) if credentials.configured else None


def poll(
    session: Session,
    mailbox: Mailbox | None = None,
    *,
    limit: int = DEFAULT_BATCH,
    now: datetime | None = None,
) -> PollResult:
    """Разобрать непрочитанные письма из ящика."""
    if not get_settings().correspondence_enabled:
        return PollResult()

    mailbox = mailbox or mailbox_from_settings()
    if mailbox is None:
        return PollResult()

    now = now or datetime.now(timezone.utc)
    try:
        messages = mailbox.fetch_unseen(limit)
    except MailboxError as exc:
        logger.warning("Входящую почту прочитать не удалось: %s", exc)
        return PollResult(failed=1)

    result = PollResult()
    for message in messages:
        outcome = _ingest(session, message, now=now)
        result = PollResult(
            registered=result.registered + outcome.registered,
            linked=result.linked + outcome.linked,
            skipped=result.skipped + outcome.skipped,
            failed=result.failed + outcome.failed,
        )
        if outcome.failed:
            continue
        # Только теперь письмо можно считать разобранным.
        try:
            mailbox.mark_seen(message.uid)
        except MailboxError as exc:
            # Запись в базе уже есть. Повторную регистрацию того же письма
            # отсечёт проверка по Message-ID на следующем заходе.
            logger.warning("Письмо %s не отмечено прочитанным: %s", message.uid, exc)
    return result


def _ingest(session: Session, message: IncomingMessage, *, now: datetime) -> PollResult:
    """Поставить на учёт одно письмо. Сбой на нём не останавливает остальные."""
    try:
        if _already_registered(session, message):
            return PollResult(skipped=1)

        # Сначала ищем, на какое наше письмо это ответ: найденный токен станет
        # частью записи входящего, а не будет проставлен ей задним числом.
        tracking_id = reply_link.extract_tracking_id(message.headers, message.subject)

        corr_svc.register_incoming(
            session,
            from_email=message.from_email,
            to_email=message.to_email,
            subject=message.subject,
            message_id=message.message_id,
            in_reply_to_tracking_id=tracking_id,
            actor="imap",
            now=now,
        )
        original = corr_svc.match_incoming_reply(
            session,
            headers=message.headers,
            subject=message.subject,
            from_email=message.from_email,
            actor="imap",
            now=now,
        )
        session.commit()
        return PollResult(registered=1, linked=1 if original is not None else 0)
    except Exception:
        session.rollback()
        logger.exception("Входящее письмо %s разобрать не удалось", message.uid)
        return PollResult(failed=1)


def _already_registered(session: Session, message: IncomingMessage) -> bool:
    """Не разбирали ли это письмо раньше.

    Проверка по ``Message-ID`` нужна, потому что отметка «прочитано» ставится
    после записи и может не поставиться: без этой проверки один сбой сети
    приводил бы к повторной регистрации письма с новым номером при каждом
    следующем заходе.

    Письмо без ``Message-ID`` (бывает у самописных рассыльщиков) проверить
    нечем — такое разбираем как новое: лишний номер лучше потерянного письма.
    """
    if not message.message_id:
        return False
    found = session.execute(
        select(Correspondence.id)
        .where(Correspondence.source_message_id == message.message_id)
        .limit(1)
    ).scalar_one_or_none()
    return found is not None
