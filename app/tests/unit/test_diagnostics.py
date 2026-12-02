"""Отчёт «почему письма не уходят» (cbmail.diagnostics)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from cbmail import diagnostics
from cbmail.db import session as db_session
from cbmail.db.models import CampaignLog

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def engine(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_session, "get_sync_engine", lambda: db.get_bind())


def test_failed_check_does_not_stop_report() -> None:
    def broken(report: diagnostics.Report) -> None:
        raise ConnectionError("Redis недоступен")

    report = diagnostics.Report()
    report.run("Redis и очереди", broken)
    report.run("Прочее", lambda r: r.say("дошли"))
    text = report.render()
    assert text.startswith("ИТОГ\n  1. Redis и очереди: проверка не удалась — ConnectionError: Redis недоступен")
    assert "дошли" in text


def test_clean_report_says_no_problems() -> None:
    report = diagnostics.Report()
    report.run("Прочее", lambda r: r.say("ок"))
    assert report.render().startswith("ИТОГ\n  Приложение проблем не видит.")


def test_stuck_queue_and_overdue_schedule_are_problems(make_campaign) -> None:
    make_campaign(name="Ждёт", status="queued", updated_at=NOW - timedelta(hours=2))
    make_campaign(name="Просрочена", status="scheduled", scheduled_time=NOW - timedelta(hours=1))
    report = diagnostics.Report()
    diagnostics.check_campaigns(report, now=NOW)
    text = "\n".join(report.lines)
    assert "Отправлено писем: за час 0" in text
    assert any("«В очереди»" in p and "не забирает" in p for p in report.problems)
    assert any("Время запуска прошло" in p for p in report.problems)
    assert any("за последний час не ушло ни одного письма" in p for p in report.problems)


def test_send_errors_grouped(db: Session, make_campaign) -> None:
    campaign = make_campaign()
    for i in range(25):
        db.add(
            CampaignLog(
                campaign_id=campaign.id,
                email=f"u{i}@example.com",
                status="failed",
                error_message="535 Authentication failed",
                created_at=NOW - timedelta(minutes=i),
            )
        )
    db.commit()
    report = diagnostics.Report()
    diagnostics.check_send_errors(report, now=NOW)
    text = "\n".join(report.lines)
    assert "×25" in text and "535 Authentication failed" in text
    assert report.problems and "535 Authentication failed" in report.problems[0]


def test_smtp_report_hides_password(smtp_profile) -> None:
    report = diagnostics.Report()
    diagnostics.check_smtp(report, connect=False)
    text = "\n".join(report.lines)
    assert "sender@example.com → smtp.example.com:587" in text
    assert "без лимита" in text
    assert "пароль" not in text
