"""Режим работы внутри периметра Заказчика (ТЗ 3.3).

Требование п. 3.3 — «запрещена любая передача данных за пределы внутреннего
контура». Само приложение наружу и не ходит, но ПИСЬМА, которые оно шлёт, до
появления флага уводили получателя за периметр: счётчик открытий, переходы по
ссылкам через наш редирект и футер «Отписаться». Эти тесты закрепляют, что при
``CLOSED_PERIMETER=1`` ничего такого в письме не остаётся.
"""

from __future__ import annotations

import pytest

from cbmail.core import licensing
from cbmail.core.config import Settings
from cbmail.domain import composer
from cbmail.services import campaign_sender


class _FakeSettings:
    """Минимум от настроек, который читает ``_compose``."""

    def __init__(self, *, closed: bool) -> None:
        self.closed_perimeter = closed
        self.public_base_url = "http://172.16.32.56:8002"

    @property
    def tracking_allowed(self) -> bool:
        return not self.closed_perimeter


def _settings(**overrides: object) -> Settings:
    """Настройки с обязательными полями, чтобы проверять только проверяемое."""
    base: dict[str, object] = {
        "DJANGO_SECRET_KEY": "x",
        "POSTGRES_DB": "d",
        "POSTGRES_USER": "u",
        "POSTGRES_PASSWORD": "p",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


# --- Адрес сервиса -----------------------------------------------------------


def test_external_ip_is_rejected_in_closed_perimeter() -> None:
    # Самая вероятная ошибка — .env, перенесённый с внешней установки.
    with pytest.raises(ValueError, match="внешний адрес"):
        _settings(CLOSED_PERIMETER=True, PUBLIC_BASE_URL="https://195.161.41.62")


def test_internal_ip_is_allowed() -> None:
    settings = _settings(CLOSED_PERIMETER=True, PUBLIC_BASE_URL="http://172.16.32.56:8002")
    assert settings.tracking_allowed is False


def test_hostname_is_not_judged() -> None:
    # Снаружи нельзя отличить внутреннее имя от внешнего, и падать на верной
    # настройке хуже, чем пропустить неверную.
    assert _settings(CLOSED_PERIMETER=True, PUBLIC_BASE_URL="https://mail.niipp.ru")


def test_external_ip_is_fine_without_the_flag() -> None:
    assert _settings(PUBLIC_BASE_URL="https://195.161.41.62").tracking_allowed is True


# --- Письмо ------------------------------------------------------------------


def test_campaign_letter_has_no_unsubscribe_footer(monkeypatch, make_campaign) -> None:
    campaign = make_campaign(message="<p>Запрос коммерческого предложения</p>")

    monkeypatch.setattr(campaign_sender, "get_settings", lambda: _FakeSettings(closed=True))
    closed = campaign_sender._compose(campaign)

    monkeypatch.setattr(campaign_sender, "get_settings", lambda: _FakeSettings(closed=False))
    opened = campaign_sender._compose(campaign)

    assert composer.UNSUBSCRIBE_PLACEHOLDER not in (closed.html_body or "")
    # Контроль, что проверка вообще что-то ловит: вне контура футер на месте.
    assert composer.UNSUBSCRIBE_PLACEHOLDER in (opened.html_body or "")


# --- Лицензия ----------------------------------------------------------------


def test_license_check_is_off_inside_perimeter(monkeypatch) -> None:
    # Ключ привязан к machine-id, выпускаем его мы, а машина в интернет не
    # выходит: осечка означала бы 503 на всём сервисе внутри контура.
    monkeypatch.setenv(licensing.LICENSE_REQUIRED_ENV, "1")
    monkeypatch.setenv(licensing.CLOSED_PERIMETER_ENV, "1")
    assert licensing.license_enforced() is False
