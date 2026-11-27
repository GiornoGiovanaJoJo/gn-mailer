"""Уровни видимости шаблонов писем (ТЗ 2.5).

ТЗ требует, чтобы шаблоны были доступны «как на уровне пользователя, так и на
уровне организации». Раньше у шаблона не было владельца и все видели всё; эти
тесты закрепляют новое поведение — и главное, что чужой личный шаблон нельзя
получить по прямой ссылке, а не только что его не видно в списке.
"""

from __future__ import annotations

import re

from tests.web.test_web import _csrf, _login_as


def _create(client, *, name: str, scope: str) -> None:
    token = _csrf(client, "/templates/new")
    resp = client.post(
        "/templates/",
        data={
            "name": name,
            "mask": "<p>Тело</p>",
            "mask_json": "",
            "scope": scope,
            "csrfmiddlewaretoken": token,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _ids_in_list(client) -> list[int]:
    html = client.get("/templates/").text
    return [int(x) for x in re.findall(r'href="/templates/(\d+)"', html)]


def test_personal_template_is_hidden_from_others(client):
    _login_as(client, "tester")
    _create(client, name="Мой черновик", scope="user")
    mine = _ids_in_list(client)
    assert len(mine) == 1

    client.get("/logout")
    _login_as(client, "boss")
    assert _ids_in_list(client) == []
    assert "Мой черновик" not in client.get("/templates/").text


def test_organization_template_is_visible_to_everyone(client):
    _login_as(client, "tester")
    _create(client, name="Общий запрос", scope="org")

    client.get("/logout")
    _login_as(client, "boss")
    assert "Общий запрос" in client.get("/templates/").text


def test_foreign_personal_template_is_not_reachable_by_url(client):
    # Скрыть из списка мало: страница шаблона открывается по прямой ссылке, а
    # содержимое отдаётся ещё и отдельным эндпоинтом для конструктора.
    _login_as(client, "tester")
    _create(client, name="Личное", scope="user")
    template_id = _ids_in_list(client)[0]

    client.get("/logout")
    _login_as(client, "boss")

    assert client.get(f"/templates/{template_id}", follow_redirects=False).status_code == 303
    assert client.get(f"/templates/{template_id}/content").status_code == 404
    assert client.get(f"/templates/{template_id}/edit", follow_redirects=False).status_code == 303


def test_foreign_personal_template_cannot_be_deleted(client):
    _login_as(client, "tester")
    _create(client, name="Не трогать", scope="user")
    template_id = _ids_in_list(client)[0]

    client.get("/logout")
    _login_as(client, "boss")
    token = _csrf(client, "/templates/")
    client.post(
        f"/templates/{template_id}/delete",
        data={"csrfmiddlewaretoken": token},
        follow_redirects=False,
    )

    client.get("/logout")
    _login_as(client, "tester")
    assert "Не трогать" in client.get("/templates/").text
