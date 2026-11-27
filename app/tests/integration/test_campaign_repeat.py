"""Периодическая рассылка от запуска до запуска (ТЗ 2.4).

Тонкое место не в расчёте даты (он покрыт отдельно), а в том, что «кому уже
отправлено» считается по журналу кампании: без разделения на проходы второй
запуск нашёл бы всех получателей обслуженными и ушёл бы впустую.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from cbmail.db.models import Campaign
from cbmail.domain.campaign import CampaignStatus
from cbmail.services import campaign_sender

UTC = timezone.utc
NOW = datetime(2026, 10, 21, 9, 30, tzinfo=UTC)


class FakeSmtp:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def __call__(self, credentials: object) -> FakeSmtp:
        return self

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def send(self, message: object, to: str) -> None:
        self.sent.append(to)


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> FakeSmtp:
    fake = FakeSmtp()
    monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
    return fake


def _send(db: Session, campaign_id: int, at: datetime):
    return campaign_sender.send_campaign(
        db, campaign_id, sleep=lambda _: None, now=lambda: at
    )


def _refresh(db: Session, campaign_id: int) -> Campaign:
    db.expire_all()
    campaign = db.get(Campaign, campaign_id)
    assert campaign is not None
    return campaign


def _scheduled(db: Session, campaign_id: int) -> datetime:
    """Время следующего запуска, приведённое к UTC.

    SQLite не хранит зону, поэтому читается наивное время; в проде колонка
    ``timestamptz`` и зона на месте. Сравниваем по значению, а не по типу.
    """
    value = _refresh(db, campaign_id).scheduled_time
    assert value is not None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def test_daily_campaign_is_rescheduled_after_sending(
    db: Session, make_campaign, smtp: FakeSmtp
) -> None:
    campaign = make_campaign(
        recipient_emails="a@x.ru, b@x.ru",
        scheduled_time=NOW,
        repeat_rule="daily",
        repeat_start_at=NOW,
    )

    _send(db, campaign.id, NOW)

    refreshed = _refresh(db, campaign.id)
    assert refreshed.status == CampaignStatus.SCHEDULED.value
    assert _scheduled(db, campaign.id) == NOW + timedelta(days=1)
    assert refreshed.repeat_cycle == 1
    # Счётчики обнулены: следующий запуск не должен начинаться с чужой
    # статистикой.
    assert refreshed.sent_count == 0


def test_second_run_sends_to_everyone_again(
    db: Session, make_campaign, smtp: FakeSmtp
) -> None:
    campaign = make_campaign(
        recipient_emails="a@x.ru, b@x.ru",
        scheduled_time=NOW,
        repeat_rule="daily",
        repeat_start_at=NOW,
    )

    _send(db, campaign.id, NOW)
    assert smtp.sent == ["a@x.ru", "b@x.ru"]

    tomorrow = NOW + timedelta(days=1)
    _send(db, campaign.id, tomorrow)

    assert smtp.sent == ["a@x.ru", "b@x.ru", "a@x.ru", "b@x.ru"]
    assert _refresh(db, campaign.id).repeat_cycle == 2


def test_one_off_campaign_stays_sent(db: Session, make_campaign, smtp: FakeSmtp) -> None:
    campaign = make_campaign(recipient_emails="a@x.ru", scheduled_time=NOW)

    _send(db, campaign.id, NOW)

    refreshed = _refresh(db, campaign.id)
    assert refreshed.status == CampaignStatus.SENT.value
    assert refreshed.repeat_cycle == 0


def test_repeats_stop_after_the_end_date(
    db: Session, make_campaign, smtp: FakeSmtp
) -> None:
    campaign = make_campaign(
        recipient_emails="a@x.ru",
        scheduled_time=NOW,
        repeat_rule="daily",
        repeat_start_at=NOW,
        repeat_until=NOW + timedelta(hours=1),
    )

    _send(db, campaign.id, NOW)

    refreshed = _refresh(db, campaign.id)
    assert refreshed.status == CampaignStatus.SENT.value
    assert _scheduled(db, campaign.id) == NOW  # время последнего запуска сохранено


def test_monthly_campaign_keeps_the_day_of_month(
    db: Session, make_campaign, smtp: FakeSmtp
) -> None:
    start = datetime(2026, 1, 31, 9, 0, tzinfo=UTC)
    campaign = make_campaign(
        recipient_emails="a@x.ru",
        scheduled_time=start,
        repeat_rule="monthly",
        repeat_start_at=start,
    )

    _send(db, campaign.id, start)
    assert _scheduled(db, campaign.id) == datetime(2026, 2, 28, 9, 0, tzinfo=UTC)

    _send(db, campaign.id, datetime(2026, 2, 28, 9, 0, tzinfo=UTC))
    # Вернулись на 31-е, а не остались 28-го.
    assert _scheduled(db, campaign.id) == datetime(2026, 3, 31, 9, 0, tzinfo=UTC)
