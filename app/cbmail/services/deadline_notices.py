"""Уведомления о сроках ответа (ТЗ 2.6).

ТЗ требует: «Система должна отслеживать факт получения ответа на письмо с
установленным сроком и формировать уведомление (внутреннее или по почте) при
наступлении или нарушении срока». Домен уже умеет считать статусы, журнал —
хранить события; здесь они соединяются с отправкой и запускаются по расписанию.

Один проход делает три вещи подряд, и порядок важен:

1. переводит просроченные письма в статус «просрочен» (события ``breached``);
2. отмечает письма, срок которых истекает в ближайшие часы (``deadline_soon``);
3. рассылает уведомления по тем событиям, о которых ещё не сообщали.

Адресат уведомления — ящик, с которого ушло письмо: другого признака автора у
записи нет, а именно за этим ящиком следит тот, кто письмо отправил. Через него
же уведомление и уходит — отдельный «служебный» ящик настраивать не нужно.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbmail.core.config import get_settings
from cbmail.db.models import SmtpProfile
from cbmail.domain.emails import normalize_email
from cbmail.services import correspondence as corr_svc
from cbmail.smtp.sender import (
    OutgoingMessage,
    SmtpCredentials,
    SmtpError,
    SmtpSession,
    resolve_from_email,
)

logger = logging.getLogger(__name__)

#: За сколько часов до срока предупреждать. Сутки — рабочий день на то, чтобы
#: успеть ответить; предупреждение «за час» пришло бы, когда делать уже поздно.
DEFAULT_WARN_AHEAD = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class NoticeRun:
    overdue: int = 0       # писем переведено в «просрочен»
    warned: int = 0        # писем отмечено как «срок скоро истечёт»
    sent: int = 0          # уведомлений отправлено
    failed: int = 0        # уведомлений не удалось отправить


def run(
    session: Session,
    *,
    now: datetime | None = None,
    warn_ahead: timedelta = DEFAULT_WARN_AHEAD,
) -> NoticeRun:
    """Пересчитать сроки и разослать накопившиеся уведомления."""
    if not get_settings().correspondence_enabled:
        return NoticeRun()

    now = now or datetime.now(timezone.utc)

    overdue = corr_svc.refresh_deadline_statuses(session, now=now)
    warned = corr_svc.mark_breaching_soon(session, within=warn_ahead, now=now)
    session.commit()

    sent = failed = 0
    for notice in corr_svc.pending_notices(session):
        error = _deliver(session, notice)
        if error:
            failed += 1
        else:
            sent += 1
        # Отметка ставится и при неудаче — см. corr_svc.mark_notified: иначе
        # недоступный почтовый сервер превратил бы одно просроченное письмо в
        # бесконечную очередь попыток, по одной на каждый тик планировщика.
        corr_svc.mark_notified(session, notice, now=now, error=error)
        session.commit()

    return NoticeRun(overdue=overdue, warned=len(warned), sent=sent, failed=failed)


def _deliver(session: Session, notice: corr_svc.Notice) -> str:
    """Отправить одно уведомление. Возвращает текст ошибки или пустую строку."""
    profile = _profile_for(session, notice.to_email)
    if profile is None:
        # Не ошибка доставки, а нехватка настройки: письмо ушло с ящика,
        # которого в системе уже нет (профиль удалили или переименовали).
        return f"нет почтового профиля для {notice.to_email}"

    credentials = SmtpCredentials.from_profile(profile)
    message = OutgoingMessage(
        subject=notice.subject,
        text_body=notice.body,
        html_body=None,
        from_email=resolve_from_email(credentials, profile.default_from_email),
    )
    try:
        with SmtpSession(credentials) as smtp:
            smtp.send(message, notice.to_email)
    except SmtpError as exc:
        logger.warning(
            "Уведомление о сроке по письму %s не отправлено: %s",
            notice.correspondence.reg_number,
            exc,
        )
        return str(exc)
    return ""


def _profile_for(session: Session, email: str) -> SmtpProfile | None:
    """Профиль того ящика, с которого ушло письмо.

    Сравниваем и с адресом «От кого», и с логином: в одних профилях заполнено
    первое, в других — только второе, а нормализация снимает разницу регистра.
    """
    target = normalize_email(email)
    for profile in session.execute(select(SmtpProfile)).scalars():
        candidates = {
            normalize_email(profile.default_from_email or ""),
            normalize_email(profile.email_host_user or ""),
        }
        if target in candidates:
            return profile
    return None
