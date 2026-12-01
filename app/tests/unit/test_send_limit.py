"""Лимит отправки ящика — необязательный, включается отправителем."""

from __future__ import annotations

from types import SimpleNamespace

from cbmail.domain.send_limit import effective_limits, is_limit_deferral, limit_error


def test_по_умолчанию_лимита_нет() -> None:
    assert effective_limits(SimpleNamespace(send_limit_enabled=False, daily_limit=100, hourly_limit=0)) == (None, None)
    assert effective_limits(SimpleNamespace()) == (None, None)


def test_включённый_лимит_берётся_как_задан() -> None:
    profile = SimpleNamespace(send_limit_enabled=True, daily_limit=50_000, hourly_limit=0)
    assert effective_limits(profile) == (50_000, None)


def test_включить_можно_только_с_подтверждением() -> None:
    assert limit_error(enabled=True, daily=100, hourly=0, acknowledged=False, was_enabled=False)
    assert limit_error(enabled=True, daily=100, hourly=0, acknowledged=True, was_enabled=False) is None
    # Уже включённый правится без повторной галочки.
    assert limit_error(enabled=True, daily=300, hourly=0, acknowledged=False, was_enabled=True) is None
    assert limit_error(enabled=False, daily=0, hourly=0, acknowledged=False, was_enabled=False) is None


def test_включённый_лимит_без_чисел_не_сохраняется() -> None:
    problem = limit_error(enabled=True, daily=0, hourly=0, acknowledged=True, was_enabled=False)
    assert "Укажите лимит" in (problem or "")


def test_узнаёт_переносы_из_за_лимита() -> None:
    assert is_limit_deferral("Суточный лимит ящика исчерпан. Перенесено на 02.12.2026 00:05 UTC.")
    assert is_limit_deferral("Достигнут суточный лимит ящика — остаток перенесён")
    assert is_limit_deferral("Исчерпан лимит отправки, заданный в настройках ящика")
    assert not is_limit_deferral("SMTP-соединение прерывалось — остаток будет дослан")
    assert not is_limit_deferral(None)
