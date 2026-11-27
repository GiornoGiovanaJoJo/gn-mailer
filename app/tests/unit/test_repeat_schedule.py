"""Расчёт следующего запуска периодической рассылки (ТЗ 2.4).

Чистая логика, поэтому проверяется здесь, а не рассылкой, ушедшей не в тот
день. Главные ловушки — переход через конец года и «31-е число» в месяцах,
где его нет.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cbmail.domain.campaign import RepeatRule, next_run_at, parse_repeat_rule

UTC = timezone.utc


def _at(year: int, month: int, day: int, hour: int = 9, minute: int = 30) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


class TestParsing:
    def test_known_rules(self) -> None:
        assert parse_repeat_rule("daily") is RepeatRule.DAILY
        assert parse_repeat_rule(" Weekly ") is RepeatRule.WEEKLY

    def test_unknown_rule_is_not_periodic(self) -> None:
        # Лучше не повторить рассылку, чем повторить по угаданному расписанию.
        assert parse_repeat_rule("каждый вторник") is RepeatRule.NONE
        assert parse_repeat_rule(None) is RepeatRule.NONE


class TestNextRun:
    def test_one_off_never_repeats(self) -> None:
        assert next_run_at(RepeatRule.NONE, previous=_at(2026, 10, 21)) is None

    def test_daily_keeps_time_of_day(self) -> None:
        assert next_run_at(RepeatRule.DAILY, previous=_at(2026, 10, 21)) == _at(2026, 10, 22)

    def test_weekly(self) -> None:
        assert next_run_at(RepeatRule.WEEKLY, previous=_at(2026, 10, 21)) == _at(2026, 10, 28)

    def test_monthly_crosses_year_boundary(self) -> None:
        assert next_run_at(RepeatRule.MONTHLY, previous=_at(2026, 12, 15)) == _at(2027, 1, 15)

    def test_monthly_clamps_to_last_day_of_short_month(self) -> None:
        # 31 января → 28 февраля, а не 3 марта.
        assert next_run_at(
            RepeatRule.MONTHLY, previous=_at(2026, 1, 31), anchor_day=31
        ) == _at(2026, 2, 28)

    def test_monthly_returns_to_the_anchor_day(self) -> None:
        # Сдвинувшись на 28 февраля, рассылка 31-го числа должна вернуться на
        # 31 марта, а не остаться 28-го и уйти на три дня раньше срока.
        after_february = next_run_at(
            RepeatRule.MONTHLY, previous=_at(2026, 2, 28), anchor_day=31
        )
        assert after_february == _at(2026, 3, 31)

    def test_repeats_stop_after_the_end_date(self) -> None:
        assert (
            next_run_at(
                RepeatRule.DAILY,
                previous=_at(2026, 10, 21),
                until=_at(2026, 10, 21, 23, 59),
            )
            is None
        )

    def test_repeat_exactly_at_the_end_date_still_runs(self) -> None:
        following = next_run_at(
            RepeatRule.DAILY, previous=_at(2026, 10, 21), until=_at(2026, 10, 22)
        )
        assert following == _at(2026, 10, 22)

    def test_naive_datetime_is_rejected(self) -> None:
        # Наивное время — источник ошибки на час при переходе на летнее.
        with pytest.raises(ValueError, match="timezone-aware"):
            next_run_at(RepeatRule.DAILY, previous=datetime(2026, 10, 21, 9, 30))

    def test_leap_day_is_handled(self) -> None:
        assert next_run_at(
            RepeatRule.MONTHLY, previous=_at(2028, 1, 29), anchor_day=29
        ) == _at(2028, 2, 29)


def test_daily_chain_covers_a_month() -> None:
    """Цепочка повторов не теряет и не дублирует дни."""
    moment = _at(2026, 1, 28)
    seen = []
    for _ in range(5):
        moment = next_run_at(RepeatRule.DAILY, previous=moment)
        assert moment is not None
        seen.append(moment.date().isoformat())
    assert seen == ["2026-01-29", "2026-01-30", "2026-01-31", "2026-02-01", "2026-02-02"]
    assert moment - _at(2026, 1, 28) == timedelta(days=5)
