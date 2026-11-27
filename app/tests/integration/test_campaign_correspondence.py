"""Письма массовой рассылки под учётом канцелярии (ТЗ 2.1 и 2.4).

ТЗ требует, чтобы уникальный идентификатор получало КАЖДОЕ обрабатываемое
письмо, а письмо авторассылки ещё и фиксировалось в журнале со статусом
доставки. До этих тестов рассылка шла мимо канцелярии: номера присваивались
только письмам, отправленным по одному из раздела «Письма».
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbmail.core.config import get_settings
from cbmail.db.models import Correspondence, CorrespondenceEvent
from cbmail.domain.correspondence import reply_link
from cbmail.domain.correspondence.events import EventType
from cbmail.services import campaign_sender
from cbmail.services import correspondence as corr_svc
from cbmail.smtp.sender import SmtpRecipientError

NOW = datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc)


class RecordingSmtp:
    """Заглушка SMTP, запоминающая сами письма, а не только адреса."""

    def __init__(self, fail_for: dict[str, Exception] | None = None) -> None:
        self.messages: list[tuple[object, str]] = []
        self.fail_for = fail_for or {}

    def __call__(self, credentials: object) -> RecordingSmtp:
        return self

    def __enter__(self) -> RecordingSmtp:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def send(self, message: object, to: str) -> None:
        if to in self.fail_for:
            raise self.fail_for[to]
        self.messages.append((message, to))


@pytest.fixture
def correspondence_on(monkeypatch: pytest.MonkeyPatch):
    """Включить канцелярию в обоих модулях, которые читают настройки.

    Оба держат собственную ссылку на ``get_settings`` (импорт по имени), так
    что подменять приходится в каждом, а не один раз в ``cbmail.core.config``.
    """
    settings = get_settings().model_copy(
        update={"correspondence_enabled": True, "correspondence_prefix": "NIIPP"}
    )
    monkeypatch.setattr(campaign_sender, "get_settings", lambda: settings)
    monkeypatch.setattr(corr_svc, "get_settings", lambda: settings)
    return settings


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> RecordingSmtp:
    fake = RecordingSmtp()
    monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
    return fake


def _send(db: Session, campaign_id: int):
    return campaign_sender.send_campaign(
        db, campaign_id, sleep=lambda _: None, now=lambda: NOW
    )


def test_every_letter_gets_its_own_number(
    db: Session, make_campaign, smtp: RecordingSmtp, correspondence_on
) -> None:
    campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")

    _send(db, campaign.id)

    rows = db.execute(select(Correspondence).order_by(Correspondence.sequence)).scalars().all()
    assert [r.reg_number for r in rows] == [
        "ИСХ-2026-000001",
        "ИСХ-2026-000002",
        "ИСХ-2026-000003",
    ]
    assert {r.to_email for r in rows} == {"a@x.ru", "b@x.ru", "c@x.ru"}
    # Письмо привязано к кампании, а не висит само по себе.
    assert {r.campaign_id for r in rows} == {campaign.id}


def test_letter_carries_reply_link(
    db: Session, make_campaign, smtp: RecordingSmtp, correspondence_on
) -> None:
    campaign = make_campaign(recipient_emails="partner@x.ru")

    _send(db, campaign.id)

    record = db.execute(select(Correspondence)).scalar_one()
    message, _ = smtp.messages[0]
    assert message.headers["Message-ID"] == f"<{record.tracking_id}@example.com>"
    assert message.headers[reply_link.HEADER_REG_NUMBER] == record.reg_number
    assert f"[#{record.tracking_id}]" in message.subject

    # Ответ на это письмо должен найти исходное — ради этого всё и делается.
    original = corr_svc.match_incoming_reply(
        db,
        headers={"In-Reply-To": message.headers["Message-ID"]},
        subject="Re: " + message.subject,
    )
    assert original is not None and original.id == record.id


def test_registration_number_reaches_the_letter(
    db: Session, make_campaign, smtp: RecordingSmtp, correspondence_on
) -> None:
    # Переменная {{номер}} — это и есть «номер документа» из ТЗ 2.4. Она
    # обязывает регистрировать письмо ДО подстановок: номер, присвоенный после
    # отправки, в самом письме уже не окажется.
    campaign = make_campaign(
        subject="Запрос {{номер}}",
        message="<p>Исх. {{номер}} от {{дата}}</p>",
        recipient_emails="partner@x.ru",
    )

    _send(db, campaign.id)

    record = db.execute(select(Correspondence)).scalar_one()
    message, _ = smtp.messages[0]
    assert record.reg_number in message.subject
    assert record.reg_number in message.html_body
    assert "31.07.2026" in message.html_body
    # В журнале тема хранится в том же виде, что ушла получателю.
    assert record.subject == f"Запрос {record.reg_number}"


def test_journal_records_delivery_status(
    db: Session, make_campaign, monkeypatch, correspondence_on
) -> None:
    failing = RecordingSmtp(
        fail_for={"bad@x.ru": SmtpRecipientError("ящик не существует", permanent=True)}
    )
    monkeypatch.setattr(campaign_sender, "SmtpSession", failing)
    campaign = make_campaign(recipient_emails="good@x.ru, bad@x.ru")

    _send(db, campaign.id)

    by_address = {
        r.to_email: r for r in db.execute(select(Correspondence)).scalars().all()
    }
    events = db.execute(select(CorrespondenceEvent)).scalars().all()
    types = {
        (e.tracking_id, e.type)
        for e in events
        if e.type in {EventType.SENT.value, EventType.DELIVERY_FAILED.value}
    }
    assert (by_address["good@x.ru"].tracking_id, EventType.SENT.value) in types
    assert (by_address["bad@x.ru"].tracking_id, EventType.DELIVERY_FAILED.value) in types


def test_nothing_registered_while_correspondence_is_off(
    db: Session, make_campaign, smtp: RecordingSmtp
) -> None:
    # Установка обычной рассылки не должна менять поведение: ни записей, ни
    # служебных заголовков в письмах.
    campaign = make_campaign(recipient_emails="a@x.ru")

    _send(db, campaign.id)

    assert db.execute(select(Correspondence)).scalars().all() == []
    message, _ = smtp.messages[0]
    assert reply_link.HEADER_TRACKING_ID not in message.headers


def test_registration_failure_does_not_stop_the_mailing(
    db: Session, make_campaign, smtp: RecordingSmtp, correspondence_on, monkeypatch
) -> None:
    # Канцелярия — учёт поверх отправки. Если учёт сломался, письмо всё равно
    # должно уйти: «не учтено» лучше, чем «не отправлено».
    def boom(*args: object, **kwargs: object):
        raise RuntimeError("журнал недоступен")

    monkeypatch.setattr(corr_svc, "register_outgoing", boom)
    campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")

    result = _send(db, campaign.id)

    assert result.sent == 2
    assert [to for _, to in smtp.messages] == ["a@x.ru", "b@x.ru"]
