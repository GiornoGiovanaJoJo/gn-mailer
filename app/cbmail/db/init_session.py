"""Подготовка схемы базы к запуску.

Два разных случая, и путать их нельзя.

**Установка с нуля.** На новом сервере база пустая, а схемы приложение раньше
не создавало вовсе: она досталась от Django-миграций прежней версии. Сервис
стартовал и падал на первом же запросе — «relation does not exist». Поэтому,
когда в базе нет ни одной знакомой таблицы, схема создаётся целиком из моделей:
они и так описывают её полностью.

**Существующая установка.** Схема уже есть, трогать её нельзя — создаются
только аддитивные таблицы и точечно добавляются недостающие колонки, ровно как
раньше. Полноценный Alembic здесь избыточен и добавил бы риск разъехаться с
боевой схемой.

Какой случай перед нами, определяет наличие таблицы профилей: она есть в любой
рабочей установке с самой первой версии.

Новые таблицы (обе с префиксом ``cbmail_``, чужие Django-таблицы не задеты):

* ``cbmail_session`` — серверные сессии веб-приложения;
* ``cbmail_unsubscribe`` — отписки, привязанные к домену отправителя.

Запускается из entrypoint перед стартом веб-процесса.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text

from cbmail.db.bootstrap_admin import ensure_first_admin
from cbmail.db.bootstrap_smtp import ensure_smtp_profiles
from cbmail.db.models import (
    Base,
    CampaignSmtp,
    ContactCard,
    Correspondence,
    CorrespondenceEvent,
    DeadlineRuleRow,
    MailProject,
    Profile,
    Session,
    Unsubscribe,
)
from cbmail.db.session import get_sync_engine

logger = logging.getLogger(__name__)

# Аддитивные таблицы приложения. Порядок не важен — зависимостей между ними нет.
# ``mail_mailproject`` — новая таблица «проектов рассылки»; имя следует
# Django-конвенции, поэтому старая копия (Django-миграция) и новая (этот
# CREATE IF NOT EXISTS) сходятся к одной и той же схеме.
_NEW_TABLES = (
    Session,
    Unsubscribe,
    MailProject,
    CampaignSmtp,
    # Канцелярия (создаются идемпотентно; пусты при выключенном флаге).
    Correspondence,
    CorrespondenceEvent,
    ContactCard,
    DeadlineRuleRow,
)

# Колонки, добавляемые к СУЩЕСТВУЮЩЕЙ таблице SMTP-профилей. create() их не
# трогает (таблица уже есть), поэтому добавляем точечным идемпотентным ALTER.
# ``ADD COLUMN IF NOT EXISTS`` — Postgres-специфично; на SQLite (тесты) эти
# колонки и так создаются из моделей через create_all, поэтому ALTER пропускаем.
# Колонки трекинга на журнале рассылки: счётчики «открыто» и «переходов»
# заполняются пикселем и редиректом, а отметка на строке журнала не даёт
# засчитать одному получателю два открытия.
_LOG_COLUMN_ALTERS = (
    'ALTER TABLE mail_massmaillog ADD COLUMN IF NOT EXISTS opened_at timestamptz',
    'ALTER TABLE mail_massmaillog ADD COLUMN IF NOT EXISTS clicked_at timestamptz',
    # Каким ящиком отправлено письмо. Нужно для суточного лимита: он на ящик, а
    # рассылка идёт с нескольких сразу, и по кампании чужую квоту не отличить.
    'ALTER TABLE mail_massmaillog ADD COLUMN IF NOT EXISTS smtp_id bigint',
    # Номер прохода периодической рассылки (ТЗ 2.4). Умолчание 0 — записи
    # прежних кампаний попадают в нулевой проход, как и их кампании.
    'ALTER TABLE mail_massmaillog ADD COLUMN IF NOT EXISTS cycle integer NOT NULL DEFAULT 0',
    'CREATE INDEX IF NOT EXISTS mail_massmaillog_smtp_created_idx '
    'ON mail_massmaillog (smtp_id, created_at)',
    'CREATE INDEX IF NOT EXISTS mail_massmaillog_campaign_email_idx '
    'ON mail_massmaillog (campaign_id, email)',
)

_CAMPAIGN_COLUMN_ALTERS = (
    # Метка запуска отправки (см. Campaign.run_token): без неё задача, пережившая
    # перезапуск воркера, затирала статус, выставленный человеком.
    'ALTER TABLE mail_massmailcampaign ADD COLUMN IF NOT EXISTS run_token varchar(32)',
    # Диспетчер выбирает кампании по статусу и времени на каждом тике — раз в
    # минуту по всей таблице.
    'CREATE INDEX IF NOT EXISTS mail_massmailcampaign_status_sched_idx '
    'ON mail_massmailcampaign (status, scheduled_time)',
    # Периодические рассылки (ТЗ 2.4). Умолчание 'none' — уже заведённые
    # кампании остаются разовыми, как и были.
    "ALTER TABLE mail_massmailcampaign ADD COLUMN IF NOT EXISTS "
    "repeat_rule varchar(10) NOT NULL DEFAULT 'none'",
    'ALTER TABLE mail_massmailcampaign ADD COLUMN IF NOT EXISTS repeat_start_at timestamptz',
    'ALTER TABLE mail_massmailcampaign ADD COLUMN IF NOT EXISTS repeat_until timestamptz',
    "ALTER TABLE mail_massmailcampaign ADD COLUMN IF NOT EXISTS "
    "repeat_cycle integer NOT NULL DEFAULT 0",
)

_CORRESPONDENCE_COLUMN_ALTERS = (
    # Message-ID разобранного входящего письма (ТЗ 2.7): по нему повторный
    # заход узнаёт уже учтённое письмо и не заводит ему второй номер.
    "ALTER TABLE cbmail_correspondence ADD COLUMN IF NOT EXISTS "
    "source_message_id varchar(320)",
    "CREATE INDEX IF NOT EXISTS cbmail_correspondence_source_msg_idx "
    "ON cbmail_correspondence (source_message_id)",
)

_TEMPLATE_COLUMN_ALTERS = (
    # Уровни видимости шаблонов (ТЗ 2.5). Аддитивно: пустой owner_id значит
    # «общий шаблон», поэтому уже заведённые шаблоны остаются видны всем.
    "ALTER TABLE mail_messagetemplates ADD COLUMN IF NOT EXISTS "
    "scope varchar(8) NOT NULL DEFAULT 'org'",
    "ALTER TABLE mail_messagetemplates ADD COLUMN IF NOT EXISTS owner_id uuid "
    "REFERENCES useraccount_profile(id) ON DELETE SET NULL",
)

_SMTP_COLUMN_ALTERS = (
    # Отпечаток пароля из окружения: по нему видно, правил ли пароль человек
    # (см. SmtpProfile.env_password_hash).
    'ALTER TABLE mail_usersettingssmtp ADD COLUMN IF NOT EXISTS env_password_hash varchar(64)',
    'ALTER TABLE mail_usersettingssmtp ADD COLUMN IF NOT EXISTS daily_limit integer NOT NULL DEFAULT 0',
    # Лимит отправки стал необязательным: колонка появляется выключенной у
    # всех ящиков, и стоявшие раньше числа (в том числе 100 в сутки, на которых
    # вставали рассылки) перестают действовать, пока отправитель не включит
    # лимит сам. Числа не стираем — они подставятся в форму при включении.
    'ALTER TABLE mail_usersettingssmtp ADD COLUMN IF NOT EXISTS send_limit_enabled boolean NOT NULL DEFAULT false',
    'ALTER TABLE mail_usersettingssmtp ADD COLUMN IF NOT EXISTS hourly_limit integer NOT NULL DEFAULT 0',
    'ALTER TABLE mail_usersettingssmtp ADD COLUMN IF NOT EXISTS project_id bigint '
    'REFERENCES mail_mailproject(id) ON DELETE SET NULL',
)


def _is_fresh_database(engine) -> bool:
    """Пустая ли база — то есть ставимся ли мы с нуля.

    Смотрим на таблицу профилей: без неё войти в систему нельзя, поэтому в
    любой рабочей установке она есть. Её отсутствие означает чистый сервер, а
    не повреждённую базу.
    """
    return not inspect(engine).has_table(Profile.__tablename__)


def ensure_app_tables() -> None:
    engine = get_sync_engine()

    if _is_fresh_database(engine):
        # Установка с нуля: создаём всю схему из моделей и выходим — точечные
        # ALTER ниже не нужны, свежие таблицы уже со всеми колонками.
        logger.info("База пустая — создаём схему целиком")
        Base.metadata.create_all(bind=engine)
        logger.info("Схема создана: таблиц %s", len(Base.metadata.tables))
        return

    for model in _NEW_TABLES:
        # checkfirst=True => CREATE выполняется, только если таблицы ещё нет.
        model.__table__.create(bind=engine, checkfirst=True)
        logger.info("Таблица %s готова", model.__tablename__)

    # Колонки суточного лимита и проекта на профиле SMTP (только Postgres).
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            for ddl in _SMTP_COLUMN_ALTERS:
                conn.execute(text(ddl))
        logger.info("Колонки лимита отправки и project_id на mail_usersettingssmtp готовы")

        with engine.begin() as conn:
            for ddl in _LOG_COLUMN_ALTERS:
                conn.execute(text(ddl))
        logger.info("Колонки трекинга на mail_massmaillog готовы")

        with engine.begin() as conn:
            for ddl in _CAMPAIGN_COLUMN_ALTERS:
                conn.execute(text(ddl))
        logger.info("Колонка run_token на mail_massmailcampaign готова")

        with engine.begin() as conn:
            for ddl in _TEMPLATE_COLUMN_ALTERS:
                conn.execute(text(ddl))
        logger.info("Колонки видимости на mail_messagetemplates готовы")

        with engine.begin() as conn:
            for ddl in _CORRESPONDENCE_COLUMN_ALTERS:
                conn.execute(text(ddl))
        logger.info("Колонка source_message_id на cbmail_correspondence готова")


def resume_limit_deferred_campaigns() -> None:
    """Вернуть в работу рассылки, отложенные из-за лимита ящика (при старте).

    Сбой здесь не должен мешать запуску: рассылки тогда просто дождутся
    назначенного им времени, как и раньше.
    """
    from datetime import datetime, timezone

    from cbmail.db.session import sync_session_scope
    from cbmail.services.campaign_sender import resume_limit_deferred

    try:
        with sync_session_scope() as session:
            resumed = resume_limit_deferred(session, datetime.now(timezone.utc))
        if resumed:
            logger.info("Возобновлены рассылки, отложенные из-за лимита: %s", resumed)
    except Exception:
        logger.exception("Не удалось возобновить рассылки, отложенные из-за лимита")


# Прежнее имя — чтобы не ломать внешние вызовы, если где-то остались.
def ensure_session_table() -> None:
    ensure_app_tables()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ensure_app_tables()
    # Первый администратор — только для чистой установки; на существующей
    # функция сразу выходит, увидев, что пользователи уже есть.
    ensure_first_admin()
    # Почтовые ящики из окружения. Строго после администратора: профиль
    # принадлежит пользователю, и заводить его не на кого, пока того нет.
    ensure_smtp_profiles()
    resume_limit_deferred_campaigns()
    print("cbmail tables: ok")
