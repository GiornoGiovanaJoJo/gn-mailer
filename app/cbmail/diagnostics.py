"""Отчёт «почему письма не уходят» — для кнопки «Диагностика» в Gravity RPA.

Агент обновлений (``fleet_agent.py``) запускает его внутри cbmail-web:

    docker compose exec -T cbmail-web python -m cbmail.diagnostics

и кладёт вывод в журнал задания. Отчёт читает человек, который потом пересылает
его разработчику, поэтому:

* сверху — «ИТОГ»: найденные проблемы обычными словами. Пустой итог значит, что
  приложение со своей стороны поломок не видит;
* ниже — подробности по разделам: база, Redis и очереди Celery, живые воркеры,
  лицензия, кампании, ошибки отправки, ящики SMTP;
* каждый раздел проверяется отдельно: упавшая проверка попадает в отчёт
  строкой «не удалось: …» и не обрывает остальные.

Ничего не меняет: только читает. Пароли ящиков не выводятся. Код возврата
всегда 0 — это отчёт, а не проверка.
"""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

LOG_SENT = "sent"
LOG_FAILED = "failed"
LOG_SYSTEM = "system"

#: Очереди Celery (см. workers/celery_app.py).
QUEUES = ("campaigns", "maintenance")

#: Сколько последних ошибок отправки показывать.
ERRORS_SHOWN = 12


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _ago(moment: datetime | None, now: datetime) -> str:
    moment = _as_utc(moment)
    if moment is None:
        return "никогда"
    minutes = int((now - moment).total_seconds() // 60)
    if minutes < 1:
        return "только что"
    if minutes < 60:
        return f"{minutes} мин назад"
    if minutes < 48 * 60:
        return f"{minutes // 60} ч {minutes % 60} мин назад"
    return f"{minutes // 1440} дн назад"


def _short(text: str | None, limit: int = 300) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Report:
    def __init__(self) -> None:
        self.problems: list[str] = []
        self.lines: list[str] = []

    def section(self, title: str) -> None:
        self.lines.append("")
        self.lines.append(f"=== {title} ===")

    def say(self, text: str = "") -> None:
        self.lines.append(text)

    def problem(self, text: str) -> None:
        self.problems.append(text)
        self.lines.append(f"  ПРОБЛЕМА: {text}")

    def run(self, title: str, check: Callable[[Report], None]) -> None:
        self.section(title)
        try:
            check(self)
        except Exception as exc:
            self.problem(f"{title}: проверка не удалась — {type(exc).__name__}: {_short(str(exc))}")

    def render(self) -> str:
        head = ["ИТОГ"]
        if self.problems:
            head += [f"  {i}. {p}" for i, p in enumerate(self.problems, 1)]
        else:
            head.append("  Приложение проблем не видит.")
        return "\n".join(head + self.lines)


# --- Проверки -----------------------------------------------------------------


def check_database(report: Report) -> None:
    from sqlalchemy import text

    from cbmail.db.session import get_sync_engine

    with get_sync_engine().connect() as conn:
        conn.execute(text("select 1"))
    report.say("PostgreSQL: подключение есть")


def check_redis(report: Report) -> None:
    import redis

    from cbmail.workers.celery_app import celery_app

    url = celery_app.conf.broker_url
    client = redis.Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5)
    client.ping()
    report.say(f"Redis: отвечает ({url})")
    for queue in QUEUES:
        waiting = client.llen(queue)
        report.say(f"  очередь {queue}: ждут {waiting} задач")
        if queue == "maintenance" and waiting > 5:
            report.problem(
                f"В очереди maintenance копятся задачи ({waiting}) — планировщик их не разбирает. "
                "Скорее всего, контейнер cbmail-scheduler не работает."
            )
    unacked = client.hlen("unacked")
    if unacked:
        report.say(f"  взято воркерами, ещё не завершено: {unacked}")


def check_workers(report: Report) -> None:
    from cbmail.workers.celery_app import celery_app

    replies = celery_app.control.ping(timeout=3) or []
    names = sorted(name for reply in replies for name in reply)
    if names:
        report.say("Отвечают воркеры: " + ", ".join(names))
    else:
        report.say("Ни один воркер Celery не ответил")
    if not any(n.startswith("campaigns@") for n in names):
        report.problem(
            "Воркер рассылок (cbmail-worker) не отвечает — письма не отправляются. "
            "Причину ищите в логе контейнера cbmail-worker ниже."
        )
    if not any(n.startswith("maintenance@") for n in names):
        report.problem(
            "Планировщик (cbmail-scheduler) не отвечает — запланированные рассылки не запускаются. "
            "Причину ищите в логе контейнера cbmail-scheduler ниже."
        )


def check_license(report: Report) -> None:
    from cbmail.core.licensing import verify_license

    ok, reason = verify_license(force=True)
    report.say(f"Лицензия: {'в порядке' if ok else 'НЕДЕЙСТВИТЕЛЬНА'} ({reason})")
    if not ok:
        report.problem(f"Лицензия недействительна ({reason}) — воркер пропускает все рассылки.")


def check_campaigns(report: Report, now: datetime | None = None) -> None:
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from cbmail.db.models import Campaign, CampaignLog
    from cbmail.db.session import get_sync_engine
    from cbmail.domain.campaign import CampaignStatus

    now = now or datetime.now(timezone.utc)
    with Session(get_sync_engine()) as session:
        counts = dict(session.execute(select(Campaign.status, func.count()).group_by(Campaign.status)).all())
        if not counts:
            report.say("Кампаний нет")
            return
        parts = []
        for status, count in sorted(counts.items()):
            try:
                label = CampaignStatus(status).label
            except ValueError:
                label = status
            parts.append(f"{label}: {count}")
        report.say("По статусам: " + ", ".join(parts))

        sent_hour, sent_day = (
            session.execute(
                select(func.count()).where(CampaignLog.status == LOG_SENT, CampaignLog.created_at >= since)
            ).scalar_one()
            for since in (now - timedelta(hours=1), now - timedelta(days=1))
        )
        last_sent = session.execute(
            select(func.max(CampaignLog.created_at)).where(CampaignLog.status == LOG_SENT)
        ).scalar_one_or_none()
        report.say(f"Отправлено писем: за час {sent_hour}, за сутки {sent_day}; последнее — {_ago(last_sent, now)}")

        waiting = counts.get(CampaignStatus.QUEUED.value, 0) + counts.get(CampaignStatus.SENDING.value, 0)
        if waiting and not sent_hour:
            report.problem(
                f"Есть кампании «В очереди»/«Отправляется» ({waiting}), но за последний час не ушло ни одного письма."
            )

        queued = session.execute(
            select(Campaign.id, Campaign.name, Campaign.updated_at)
            .where(Campaign.status == CampaignStatus.QUEUED.value)
            .order_by(Campaign.updated_at)
            .limit(15)
        ).all()
        if queued:
            report.say("В очереди:")
            for cid, name, updated in queued:
                report.say(f"  #{cid} {_short(name, 60)} — с {_ago(updated, now)}")
            oldest = _as_utc(queued[0][2])
            if oldest and oldest < now - timedelta(minutes=30):
                report.problem(
                    f"Кампания #{queued[0][0]} стоит «В очереди» {_ago(oldest, now).replace(' назад', '')} — "
                    "воркер рассылок её не забирает."
                )

        active = session.execute(
            select(Campaign.id, Campaign.name, Campaign.updated_at, Campaign.sent_count, Campaign.total_recipients)
            .where(Campaign.status == CampaignStatus.SENDING.value)
            .order_by(Campaign.updated_at)
            .limit(15)
        ).all()
        if active:
            report.say("Отправляются:")
            for cid, name, updated, sent, total in active:
                report.say(f"  #{cid} {_short(name, 60)} — {sent}/{total}, активность {_ago(updated, now)}")

        future = session.execute(
            select(Campaign.id, Campaign.name, Campaign.scheduled_time)
            .where(
                Campaign.status == CampaignStatus.SCHEDULED.value,
                Campaign.scheduled_time.is_not(None),
            )
            .order_by(Campaign.scheduled_time)
            .limit(15)
        ).all()
        if future:
            report.say("Запланированы:")
            for cid, name, when in future:
                when = _as_utc(when)
                stamp = when.strftime("%d.%m.%Y %H:%M UTC") if when else "—"
                overdue = when is not None and when < now - timedelta(minutes=10)
                reason = session.execute(
                    select(CampaignLog.error_message)
                    .where(CampaignLog.campaign_id == cid, CampaignLog.email == LOG_SYSTEM)
                    .order_by(CampaignLog.id.desc())
                    .limit(1)
                ).scalar_one_or_none()
                note = "  ← время прошло, а рассылка не началась" if overdue else ""
                report.say(f"  #{cid} {_short(name, 60)} — на {stamp}{note}")
                if reason:
                    report.say(f"      последняя запись: {_short(reason, 200)}")
            overdue_ids = [
                cid for cid, _, when in future if _as_utc(when) and _as_utc(when) < now - timedelta(minutes=10)
            ]
            if overdue_ids:
                report.problem(
                    "Время запуска прошло, а кампании всё ещё «Запланирована»: "
                    + ", ".join(f"#{c}" for c in overdue_ids[:10])
                    + " — планировщик (cbmail-scheduler) их не забирает."
                )


def check_send_errors(report: Report, now: datetime | None = None) -> None:
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from cbmail.db.models import CampaignLog
    from cbmail.db.session import get_sync_engine

    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=1)
    with Session(get_sync_engine()) as session:
        failed_day = session.execute(
            select(func.count()).where(
                CampaignLog.status == LOG_FAILED,
                CampaignLog.email != LOG_SYSTEM,
                CampaignLog.created_at >= since,
            )
        ).scalar_one()
        report.say(f"Неудачных отправок за сутки: {failed_day}")

        grouped = session.execute(
            select(CampaignLog.error_message, func.count(), func.max(CampaignLog.created_at))
            .where(
                CampaignLog.status == LOG_FAILED,
                CampaignLog.email != LOG_SYSTEM,
                CampaignLog.created_at >= since,
            )
            .group_by(CampaignLog.error_message)
            .order_by(func.count().desc())
            .limit(8)
        ).all()
        if grouped:
            report.say("Частые ошибки за сутки:")
            for message, count, last in grouped:
                report.say(f"  ×{count} (последняя {_ago(last, now)}): {_short(message, 250)}")

        recent = session.execute(
            select(
                CampaignLog.created_at,
                CampaignLog.campaign_id,
                CampaignLog.email,
                CampaignLog.status,
                CampaignLog.error_message,
            )
            .where(CampaignLog.status != LOG_SENT, CampaignLog.error_message.is_not(None))
            .order_by(CampaignLog.id.desc())
            .limit(ERRORS_SHOWN)
        ).all()
        if recent:
            report.say("Последние записи с ошибками и переносами:")
            for created, cid, email, status, message in recent:
                stamp = _as_utc(created).strftime("%d.%m %H:%M") if created else "—"
                who = "кампания" if email == LOG_SYSTEM else email
                report.say(f"  {stamp} #{cid} {who} [{status}]: {_short(message, 250)}")

        sent_day = session.execute(
            select(func.count()).where(CampaignLog.status == LOG_SENT, CampaignLog.created_at >= since)
        ).scalar_one()
        if failed_day >= 20 and failed_day > sent_day:
            top = _short(grouped[0][0], 200) if grouped else "см. ниже"
            report.problem(
                f"За сутки неудачных отправок ({failed_day}) больше, чем удачных ({sent_day}). Чаще всего: {top}"
            )


def check_smtp(report: Report, connect: bool = True) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from cbmail.db.models import SmtpProfile
    from cbmail.db.session import get_sync_engine

    with Session(get_sync_engine()) as session:
        profiles = session.execute(select(SmtpProfile).order_by(SmtpProfile.id)).scalars().all()
        if not profiles:
            report.problem("Нет ни одного ящика SMTP — отправлять не с чего.")
            return
        for p in profiles:
            limit = "без лимита"
            if p.send_limit_enabled:
                limit = f"лимит: {p.daily_limit or '—'}/сутки, {p.hourly_limit or '—'}/час"
            check = ""
            if p.last_check_time:
                check = f", последняя проверка: {'успешно' if p.last_check_success else 'ОШИБКА'}"
            report.say(
                f"#{p.id} {p.email_host_user or '—'} → {p.email_host or '—'}:{p.email_port or '—'} "
                f"({'SSL' if p.email_use_ssl else 'TLS' if p.email_use_tls else 'без шифрования'}), {limit}{check}"
            )
            if p.last_error and not p.last_check_success:
                report.say(f"    последняя ошибка ящика: {_short(p.last_error, 250)}")
            if connect and p.email_host:
                try:
                    port = int(p.email_port or (465 if p.email_use_ssl else 587))
                    socket.create_connection((p.email_host, port), timeout=5).close()
                    report.say(f"    сервер {p.email_host}:{port} доступен по сети")
                except (OSError, ValueError) as exc:
                    report.problem(f"SMTP-сервер ящика #{p.id} ({p.email_host}:{p.email_port}) недоступен: {exc}")


def build_report() -> Report:
    report = Report()
    report.run("База данных", check_database)
    report.run("Redis и очереди", check_redis)
    report.run("Воркеры Celery", check_workers)
    report.run("Лицензия", check_license)
    report.run("Кампании", check_campaigns)
    report.run("Ошибки отправки", check_send_errors)
    report.run("Ящики SMTP", check_smtp)
    return report


def main() -> int:
    try:
        print(build_report().render())
    except Exception as exc:
        print(f"Отчёт приложения собрать не удалось: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
