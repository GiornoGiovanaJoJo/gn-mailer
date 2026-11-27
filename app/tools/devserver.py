"""Локальный запуск FastAPI-версии для БРАУЗЕРНОЙ сверки (не для прода).

Поднимает приложение на SQLite с демо-данными, отдаёт статику Sneat из
``src/_static`` и обходит лицензию — чтобы посмотреть реальный вид страниц в
браузере (скриншоты, тёмная тема, адаптив), не поднимая Postgres/Redis.

Запуск:  python tools/devserver.py   (слушает 127.0.0.1:8011)
Вход:    admin / dev
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STATIC = REPO / "_static"
MEDIA = REPO / "_media"

os.environ.setdefault("DJANGO_SECRET_KEY", "dev-secret")
os.environ.setdefault("POSTGRES_DB", "dev")
os.environ.setdefault("POSTGRES_USER", "dev")
os.environ.setdefault("POSTGRES_PASSWORD", "dev")
os.environ["STATIC_ROOT"] = str(STATIC)
os.environ["MEDIA_ROOT"] = str(MEDIA)
# Стенд показывает сборку НИИПП целиком: раздел «Корреспонденция» и поведение
# внутри периметра. Без этого локально был бы виден обычный рассыльщик, а
# смотреть нужно именно то, что поедет Заказчику.
os.environ.setdefault("CORRESPONDENCE_ENABLED", "1")
os.environ.setdefault("CORRESPONDENCE_PREFIX", "NIIPP")
os.environ.setdefault("CLOSED_PERIMETER", "1")
os.environ.setdefault("PUBLIC_BASE_URL", "http://127.0.0.1:8011")

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session as OrmSession

from cbmail.core.security import hash_password
from cbmail.db.models import (
    Base,
    Campaign,
    ContactCard,
    Correspondence,
    CorrespondenceEvent,
    DeadlineRuleRow,
    Message,
    MessageTemplate,
    Profile,
    SmtpProfile,
    StopListRow,
)

_DB = REPO / "app" / "_devserver.sqlite3"


def _seed() -> None:
    if _DB.exists():
        _DB.unlink()
    engine = create_engine(f"sqlite:///{_DB}", future=True)
    Base.metadata.create_all(engine)
    uid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    with OrmSession(engine) as s:
        s.add(
            Profile(
                id=uid, password=hash_password("dev", iterations=1000), username="admin",
                first_name="Администратор", last_name="", email="admin@example.com",
                is_active=True, is_staff=True, is_superuser=True, type=1, gender=1,
                avatar="", online=False, blocked=False, deleted=False,
            )
        )
        s.add(SmtpProfile(
            title="Основной (Яндекс)", email_host="smtp.yandex.ru", email_port="465",
            email_host_user="hello@example.ru", email_host_password="x",
            default_from_email="hello@example.ru", email_use_ssl=True, email_use_tls=False,
            user_id=uid, last_check_time=now, last_check_success=True, check_count=3,
            success_count=3, failure_count=0,
        ))
        s.add_all([
            Campaign(name="Летняя акция", subject="Скидки до 50% на весь ассортимент",
                     message=(
                         '<div style="font-family:Arial,sans-serif;max-width:600px;margin:auto">'
                         '<h1 style="color:#6f5cff">Летняя распродажа началась!</h1>'
                         '<p>Здравствуйте! Только до конца недели — скидки до 50% на весь каталог.</p>'
                         '<p><a href="#" style="background:#6f5cff;color:#fff;padding:10px 20px;'
                         'border-radius:6px;text-decoration:none">Перейти в магазин</a></p>'
                         '<p style="color:#888">С уважением, команда магазина.</p></div>'
                     ),
                     recipient_emails="anna@example.com, ivan@example.com, petr@example.com, maria@example.com",
                     status="sent", total_recipients=1200, sent_count=1197, failed_count=3,
                     opened_count=418, user_id=uid, sent_at=now - timedelta(days=1)),
            Campaign(name="Анонс вебинара", subject="Приглашаем", message="<p>Ждём вас</p>",
                     recipient_emails="c@example.com", status="scheduled",
                     scheduled_time=now + timedelta(days=1), total_recipients=340, user_id=uid),
            Campaign(name="Черновик рассылки", subject="", message="", status="draft",
                     total_recipients=0, user_id=uid),
        ])
        s.add_all([
            MessageTemplate(name="Приветственное письмо", mask="<h1>Здравствуйте!</h1>", mask_json="{}"),
            MessageTemplate(name="Новостная рассылка", mask="<h2>Новости</h2>", mask_json="{}"),
        ])
        s.add_all([
            Message(id=uuid.uuid4(), custom_id="MSG-1001", user_id=uid, clients="client@example.com",
                    message="<p>Тело письма номер один</p>", subject="Договор на подпись",
                    message_type="outgoing", self_field=False),
            Message(id=uuid.uuid4(), custom_id="MSG-1002", user_id=uid, clients="lead@example.com",
                    message="Обычный текст без разметки.", subject="Коммерческое предложение",
                    message_type="incoming", self_field=False),
        ])
        s.add(StopListRow(list="unsub1@example.com, unsub2@example.com"))
        _seed_correspondence(s, now)
        s.commit()
    engine.dispose()


def _seed_correspondence(s: OrmSession, now: datetime) -> None:
    """Демо-данные канцелярии: по письму на каждый статус срока и цепочка «ответ».

    Нужны, чтобы раздел можно было посмотреть глазами сразу после запуска, а не
    после ручной отправки писем: статусы, цепочка переписки и журнал событий
    иначе не на чем увидеть.
    """
    s.add_all([
        ContactCard(card_id="K-1", title="ООО «Ромашка»", email="ivan@romashka.ru",
                    domain="romashka.ru"),
        ContactCard(card_id="K-2", title="АО «Василёк»", email=None, domain="vasilek.ru"),
    ])
    s.add_all([
        DeadlineRuleRow(hours=4, priority=10, recipient_domain="eis.gov.ru",
                        comment="Запросы в ЕИС — срочные"),
        DeadlineRuleRow(hours=48, priority=100, comment="Общий срок по умолчанию"),
    ])

    _letter(s, 1, "Запрос цен на комплектующие", "ivan@romashka.ru", now,
            deadline=now + timedelta(hours=30), status="ожидается", card="K-1")
    overdue = _letter(s, 2, "Повторный запрос документов", "zakaz@eis.gov.ru", now,
                      deadline=now - timedelta(hours=6), status="просрочен",
                      created=now - timedelta(days=2))
    answered = _letter(s, 3, "Согласование спецификации", "new@vasilek.ru", now,
                       deadline=now + timedelta(hours=10), status="получен", card="K-2",
                       created=now - timedelta(days=1), replied=now - timedelta(hours=3))
    s.flush()

    # Входящий ответ на третье письмо — чтобы работал переход по цепочке.
    reply = Correspondence(
        direction="ВХ", reg_number="ВХ-2026-000001",
        tracking_id="NIIPP-20261021-replydemo", year=now.year, sequence=1,
        subject="Re: Согласование спецификации", from_email="new@vasilek.ru",
        to_email="info@niipp.ru", contact_card_id="K-2",
        in_reply_to_tracking_id=answered.tracking_id,
        source_message_id="<demo-reply@vasilek.ru>",
        created_at=now - timedelta(hours=3),
    )
    s.add(reply)
    s.flush()

    s.add_all([
        CorrespondenceEvent(correspondence_id=overdue.id, tracking_id=overdue.tracking_id,
                            type="deadline_breached", at=now - timedelta(hours=6),
                            payload=json.dumps({"deadline_at": overdue.deadline_at.isoformat()})),
        CorrespondenceEvent(correspondence_id=overdue.id, tracking_id=overdue.tracking_id,
                            type="notified", actor="system", at=now - timedelta(hours=5),
                            payload=json.dumps({"to": "info@niipp.ru"})),
        CorrespondenceEvent(correspondence_id=answered.id, tracking_id=answered.tracking_id,
                            type="reply_linked", actor="imap", at=now - timedelta(hours=3),
                            payload=json.dumps({"from_email": "new@vasilek.ru", "late": False})),
        CorrespondenceEvent(correspondence_id=reply.id, tracking_id=reply.tracking_id,
                            type="registered", actor="imap", at=now - timedelta(hours=3),
                            payload=json.dumps({"reg_number": "ВХ-2026-000001"})),
    ])


def _letter(s: OrmSession, seq: int, subject: str, to_email: str, now: datetime, *,
            deadline: datetime, status: str, card: str | None = None,
            created: datetime | None = None, replied: datetime | None = None) -> Correspondence:
    created = created or now
    record = Correspondence(
        direction="ИСХ", reg_number=f"ИСХ-{now.year}-{seq:06d}",
        tracking_id=f"NIIPP-20261021-demo{seq:04d}", year=now.year, sequence=seq,
        subject=subject, from_email="info@niipp.ru", to_email=to_email,
        contact_card_id=card, deadline_at=deadline, deadline_status=status,
        replied_at=replied, created_at=created,
    )
    s.add(record)
    s.flush()
    s.add_all([
        CorrespondenceEvent(correspondence_id=record.id, tracking_id=record.tracking_id,
                            type="registered", actor="admin", at=created,
                            payload=json.dumps({"reg_number": record.reg_number})),
        CorrespondenceEvent(correspondence_id=record.id, tracking_id=record.tracking_id,
                            type="sent", at=created,
                            payload=json.dumps({"to": to_email})),
        CorrespondenceEvent(correspondence_id=record.id, tracking_id=record.tracking_id,
                            type="deadline_set", at=created,
                            payload=json.dumps({"deadline_at": deadline.isoformat()})),
    ])
    return record


def build_app():
    _seed()
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{_DB}", future=True)
    factory = async_sessionmaker(async_engine, expire_on_commit=False, autoflush=False)

    async def _get_db():
        async with factory() as session:
            yield session

    import cbmail.web.main as main_module

    main_module.verify_license = lambda *a, **k: (True, "ok")  # dev: лицензию не проверяем

    from cbmail.web.deps import get_db

    app = main_module.create_app()
    app.dependency_overrides[get_db] = _get_db
    return app


app = build_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8011, log_level="warning")
