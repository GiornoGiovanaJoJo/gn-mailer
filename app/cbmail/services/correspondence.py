"""Канцелярия: регистрация писем, привязка ответов, сроки — поверх БД.

Связывает чистую доменную логику (:mod:`cbmail.domain.correspondence`) с
хранилищем (таблицы ``cbmail_correspondence*``) и отправкой. Работает только при
включённом флаге ``correspondence_enabled`` — вызывающий код проверяет флаг и не
трогает письма обычной рассылки, если канцелярия выключена.

Все функции принимают синхронную ``Session`` (как сервис отправки): канцелярия
вызывается из того же блокирующего контура, что и SMTP.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cbmail.core.config import get_settings
from cbmail.db.models import ContactCard, Correspondence, CorrespondenceEvent, DeadlineRuleRow
from cbmail.domain.correspondence import contacts, deadlines, numbering, reply_link
from cbmail.domain.correspondence.events import EventType
from cbmail.domain.emails import email_domain, normalize_email


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- Справочник контрагентов поверх таблицы cbmail_contact -------------------


@dataclass
class DbContactDirectory:
    """Реализация :class:`contacts.ContactDirectory` поверх ``cbmail_contact``."""

    session: Session

    def by_email(self, email: str) -> contacts.ContactCard | None:
        row = self.session.execute(
            select(ContactCard).where(ContactCard.email == normalize_email(email)).limit(1)
        ).scalar_one_or_none()
        return contacts.ContactCard(row.card_id, row.title) if row else None

    def by_domain(self, domain: str) -> contacts.ContactCard | None:
        row = self.session.execute(
            select(ContactCard).where(ContactCard.domain == (domain or "").lower()).limit(1)
        ).scalar_one_or_none()
        return contacts.ContactCard(row.card_id, row.title) if row else None


# --- Журнал событий ----------------------------------------------------------


def log_event(
    session: Session,
    *,
    tracking_id: str,
    type: EventType,
    correspondence_id: int | None = None,
    actor: str | None = None,
    at: datetime | None = None,
    **payload: object,
) -> CorrespondenceEvent:
    event = CorrespondenceEvent(
        correspondence_id=correspondence_id,
        tracking_id=tracking_id,
        type=type.value,
        actor=actor,
        payload=json.dumps(payload, ensure_ascii=False) if payload else "",
        at=at or _utcnow(),
    )
    session.add(event)
    return event


# --- Правила автоназначения срока ответа (ТЗ 2.6) ---------------------------


def load_deadline_rules(session: Session) -> list[deadlines.DeadlineRule]:
    """Включённые правила в порядке применения.

    Срок ставит первое подошедшее правило, поэтому порядок — часть настройки, а
    не деталь выборки: сортируем по ``priority``, при равном — по ``id``, чтобы
    два правила с одинаковым приоритетом применялись в порядке создания, а не
    как ляжет план запроса.
    """
    rows = (
        session.execute(
            select(DeadlineRuleRow)
            .where(DeadlineRuleRow.enabled.is_(True))
            .order_by(DeadlineRuleRow.priority.asc(), DeadlineRuleRow.id.asc())
        )
        .scalars()
        .all()
    )
    return [
        deadlines.DeadlineRule(
            hours=row.hours,
            message_type=row.message_type or None,
            recipient_domain=row.recipient_domain or None,
            subject_contains=row.subject_contains or None,
        )
        for row in rows
    ]


# --- Нумерация ---------------------------------------------------------------


def _next_sequence(session: Session, direction: numbering.Direction, year: int) -> int:
    """Следующий порядковый номер в пределах направления и года.

    ``max+1`` вместо ``count+1``: после удаления записи номера не должны
    переиспользоваться. Гонку двух параллельных регистраций ловит уникальное
    ограничение ``cbmail_correspondence_regnum_uniq`` — повтор делает
    :func:`_insert_with_number`.
    """
    current = session.execute(
        select(func.coalesce(func.max(Correspondence.sequence), 0)).where(
            Correspondence.direction == direction.value, Correspondence.year == year
        )
    ).scalar_one()
    return int(current) + 1


#: Сколько раз пробовать занять номер, если его перехватили. Рассылка идёт с
#: нескольких ящиков одновременно, каждый в своём потоке и своей сессии, —
#: столкновение на соседнем номере там обычное дело, а не исключительный случай.
_SEQUENCE_ATTEMPTS = 8


def _insert_with_number(
    session: Session,
    direction: numbering.Direction,
    year: int,
    build: Callable[[int, numbering.RegistrationNumber], Correspondence],
) -> Correspondence:
    """Вставить запись, заняв следующий свободный порядковый номер.

    Номер выбирается и занимается в одной попытке: между чтением ``max`` и
    вставкой другой поток может занять то же значение. Тогда срабатывает
    уникальное ограничение, попытка откатывается до точки сохранения (остальная
    незакоммиченная работа вызывающего при этом цела) и номер берётся заново.
    """
    for attempt in range(_SEQUENCE_ATTEMPTS):
        sequence = _next_sequence(session, direction, year)
        reg = numbering.make_registration_number(direction, sequence, year=year)
        record = build(sequence, reg)
        try:
            with session.begin_nested():
                session.add(record)
                session.flush()  # нужен record.id для журнала
        except IntegrityError:
            if attempt == _SEQUENCE_ATTEMPTS - 1:
                raise
            # Откат точки сохранения уже убрал запись из сессии — добавлять её
            # повторно нельзя, на следующей попытке собираем новую.
            continue
        return record
    raise AssertionError("недостижимо")  # pragma: no cover


# --- Регистрация исходящего письма ------------------------------------------


@dataclass(frozen=True, slots=True)
class OutgoingRegistration:
    correspondence: Correspondence
    headers: dict[str, str]
    tagged_subject: str


def register_outgoing(
    session: Session,
    *,
    from_email: str,
    to_email: str,
    subject: str,
    campaign_id: int | None = None,
    message_type: str | None = None,
    deadline_rules: list[deadlines.DeadlineRule] | None = None,
    actor: str | None = None,
    now: datetime | None = None,
) -> OutgoingRegistration:
    """Зарегистрировать исходящее письмо: номер, tracking, заголовки, журнал.

    Возвращает запись, служебные заголовки (их добавляют к письму перед
    отправкой) и тему со скрытой меткой. Контрагент и срок ответа проставляются
    автоматически, если найдены/настроены.

    ``deadline_rules`` не задан — правила берутся из настроек канцелярии
    (таблица ``cbmail_deadline_rule``). Явный пустой список значит «без срока»:
    так вызывающий может отключить автоназначение, не удаляя настройку.
    """
    settings = get_settings()
    now = now or _utcnow()
    year = now.year

    tracking_id = numbering.new_tracking_id(settings.correspondence_prefix, now)

    # Привязка к контрагенту по адресу получателя.
    match = contacts.match_contact(DbContactDirectory(session), to_email)

    # Срок ответа по правилам администратора (ТЗ 2.6).
    if deadline_rules is None:
        deadline_rules = load_deadline_rules(session)
    deadline_at = (
        deadlines.assign_deadline(
            deadline_rules,
            sent_at=now,
            message_type=message_type,
            recipient=to_email,
            subject=subject,
        )
        if deadline_rules
        else None
    )
    status = (
        deadlines.compute_status(deadline_at=deadline_at, replied_at=None, now=now).value
        if deadline_at
        else None
    )

    record = _insert_with_number(
        session,
        numbering.Direction.OUTGOING,
        year,
        lambda sequence, reg: Correspondence(
            direction=numbering.Direction.OUTGOING.value,
            reg_number=reg.format(),
            tracking_id=tracking_id,
            year=year,
            sequence=sequence,
            subject=subject[:255],
            from_email=from_email,
            to_email=to_email,
            message_type=message_type,
            contact_card_id=match.card.card_id if match.found else None,
            campaign_id=campaign_id,
            deadline_at=deadline_at,
            deadline_status=status,
        ),
    )

    log_event(
        session,
        tracking_id=tracking_id,
        type=EventType.REGISTERED,
        correspondence_id=record.id,
        actor=actor,
        at=now,
        reg_number=record.reg_number,
    )
    if match.found:
        log_event(
            session,
            tracking_id=tracking_id,
            type=EventType.CONTACT_MATCHED,
            correspondence_id=record.id,
            at=now,
            card_id=match.card.card_id,
            matched_by=match.matched_by,
        )
    if deadline_at:
        log_event(
            session,
            tracking_id=tracking_id,
            type=EventType.DEADLINE_SET,
            correspondence_id=record.id,
            at=now,
            deadline_at=deadline_at.isoformat(),
        )

    domain = email_domain(from_email) or "localhost"
    headers = reply_link.outgoing_headers(tracking_id, record.reg_number, domain)
    tagged = reply_link.tag_subject(subject, tracking_id)
    return OutgoingRegistration(correspondence=record, headers=headers, tagged_subject=tagged)


# --- Отметки о результате отправки ------------------------------------------
#
# Два вызова на письмо, одинаковые у одиночной отправки и у массовой рассылки.
# Вынесены сюда, чтобы «что пишется в журнал при отправке» было задано в одном
# месте: пока это жило в роутере писем, рассылка просто не записывала ничего.


def mark_sent(
    session: Session,
    registration: OutgoingRegistration,
    *,
    to_email: str,
    now: datetime | None = None,
) -> None:
    """Письмо ушло (ТЗ 2.4: статус доставки «отправлено» в журнале)."""
    log_event(
        session,
        tracking_id=registration.correspondence.tracking_id,
        type=EventType.SENT,
        correspondence_id=registration.correspondence.id,
        at=now,
        to=to_email,
    )


def mark_failed(
    session: Session,
    registration: OutgoingRegistration,
    *,
    error: str,
    now: datetime | None = None,
) -> None:
    """Письмо не ушло (ТЗ 2.4: статус доставки «ошибка» в журнале)."""
    log_event(
        session,
        tracking_id=registration.correspondence.tracking_id,
        type=EventType.DELIVERY_FAILED,
        correspondence_id=registration.correspondence.id,
        at=now,
        error=error[:2000],
    )


# --- Регистрация входящего письма (ТЗ 2.1) -----------------------------------


def register_incoming(
    session: Session,
    *,
    from_email: str,
    to_email: str,
    subject: str,
    message_id: str | None = None,
    in_reply_to_tracking_id: str | None = None,
    actor: str | None = None,
    now: datetime | None = None,
) -> Correspondence:
    """Поставить входящее письмо на учёт: номер ``ВХ-ГГГГ-NNNNNN`` и журнал.

    ТЗ 2.1 требует номер каждому обрабатываемому письму — и входящему тоже.
    Нумерация у входящих своя: сквозная в пределах года, независимая от
    исходящих (так принято в канцелярии и так устроено уникальное ограничение).

    Срок ответа здесь не назначается: он относится к НАШЕМУ письму, на которое
    мы ждём ответ, а не к чужому.
    """
    settings = get_settings()
    now = now or _utcnow()
    year = now.year

    tracking_id = numbering.new_tracking_id(settings.correspondence_prefix, now)
    match = contacts.match_contact(DbContactDirectory(session), from_email)

    record = _insert_with_number(
        session,
        numbering.Direction.INCOMING,
        year,
        lambda sequence, reg: Correspondence(
            direction=numbering.Direction.INCOMING.value,
            reg_number=reg.format(),
            tracking_id=tracking_id,
            year=year,
            sequence=sequence,
            subject=(subject or "")[:255],
            from_email=from_email,
            to_email=to_email,
            contact_card_id=match.card.card_id if match.found else None,
            in_reply_to_tracking_id=in_reply_to_tracking_id,
            source_message_id=(message_id or None),
        ),
    )

    log_event(
        session,
        tracking_id=tracking_id,
        type=EventType.REGISTERED,
        correspondence_id=record.id,
        actor=actor,
        at=now,
        reg_number=record.reg_number,
        message_id=message_id or "",
    )
    if match.found:
        log_event(
            session,
            tracking_id=tracking_id,
            type=EventType.CONTACT_MATCHED,
            correspondence_id=record.id,
            at=now,
            card_id=match.card.card_id,
            matched_by=match.matched_by,
        )
    return record


def find_by_tracking_id(session: Session, tracking_id: str) -> Correspondence | None:
    """Письмо по токену — для перехода «от ответа к исходному» (ТЗ 2.7)."""
    return session.execute(
        select(Correspondence).where(Correspondence.tracking_id == tracking_id).limit(1)
    ).scalar_one_or_none()


def replies_to(session: Session, tracking_id: str) -> list[Correspondence]:
    """Входящие, привязанные к этому исходящему письму."""
    return list(
        session.execute(
            select(Correspondence)
            .where(Correspondence.in_reply_to_tracking_id == tracking_id)
            .order_by(Correspondence.created_at.asc())
        ).scalars()
    )


# --- Привязка входящего ответа ----------------------------------------------


def match_incoming_reply(
    session: Session,
    *,
    headers: dict[str, str],
    subject: str | None,
    from_email: str | None = None,
    actor: str | None = None,
    now: datetime | None = None,
) -> Correspondence | None:
    """Найти исходное письмо по входящему ответу и зафиксировать ответ.

    Возвращает ИСХОДЯЩУЮ запись, к которой привязан ответ, либо ``None``, если
    письмо не является ответом на нашу корреспонденцию. Повторная привязка того
    же ответа не перезаписывает время первого ответа.
    """
    now = now or _utcnow()
    tracking_id = reply_link.extract_tracking_id(headers, subject)
    if not tracking_id:
        return None

    original = session.execute(
        select(Correspondence).where(Correspondence.tracking_id == tracking_id).limit(1)
    ).scalar_one_or_none()
    if original is None:
        return None

    if original.replied_at is None:
        original.replied_at = now
        original.deadline_status = deadlines.compute_status(
            deadline_at=original.deadline_at, replied_at=now, now=now
        ).value

    log_event(
        session,
        tracking_id=tracking_id,
        type=EventType.REPLY_LINKED,
        correspondence_id=original.id,
        actor=actor,
        at=now,
        from_email=from_email or "",
        late=deadlines.answered_late(original.deadline_at, now),
    )
    return original


# --- Пересчёт статусов сроков (для планировщика напоминаний) ------------------


def refresh_deadline_statuses(session: Session, *, now: datetime | None = None) -> int:
    """Перевести просроченные ожидающие письма в статус «просрочен».

    Возвращает число писем, у которых статус сменился. Запускается периодически;
    на каждое нарушение пишет событие ``deadline_breached`` — на нём строятся
    уведомления.
    """
    now = now or _utcnow()
    rows = session.execute(
        select(Correspondence).where(
            Correspondence.replied_at.is_(None),
            Correspondence.deadline_at.is_not(None),
            Correspondence.deadline_at < now,
            Correspondence.deadline_status != deadlines.DeadlineStatus.OVERDUE.value,
        )
    ).scalars().all()
    for row in rows:
        row.deadline_status = deadlines.DeadlineStatus.OVERDUE.value
        log_event(
            session,
            tracking_id=row.tracking_id,
            type=EventType.DEADLINE_BREACHED,
            correspondence_id=row.id,
            at=now,
            deadline_at=row.deadline_at.isoformat() if row.deadline_at else "",
        )
    return len(rows)


def mark_breaching_soon(
    session: Session, *, within: timedelta, now: datetime | None = None
) -> list[Correspondence]:
    """Отметить письма, у которых срок истекает в ближайшее время.

    Предупредить заранее полезнее, чем сообщить о факте просрочки: по ТЗ 2.6
    уведомление формируется «при наступлении ИЛИ нарушении срока». Событие
    пишется один раз на письмо — повторная отметка не нужна, напоминать о том
    же сроке каждую минуту нельзя.
    """
    now = now or _utcnow()
    already = select(CorrespondenceEvent.tracking_id).where(
        CorrespondenceEvent.type == EventType.DEADLINE_SOON.value
    )
    rows = (
        session.execute(
            select(Correspondence).where(
                Correspondence.replied_at.is_(None),
                Correspondence.deadline_at.is_not(None),
                Correspondence.deadline_at >= now,
                Correspondence.deadline_at <= now + within,
                Correspondence.tracking_id.not_in(already),
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        log_event(
            session,
            tracking_id=row.tracking_id,
            type=EventType.DEADLINE_SOON,
            correspondence_id=row.id,
            at=now,
            deadline_at=row.deadline_at.isoformat() if row.deadline_at else "",
        )
    return list(rows)


# --- Уведомления о сроках (ТЗ 2.6) ------------------------------------------


@dataclass(frozen=True, slots=True)
class Notice:
    """Готовое уведомление: кому, с какой темой и текстом."""

    to_email: str
    subject: str
    body: str
    correspondence: Correspondence


#: Какие события требуют уведомить сотрудника и с какой формулировкой.
_NOTICE_SUBJECTS = {
    EventType.DEADLINE_SOON: "Истекает срок ответа",
    EventType.DEADLINE_BREACHED: "Просрочен срок ответа",
}


def pending_notices(session: Session, *, limit: int = 200) -> list[Notice]:
    """Что нужно разослать: события о сроках, по которым ещё не уведомляли.

    «Ещё не уведомляли» определяется по журналу, а не по флагу на письме: тот
    же журнал потом отвечает на вопрос «а нас предупреждали и когда».

    Адресат — ящик, с которого письмо ушло: другого признака автора у записи
    нет, а именно за этим ящиком следит тот, кто письмо отправил.
    """
    notified = select(CorrespondenceEvent.correspondence_id).where(
        CorrespondenceEvent.type == EventType.NOTIFIED.value
    )
    events = (
        session.execute(
            select(CorrespondenceEvent)
            .where(
                CorrespondenceEvent.type.in_([t.value for t in _NOTICE_SUBJECTS]),
                CorrespondenceEvent.correspondence_id.is_not(None),
                CorrespondenceEvent.correspondence_id.not_in(notified),
            )
            .order_by(CorrespondenceEvent.at.asc())
            .limit(limit)
        )
        .scalars()
        .all()
    )

    notices: list[Notice] = []
    for event in events:
        record = session.get(Correspondence, event.correspondence_id)
        if record is None or not record.from_email:
            continue
        notices.append(
            Notice(
                to_email=record.from_email,
                subject=f"{_NOTICE_SUBJECTS[EventType(event.type)]}: {record.reg_number}",
                body=_notice_body(record, EventType(event.type)),
                correspondence=record,
            )
        )
    return notices


def _notice_body(record: Correspondence, type: EventType) -> str:
    deadline = (
        record.deadline_at.strftime("%d.%m.%Y %H:%M") if record.deadline_at else "не задан"
    )
    head = (
        "Срок ответа истекает."
        if type is EventType.DEADLINE_SOON
        else "Срок ответа истёк, ответ не получен."
    )
    return (
        f"{head}\n\n"
        f"Регистрационный номер: {record.reg_number}\n"
        f"Тема: {record.subject or '—'}\n"
        f"Получатель: {record.to_email or '—'}\n"
        f"Срок ответа: {deadline}\n"
    )


def mark_notified(
    session: Session, notice: Notice, *, now: datetime | None = None, error: str = ""
) -> None:
    """Записать, что уведомление отправлено (или не отправлено — с причиной).

    Отметка ставится и при неудаче: иначе недоступный почтовый сервер превратил
    бы одно просроченное письмо в бесконечную очередь попыток, по одной в
    минуту на каждый тик планировщика.
    """
    log_event(
        session,
        tracking_id=notice.correspondence.tracking_id,
        type=EventType.NOTIFIED,
        correspondence_id=notice.correspondence.id,
        at=now,
        to=notice.to_email,
        error=error[:500],
    )


def within_hours(hours: int) -> timedelta:
    """Утилита для правил напоминаний: срок «скоро» = в пределах N часов."""
    return timedelta(hours=hours)
