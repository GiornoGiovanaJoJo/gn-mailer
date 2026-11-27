"""Приём входящей почты: разбор письма и постановка на учёт (ТЗ 2.1-ВХ, 2.7).

Живой Zimbra для этого не нужен и его у нас пока нет: разбор письма — чистая
функция, а приём работает через поддельный ящик. Непроверенным остаётся только
сетевой слой IMAP, который подключается на стенде Заказчика.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbmail.core.config import get_settings
from cbmail.db.models import Correspondence
from cbmail.domain.correspondence.events import EventType
from cbmail.services import correspondence as svc
from cbmail.services import mailbox_reader
from cbmail.smtp.reader import FakeMailbox, IncomingMessage, MailboxError, parse_message

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def correspondence_on(monkeypatch: pytest.MonkeyPatch):
    settings = get_settings().model_copy(
        update={"correspondence_enabled": True, "correspondence_prefix": "NIIPP"}
    )
    monkeypatch.setattr(svc, "get_settings", lambda: settings)
    monkeypatch.setattr(mailbox_reader, "get_settings", lambda: settings)
    return settings


def _incoming(**overrides) -> IncomingMessage:
    base = {
        "uid": "1",
        "message_id": "<abc@partner.ru>",
        "subject": "Коммерческое предложение",
        "from_email": "ivan@partner.ru",
        "to_email": "info@niipp.ru",
        "headers": {"From": "ivan@partner.ru", "Message-ID": "<abc@partner.ru>"},
    }
    base.update(overrides)
    return IncomingMessage(**base)  # type: ignore[arg-type]


# --- Разбор письма -----------------------------------------------------------


class TestParsing:
    def test_plain_headers(self) -> None:
        raw = (
            b"From: ivan@partner.ru\r\n"
            b"To: info@niipp.ru\r\n"
            b"Subject: Zapros\r\n"
            b"Message-ID: <abc@partner.ru>\r\n\r\n"
            b"text"
        )
        message = parse_message("7", raw)
        assert message.uid == "7"
        assert message.from_email == "ivan@partner.ru"
        assert message.subject == "Zapros"
        assert message.message_id == "<abc@partner.ru>"

    def test_display_name_is_stripped_from_address(self) -> None:
        raw = b'From: "Ivan Petrov" <ivan@partner.ru>\r\nSubject: x\r\n\r\n'
        assert parse_message("1", raw).from_email == "ivan@partner.ru"

    def test_encoded_subject_is_decoded(self) -> None:
        # Без раскодирования в журнале канцелярии вместо темы была бы
        # абракадабра вида =?utf-8?B?...?=
        raw = b"Subject: =?utf-8?B?0JfQsNC/0YDQvtGB?=\r\nFrom: a@x.ru\r\n\r\n"
        assert parse_message("1", raw).subject == "Запрос"

    def test_broken_encoding_does_not_lose_the_letter(self) -> None:
        raw = b"Subject: =?unknown-charset?B?1234?=\r\nFrom: a@x.ru\r\n\r\n"
        message = parse_message("1", raw)
        assert message.from_email == "a@x.ru"  # письмо разобрано, тема как есть


# --- Постановка на учёт ------------------------------------------------------


class TestIngest:
    def test_incoming_gets_its_own_numbering(self, db: Session, correspondence_on) -> None:
        box = FakeMailbox(messages=[_incoming(), _incoming(uid="2", message_id="<two@x.ru>")])

        result = mailbox_reader.poll(db, box, now=NOW)

        assert result.registered == 2
        rows = db.execute(
            select(Correspondence).order_by(Correspondence.sequence)
        ).scalars().all()
        # Нумерация входящих своя, не продолжает исходящие.
        assert [r.reg_number for r in rows] == ["ВХ-2026-000001", "ВХ-2026-000002"]
        assert box.seen == ["1", "2"]

    def test_incoming_and_outgoing_numbers_do_not_collide(
        self, db: Session, correspondence_on
    ) -> None:
        svc.register_outgoing(
            db, from_email="info@niipp.ru", to_email="a@x.ru", subject="s", now=NOW
        )
        db.commit()

        mailbox_reader.poll(db, FakeMailbox(messages=[_incoming()]), now=NOW)

        numbers = {
            r.reg_number for r in db.execute(select(Correspondence)).scalars().all()
        }
        assert numbers == {"ИСХ-2026-000001", "ВХ-2026-000001"}

    def test_reply_is_linked_to_our_letter(self, db: Session, correspondence_on) -> None:
        sent = svc.register_outgoing(
            db,
            from_email="info@niipp.ru",
            to_email="ivan@partner.ru",
            subject="Запрос цен",
            deadline_rules=[svc.deadlines.DeadlineRule(hours=48)],
            now=NOW,
        )
        db.commit()
        token = sent.correspondence.tracking_id

        answered_at = NOW + timedelta(hours=2)
        result = mailbox_reader.poll(
            db,
            FakeMailbox(
                messages=[
                    _incoming(
                        headers={"In-Reply-To": sent.headers["Message-ID"]},
                        subject="Re: Запрос цен",
                    )
                ]
            ),
            now=answered_at,
        )

        assert result.linked == 1
        db.expire_all()
        incoming = db.execute(
            select(Correspondence).where(Correspondence.direction == "ВХ")
        ).scalar_one()
        assert incoming.in_reply_to_tracking_id == token
        # Срок ответа по исходному письму закрыт фактом ответа.
        original = svc.find_by_tracking_id(db, token)
        assert original is not None
        assert original.deadline_status == "получен"
        assert [r.id for r in svc.replies_to(db, token)] == [incoming.id]

    def test_unrelated_letter_is_registered_but_not_linked(
        self, db: Session, correspondence_on
    ) -> None:
        result = mailbox_reader.poll(
            db,
            FakeMailbox(messages=[_incoming(headers={"In-Reply-To": "<x@gmail.com>"})]),
            now=NOW,
        )
        assert result.registered == 1 and result.linked == 0

    def test_contact_is_matched_by_sender(self, db: Session, correspondence_on) -> None:
        db.add(
            svc.ContactCard(
                card_id="K-1", title="ООО Партнёр", email="ivan@partner.ru", domain="partner.ru"
            )
        )
        db.commit()

        mailbox_reader.poll(db, FakeMailbox(messages=[_incoming()]), now=NOW)

        incoming = db.execute(select(Correspondence)).scalar_one()
        assert incoming.contact_card_id == "K-1"


class TestResilience:
    def test_letter_is_not_registered_twice(self, db: Session, correspondence_on) -> None:
        # Отметка «прочитано» ставится после записи и может не поставиться.
        # Тогда следующий заход обязан узнать письмо, а не выдать второй номер.
        message = _incoming()
        box = FakeMailbox(messages=[message])
        mailbox_reader.poll(db, box, now=NOW)

        box.seen.clear()
        second = mailbox_reader.poll(db, box, now=NOW)

        assert second.skipped == 1 and second.registered == 0
        assert len(db.execute(select(Correspondence)).scalars().all()) == 1

    def test_unreadable_mailbox_does_not_raise(self, db: Session, correspondence_on) -> None:
        class Broken:
            def fetch_unseen(self, limit: int = 50):
                raise MailboxError("сервер недоступен")

            def mark_seen(self, uid: str) -> None:
                pass

        result = mailbox_reader.poll(db, Broken(), now=NOW)
        assert result == mailbox_reader.PollResult(failed=1)

    def test_unmarked_letter_keeps_its_record(self, db: Session, correspondence_on) -> None:
        # Запись уже в базе; невозможность отметить письмо прочитанным не
        # должна откатывать регистрацию.
        class HalfBroken(FakeMailbox):
            def mark_seen(self, uid: str) -> None:
                raise MailboxError("отметка не прошла")

        result = mailbox_reader.poll(db, HalfBroken(messages=[_incoming()]), now=NOW)

        assert result.registered == 1
        assert db.execute(select(Correspondence)).scalar_one().reg_number == "ВХ-2026-000001"

    def test_nothing_happens_while_correspondence_is_off(self, db: Session) -> None:
        box = FakeMailbox(messages=[_incoming()])
        assert mailbox_reader.poll(db, box, now=NOW) == mailbox_reader.PollResult()
        assert box.seen == []

    def test_registration_event_mentions_the_source(
        self, db: Session, correspondence_on
    ) -> None:
        mailbox_reader.poll(db, FakeMailbox(messages=[_incoming()]), now=NOW)

        incoming = db.execute(select(Correspondence)).scalar_one()
        events = svc.CorrespondenceEvent
        rows = db.execute(
            select(events).where(events.correspondence_id == incoming.id)
        ).scalars().all()
        registered = next(e for e in rows if e.type == EventType.REGISTERED.value)
        assert "abc@partner.ru" in registered.payload
