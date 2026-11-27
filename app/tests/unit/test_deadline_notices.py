"""Сроки ответа: правила, пересчёт статусов и уведомления (ТЗ 2.6).

До этих изменений домен умел считать статус срока, но в рабочей системе это
никак не проявлялось: правила негде было хранить, пересчёт никто не запускал,
уведомлений не было вовсе. Тесты закрепляют всю цепочку — от настройки правила
до письма, которое уходит ответственному.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbmail.core.config import get_settings
from cbmail.db.models import Correspondence, CorrespondenceEvent, DeadlineRuleRow
from cbmail.domain.correspondence.events import EventType
from cbmail.services import correspondence as svc
from cbmail.services import deadline_notices
from cbmail.smtp.sender import SmtpRecipientError

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


class CollectingSmtp:
    """Заглушка SMTP: копит уведомления вместо отправки."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.fail = fail

    def __call__(self, credentials: object) -> CollectingSmtp:
        return self

    def __enter__(self) -> CollectingSmtp:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def send(self, message, to: str) -> None:
        if self.fail is not None:
            raise self.fail
        self.sent.append((to, message.subject, message.text_body))


@pytest.fixture
def correspondence_on(monkeypatch: pytest.MonkeyPatch):
    settings = get_settings().model_copy(
        update={"correspondence_enabled": True, "correspondence_prefix": "NIIPP"}
    )
    monkeypatch.setattr(svc, "get_settings", lambda: settings)
    monkeypatch.setattr(deadline_notices, "get_settings", lambda: settings)
    return settings


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> CollectingSmtp:
    fake = CollectingSmtp()
    monkeypatch.setattr(deadline_notices, "SmtpSession", fake)
    return fake


def _rule(db: Session, **fields: object) -> DeadlineRuleRow:
    row = DeadlineRuleRow(**{"hours": 24, "priority": 100, "enabled": True, **fields})  # type: ignore[arg-type]
    db.add(row)
    db.flush()
    return row


# --- Правила из базы ---------------------------------------------------------


class TestRules:
    def test_rule_from_database_sets_the_deadline(self, db: Session, correspondence_on) -> None:
        _rule(db, hours=48)
        reg = svc.register_outgoing(
            db, from_email="i@niipp.ru", to_email="a@x.ru", subject="Запрос", now=NOW
        )
        assert reg.correspondence.deadline_at == NOW + timedelta(hours=48)
        assert reg.correspondence.deadline_status == "ожидается"

    def test_first_matching_rule_wins_by_priority(self, db: Session, correspondence_on) -> None:
        # Частное правило стоит выше общего, иначе общее перехватывало бы всё.
        _rule(db, hours=4, priority=10, recipient_domain="eis.gov.ru")
        _rule(db, hours=72, priority=90)

        special = svc.register_outgoing(
            db, from_email="i@niipp.ru", to_email="zakaz@eis.gov.ru", subject="s", now=NOW
        )
        general = svc.register_outgoing(
            db, from_email="i@niipp.ru", to_email="a@mail.ru", subject="s", now=NOW
        )
        assert special.correspondence.deadline_at == NOW + timedelta(hours=4)
        assert general.correspondence.deadline_at == NOW + timedelta(hours=72)

    def test_disabled_rule_is_ignored(self, db: Session, correspondence_on) -> None:
        _rule(db, hours=24, enabled=False)
        reg = svc.register_outgoing(
            db, from_email="i@niipp.ru", to_email="a@x.ru", subject="s", now=NOW
        )
        assert reg.correspondence.deadline_at is None

    def test_explicit_empty_rules_override_settings(self, db: Session, correspondence_on) -> None:
        # Явный пустой список — «без срока», даже когда правила настроены.
        _rule(db, hours=24)
        reg = svc.register_outgoing(
            db, from_email="i@niipp.ru", to_email="a@x.ru", subject="s",
            deadline_rules=[], now=NOW,
        )
        assert reg.correspondence.deadline_at is None


# --- Пересчёт и отметки ------------------------------------------------------


class TestStatuses:
    def _letter(self, db: Session, correspondence_on, hours: int) -> Correspondence:
        _rule(db, hours=hours)
        reg = svc.register_outgoing(
            db, from_email="sender@example.com", to_email="a@x.ru", subject="Запрос", now=NOW
        )
        db.commit()
        return reg.correspondence

    def test_overdue_letter_is_marked_and_logged(self, db: Session, correspondence_on) -> None:
        letter = self._letter(db, correspondence_on, hours=24)
        later = NOW + timedelta(hours=25)

        changed = svc.refresh_deadline_statuses(db, now=later)

        db.flush()
        assert changed == 1
        assert letter.deadline_status == "просрочен"
        assert _event_types(db, letter) & {EventType.DEADLINE_BREACHED.value}

    def test_overdue_is_marked_once(self, db: Session, correspondence_on) -> None:
        # Тик идёт раз в минуту: повторная отметка превратила бы одно
        # просроченное письмо в поток одинаковых событий.
        self._letter(db, correspondence_on, hours=24)
        later = NOW + timedelta(hours=25)
        svc.refresh_deadline_statuses(db, now=later)
        db.commit()
        assert svc.refresh_deadline_statuses(db, now=later + timedelta(minutes=1)) == 0

    def test_warning_before_the_deadline(self, db: Session, correspondence_on) -> None:
        letter = self._letter(db, correspondence_on, hours=24)

        warned = svc.mark_breaching_soon(db, within=timedelta(hours=24), now=NOW)
        db.commit()

        assert [row.id for row in warned] == [letter.id]
        assert _event_types(db, letter) & {EventType.DEADLINE_SOON.value}
        # Второй проход о том же сроке молчит.
        assert svc.mark_breaching_soon(db, within=timedelta(hours=24), now=NOW) == []

    def test_answered_letter_is_not_warned(self, db: Session, correspondence_on) -> None:
        letter = self._letter(db, correspondence_on, hours=24)
        letter.replied_at = NOW + timedelta(hours=1)
        db.commit()

        assert svc.mark_breaching_soon(db, within=timedelta(hours=24), now=NOW) == []


# --- Уведомления -------------------------------------------------------------


class TestNotices:
    def _overdue_letter(self, db: Session, smtp_profile) -> Correspondence:
        reg = svc.register_outgoing(
            db,
            from_email=smtp_profile.default_from_email,
            to_email="partner@x.ru",
            subject="Запрос цен",
            deadline_rules=None,
            now=NOW,
        )
        reg.correspondence.deadline_at = NOW + timedelta(hours=1)
        reg.correspondence.deadline_status = "ожидается"
        db.commit()
        return reg.correspondence

    def test_overdue_letter_triggers_an_email(
        self, db: Session, correspondence_on, smtp_profile, smtp: CollectingSmtp
    ) -> None:
        letter = self._overdue_letter(db, smtp_profile)

        result = deadline_notices.run(db, now=NOW + timedelta(hours=2))

        assert result.overdue == 1
        assert result.sent == 1
        to, subject, body = smtp.sent[0]
        assert to == smtp_profile.default_from_email
        assert letter.reg_number in subject
        assert "Просрочен срок ответа" in subject
        assert "partner@x.ru" in body

    def test_each_letter_is_reported_once(
        self, db: Session, correspondence_on, smtp_profile, smtp: CollectingSmtp
    ) -> None:
        self._overdue_letter(db, smtp_profile)
        later = NOW + timedelta(hours=2)

        deadline_notices.run(db, now=later)
        second = deadline_notices.run(db, now=later + timedelta(minutes=1))

        assert second.sent == 0
        assert len(smtp.sent) == 1

    def test_undeliverable_notice_is_not_retried_forever(
        self, db: Session, correspondence_on, smtp_profile, monkeypatch
    ) -> None:
        # Недоступный почтовый сервер не должен превращать одно просроченное
        # письмо в бесконечную очередь попыток — по одной на каждый тик.
        monkeypatch.setattr(
            deadline_notices,
            "SmtpSession",
            CollectingSmtp(fail=SmtpRecipientError("ящик недоступен", permanent=False)),
        )
        letter = self._overdue_letter(db, smtp_profile)
        later = NOW + timedelta(hours=2)

        first = deadline_notices.run(db, now=later)
        second = deadline_notices.run(db, now=later + timedelta(minutes=1))

        assert first.failed == 1
        assert second.failed == 0 and second.sent == 0
        # Причина осталась в журнале — иначе «почему не уведомили» не разобрать.
        notified = [
            e
            for e in db.execute(select(CorrespondenceEvent)).scalars()
            if e.type == EventType.NOTIFIED.value and e.correspondence_id == letter.id
        ]
        assert len(notified) == 1
        assert "недоступен" in notified[0].payload

    def test_nothing_happens_while_correspondence_is_off(
        self, db: Session, smtp_profile, smtp: CollectingSmtp
    ) -> None:
        assert deadline_notices.run(db, now=NOW) == deadline_notices.NoticeRun()
        assert smtp.sent == []


def _event_types(db: Session, letter: Correspondence) -> set[str]:
    return {
        e.type
        for e in db.execute(select(CorrespondenceEvent)).scalars()
        if e.correspondence_id == letter.id
    }
