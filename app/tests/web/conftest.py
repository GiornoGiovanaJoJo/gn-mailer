"""Общее окружение сквозных тестов веб-слоя.

Фикстура ``client`` живёт здесь, а не в одном из тестовых модулей: её
используют несколько файлов, а импорт фикстуры из соседнего теста работает
лишь по совпадению и ломает разбор имён.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session as OrmSession
from starlette.testclient import TestClient

from cbmail.core.security import hash_password
from cbmail.db.models import Base, Message, Profile


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "web.db"
    url_sync = f"sqlite:///{db_file}"
    url_async = f"sqlite+aiosqlite:///{db_file}"

    sync_engine = create_engine(url_sync, future=True)
    Base.metadata.create_all(sync_engine)
    user_id = uuid.uuid4()
    with OrmSession(sync_engine) as s:
        s.add(
            Profile(
                id=user_id,
                password=hash_password("secret", iterations=1000),
                username="tester",
                first_name="Иван",
                last_name="Тестов",
                email="tester@example.com",
                is_active=True,
                is_staff=True,
                is_superuser=False,
                type=1,
                gender=1,
                avatar="",
                online=False,
                blocked=False,
                deleted=False,
            )
        )
        s.add(
            Profile(
                id=uuid.uuid4(),
                password=hash_password("secret", iterations=1000),
                username="boss",
                first_name="Босс",
                last_name="",
                email="boss@example.com",
                is_active=True,
                is_staff=True,
                is_superuser=True,
                type=1,
                gender=1,
                avatar="",
                online=False,
                blocked=False,
                deleted=False,
            )
        )
        s.add_all(
            [
                Message(
                    id=uuid.uuid4(),
                    custom_id=f"MSG-{i}",
                    user_id=user_id,
                    clients="a@example.com",
                    message=f"<p>Тело письма {i}</p>",
                    subject=f"Письмо номер {i}",
                    message_type="outgoing",
                    self_field=False,
                )
                for i in range(1, 4)
            ]
        )
        s.commit()

    async_engine = create_async_engine(url_async, future=True)
    factory = async_sessionmaker(async_engine, expire_on_commit=False, autoflush=False)

    async def _get_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr("cbmail.web.main.verify_license", lambda *a, **k: (True, "ok"))

    from cbmail.web.deps import get_db
    from cbmail.web.main import create_app

    app = create_app()
    app.dependency_overrides[get_db] = _get_db
    # Адрес тестовой базы — чтобы тест мог положить данные напрямую, когда
    # проверяется показ, а не то, как эти данные появляются.
    app.state.test_db_url = url_sync
    return TestClient(app)
