"""Раздел «Корреспонденция»: поиск, правила сроков, карточки контрагентов.

Проверяется то, чего нельзя увидеть на уровне сервиса: что раздел закрыт при
выключенной канцелярии, что маршрут ``/correspondence/rules`` не перехватывается
шаблоном ``/{corr_id}``, и что настройки действительно сохраняются.
"""

from __future__ import annotations

import re
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session as OrmSession

from cbmail.core.config import get_settings
from cbmail.db.models import Correspondence
from cbmail.web.routers import correspondence as corr_router
from tests.web.test_web import _csrf, _login_as


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch):
    settings = get_settings().model_copy(update={"correspondence_enabled": True})
    monkeypatch.setattr(corr_router, "get_settings", lambda: settings)
    return settings


def _letters(client, rows: list[dict]) -> None:
    """Положить письма прямо в базу: отправку здесь проверять не нужно."""
    url = str(client.app.state.test_db_url) if hasattr(client.app.state, "test_db_url") else None
    assert url, "фикстура client должна сообщать адрес тестовой базы"
    engine = create_engine(url, future=True)
    with OrmSession(engine) as session:
        for row in rows:
            session.add(Correspondence(**row))
        session.commit()
    engine.dispose()


def _make_letter(**overrides) -> dict:
    base = {
        "direction": "ИСХ",
        "reg_number": "ИСХ-2026-000001",
        "tracking_id": f"NIIPP-20261021-{uuid.uuid4().hex[:8]}",
        "year": 2026,
        "sequence": 1,
        "subject": "Запрос цен",
        "from_email": "info@niipp.ru",
        "to_email": "partner@x.ru",
    }
    base.update(overrides)
    return base


class TestAccess:
    def test_section_is_closed_while_the_flag_is_off(self, client):
        _login_as(client, "tester")
        resp = client.get("/correspondence/", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/campaigns/"

    def test_section_opens_with_the_flag_on(self, client, enabled):
        _login_as(client, "tester")
        assert client.get("/correspondence/").status_code == 200


class TestSearch:
    def test_finds_by_registration_number(self, client, enabled):
        _login_as(client, "tester")
        _letters(
            client,
            [
                _make_letter(),
                _make_letter(reg_number="ИСХ-2026-000002", sequence=2, subject="Договор"),
            ],
        )

        html = client.get("/correspondence/?q=ИСХ-2026-000002").text
        assert "ИСХ-2026-000002" in html
        assert "ИСХ-2026-000001" not in html

    def test_finds_by_part_of_the_subject(self, client, enabled):
        _login_as(client, "tester")
        _letters(client, [_make_letter(subject="Запрос цен на комплектующие")])

        assert "ИСХ-2026-000001" in client.get("/correspondence/?q=комплект").text

    def test_empty_result_explains_itself(self, client, enabled):
        _login_as(client, "tester")
        _letters(client, [_make_letter()])

        html = client.get("/correspondence/?q=ИСХ-2026-999999").text
        assert "Ничего не нашлось" in html


class TestDeadlineRules:
    def test_rules_page_is_not_swallowed_by_the_letter_route(self, client, enabled):
        # /correspondence/rules совпадает с шаблоном /{corr_id}; маршруты
        # объявлены в правильном порядке — страница должна открыться.
        _login_as(client, "tester")
        assert client.get("/correspondence/rules").status_code == 200

    def test_rule_is_saved_and_shown(self, client, enabled):
        _login_as(client, "tester")
        token = _csrf(client, "/correspondence/rules")
        resp = client.post(
            "/correspondence/rules",
            data={
                "hours": "48",
                "priority": "10",
                "recipient_domain": "@EIS.gov.ru",
                "comment": "Закупки",
                "csrfmiddlewaretoken": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        html = client.get("/correspondence/rules").text
        assert "48 ч" in html
        # Домен нормализован: сравнение при отправке идёт в нижнем регистре.
        assert "eis.gov.ru" in html
        assert "Закупки" in html

    def test_rule_without_hours_is_rejected(self, client, enabled):
        _login_as(client, "tester")
        token = _csrf(client, "/correspondence/rules")
        client.post(
            "/correspondence/rules",
            data={"hours": "", "csrfmiddlewaretoken": token},
            follow_redirects=False,
        )
        assert "Правил пока нет" in client.get("/correspondence/rules").text


class TestContacts:
    def test_contact_is_added_with_domain_from_email(self, client, enabled):
        _login_as(client, "tester")
        token = _csrf(client, "/correspondence/contacts")
        client.post(
            "/correspondence/contacts",
            data={
                "title": "ООО «Ромашка»",
                "email": "Ivan@Romashka.RU",
                "csrfmiddlewaretoken": token,
            },
            follow_redirects=False,
        )

        html = client.get("/correspondence/contacts").text
        assert "ООО «Ромашка»" in html
        assert "ivan@romashka.ru" in html
        # Домен выведен из адреса — привязка «по домену» заработает сразу.
        assert "romashka.ru" in html

    def test_contact_without_address_or_domain_is_rejected(self, client, enabled):
        _login_as(client, "tester")
        token = _csrf(client, "/correspondence/contacts")
        client.post(
            "/correspondence/contacts",
            data={"title": "Без адреса", "csrfmiddlewaretoken": token},
            follow_redirects=False,
        )
        assert "Карточек пока нет" in client.get("/correspondence/contacts").text

    def test_bulk_import(self, client, enabled):
        _login_as(client, "tester")
        token = _csrf(client, "/correspondence/contacts")
        client.post(
            "/correspondence/contacts",
            data={
                "action": "import",
                "bulk": "ООО «Ромашка»; ivan@romashka.ru; romashka.ru\n"
                "АО «Василёк»; ; vasilek.ru\n"
                "   \n"
                "; нет@наименования.ru",
                "csrfmiddlewaretoken": token,
            },
            follow_redirects=False,
        )

        html = client.get("/correspondence/contacts").text
        assert "ООО «Ромашка»" in html
        assert "АО «Василёк»" in html
        # Строка без наименования пропущена, а не загружена пустой карточкой.
        assert "нет@наименования.ru" not in html


def test_rule_ordering_is_by_priority(client, enabled):
    _login_as(client, "tester")
    for hours, priority in ((72, 90), (4, 10)):
        token = _csrf(client, "/correspondence/rules")
        client.post(
            "/correspondence/rules",
            data={"hours": str(hours), "priority": str(priority), "csrfmiddlewaretoken": token},
            follow_redirects=False,
        )

    html = client.get("/correspondence/rules").text
    assert html.index("4 ч") < html.index("72 ч")
    assert re.search(r"4 ч", html)
