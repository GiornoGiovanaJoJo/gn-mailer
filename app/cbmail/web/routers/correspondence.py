"""Канцелярия: список корреспонденции и карточка письма с журналом событий.

Раздел доступен только при включённом флаге ``correspondence_enabled`` — иначе
маршруты уводят на рассылки, а пункт меню не показывается. Это даёт «одинаковый
по функционалу» продукт: установка с канцелярией видит нумерацию и трекинг,
установка обычной рассылки — нет, из одного кода.
"""

from __future__ import annotations

import json
import re

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from cbmail.core.config import get_settings
from cbmail.db.models import (
    ContactCard,
    Correspondence,
    CorrespondenceEvent,
    DeadlineRuleRow,
)
from cbmail.domain.correspondence.deadlines import DeadlineStatus
from cbmail.domain.emails import email_domain, normalize_email
from cbmail.web.deps import get_db, redirect, require_user, verify_csrf
from cbmail.web.pagination import Page, offset, parse_page

router = APIRouter(prefix="/correspondence")

_PER_PAGE = 30


def _enabled() -> bool:
    return get_settings().correspondence_enabled


@router.get("/")
async def list_correspondence(
    request: Request,
    user=Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    if not _enabled():
        return redirect("/campaigns/", err="Раздел «Корреспонденция» выключен.")

    page_no = parse_page(request.query_params.get("page"))
    status = (request.query_params.get("status") or "").strip()
    query = (request.query_params.get("q") or "").strip()

    where = []
    if status in {s.value for s in DeadlineStatus}:
        where.append(Correspondence.deadline_status == status)
    if query:
        where.append(_search_condition(query))

    total = (
        await db.execute(select(func.count()).select_from(Correspondence).where(*where))
    ).scalar() or 0
    rows = await db.execute(
        select(Correspondence)
        .where(*where)
        .order_by(Correspondence.created_at.desc())
        .offset(offset(page_no, _PER_PAGE))
        .limit(_PER_PAGE)
    )
    page = Page(items=list(rows.scalars()), page=page_no, per_page=_PER_PAGE, total=total)

    # Счётчики по статусам сроков — для плашек-фильтров. Без учёта поиска:
    # плашки показывают, сколько писем в каждом состоянии ВСЕГО, иначе цифры
    # прыгали бы при наборе строки поиска и ничего бы не значили.
    counts = dict(
        (
            await db.execute(
                select(Correspondence.deadline_status, func.count()).group_by(
                    Correspondence.deadline_status
                )
            )
        ).all()
    )
    return render_correspondence(request, page, counts, status, query)


def _search_condition(query: str):
    """Поиск письма по номеру, токену, теме или адресу (ТЗ 2.3).

    Первый пункт 2.3 — «поиск и отслеживание статуса письма по присвоенному
    уникальному ID». Ищем по обоим идентификаторам сразу: человек приходит и с
    регистрационным номером из документа, и с токеном из заголовков письма.
    Тема и адрес добавлены потому, что номер под рукой есть не всегда.
    """
    pattern = f"%{query.lower()}%"
    return or_(
        func.lower(Correspondence.reg_number).like(pattern),
        func.lower(Correspondence.tracking_id).like(pattern),
        func.lower(Correspondence.subject).like(pattern),
        func.lower(Correspondence.to_email).like(pattern),
        func.lower(Correspondence.from_email).like(pattern),
    )


# --- Правила автоназначения срока ответа (ТЗ 2.6) ----------------------------
#
# Маршруты объявлены ДО ``/{corr_id}``: иначе путь ``/correspondence/rules``
# совпал бы с шаблоном идентификатора письма и отдавал 422 вместо страницы.


@router.get("/rules")
async def list_rules(
    request: Request,
    user=Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    if not _enabled():
        return redirect("/campaigns/", err="Раздел «Корреспонденция» выключен.")

    rows = await db.execute(
        select(DeadlineRuleRow).order_by(DeadlineRuleRow.priority.asc(), DeadlineRuleRow.id.asc())
    )
    from cbmail.web.templating import render

    return render(request, "correspondence/rules.html", {"rules": list(rows.scalars())})


@router.post("/rules", dependencies=[Depends(verify_csrf)])
async def save_rule(
    request: Request,
    user=Depends(require_user),
    db: AsyncSession = Depends(get_db),
    action: str = Form(""),
    rule_id: str = Form(""),
    hours: str = Form(""),
    priority: str = Form("100"),
    message_type: str = Form(""),
    recipient_domain: str = Form(""),
    subject_contains: str = Form(""),
    comment: str = Form(""),
):
    if not _enabled():
        return redirect("/campaigns/", err="Раздел «Корреспонденция» выключен.")

    if action in {"delete", "toggle"}:
        rule = (
            await db.execute(select(DeadlineRuleRow).where(DeadlineRuleRow.id == _int(rule_id, 0)))
        ).scalar_one_or_none()
        if rule is None:
            return redirect("/correspondence/rules", err="Правило не найдено.")
        if action == "delete":
            await db.delete(rule)
            await db.commit()
            return redirect("/correspondence/rules", ok="Правило удалено.")
        # Выключенное правило остаётся в списке: удалять настроенное правило
        # ради временной паузы — верный способ потерять его насовсем.
        rule.enabled = not rule.enabled
        await db.commit()
        return redirect(
            "/correspondence/rules",
            ok="Правило включено." if rule.enabled else "Правило выключено.",
        )

    # Срок в часах — единственное обязательное поле: без него правило не может
    # назначить вообще ничего. Условия все необязательны и значат «не важно».
    hours_value = _int(hours, 0)
    if hours_value < 1:
        return redirect("/correspondence/rules", err="Укажите срок ответа в часах (от 1).")

    db.add(
        DeadlineRuleRow(
            hours=hours_value,
            priority=_int(priority, 100),
            message_type=message_type.strip() or None,
            recipient_domain=recipient_domain.strip().lstrip("@").lower() or None,
            subject_contains=subject_contains.strip() or None,
            comment=comment.strip()[:255],
            enabled=True,
        )
    )
    await db.commit()
    return redirect("/correspondence/rules", ok="Правило добавлено.")


def _int(raw: str, default: int) -> int:
    try:
        return int((raw or "").strip())
    except ValueError:
        return default


# --- Карточки контрагентов (ТЗ 2.2) ------------------------------------------
#
# Таблица ``cbmail_contact`` существовала с самого начала, но наполнять её было
# нечем: интеграции с учётной системой Заказчика пока нет (её ещё предстоит
# согласовать), а руками завести карточку было негде. Пока интеграции нет,
# справочник ведётся здесь — вручную или загрузкой списка.


@router.get("/contacts")
async def list_contacts(
    request: Request,
    user=Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    if not _enabled():
        return redirect("/campaigns/", err="Раздел «Корреспонденция» выключен.")

    page_no = parse_page(request.query_params.get("page"))
    total = (await db.execute(select(func.count()).select_from(ContactCard))).scalar() or 0
    rows = await db.execute(
        select(ContactCard)
        .order_by(ContactCard.title.asc(), ContactCard.id.asc())
        .offset(offset(page_no, _PER_PAGE))
        .limit(_PER_PAGE)
    )
    page = Page(items=list(rows.scalars()), page=page_no, per_page=_PER_PAGE, total=total)

    from cbmail.web.templating import render

    return render(request, "correspondence/contacts.html", {"page": page})


@router.post("/contacts", dependencies=[Depends(verify_csrf)])
async def save_contact(
    request: Request,
    user=Depends(require_user),
    db: AsyncSession = Depends(get_db),
    action: str = Form(""),
    contact_id: str = Form(""),
    card_id: str = Form(""),
    title: str = Form(""),
    email: str = Form(""),
    domain: str = Form(""),
    bulk: str = Form(""),
):
    if not _enabled():
        return redirect("/campaigns/", err="Раздел «Корреспонденция» выключен.")

    if action == "delete":
        card = (
            await db.execute(select(ContactCard).where(ContactCard.id == _int(contact_id, 0)))
        ).scalar_one_or_none()
        if card is None:
            return redirect("/correspondence/contacts", err="Карточка не найдена.")
        await db.delete(card)
        await db.commit()
        return redirect("/correspondence/contacts", ok="Карточка удалена.")

    if action == "import":
        added, skipped = _parse_contacts(bulk)
        for card in added:
            db.add(card)
        await db.commit()
        message = f"Загружено карточек: {len(added)}."
        if skipped:
            message += f" Пропущено строк: {skipped}."
        return redirect("/correspondence/contacts", ok=message)

    # Наименование обязательно: карточка без него в списке корреспонденции
    # покажется пустой строкой, и понять, чья она, будет нельзя.
    if not title.strip():
        return redirect("/correspondence/contacts", err="Укажите наименование контрагента.")
    if not email.strip() and not domain.strip():
        return redirect(
            "/correspondence/contacts",
            err="Укажите адрес или домен — иначе письмо не с чем будет связать.",
        )

    db.add(_make_contact(card_id, title, email, domain))
    await db.commit()
    return redirect("/correspondence/contacts", ok="Карточка добавлена.")


def _make_contact(card_id: str, title: str, email: str, domain: str) -> ContactCard:
    clean_email = normalize_email(email)
    # Домен не указан — берём из адреса: привязка «по домену» тогда работает
    # сразу, и новый сотрудник уже известной организации тоже найдётся.
    clean_domain = (domain.strip().lstrip("@").lower()) or email_domain(clean_email)
    return ContactCard(
        # Свой идентификатор карточки нужен для связки с учётной системой
        # Заказчика. Пока её нет — подставляем наименование, чтобы поле не
        # пустовало и по нему можно было искать.
        card_id=(card_id.strip() or title.strip())[:64],
        title=title.strip()[:255],
        email=clean_email or None,
        domain=clean_domain or None,
    )


def _parse_contacts(raw: str) -> tuple[list[ContactCard], int]:
    """Разобрать вставленный список карточек: ``наименование; адрес; домен``.

    Формат нарочно простой — строка на карточку, разделитель «;» или
    табуляция: именно так данные выгружаются из таблицы и вставляются из
    буфера. Строки без наименования пропускаются, их число возвращается:
    молча потерять половину списка хуже, чем сказать, сколько не взяли.
    """
    cards: list[ContactCard] = []
    skipped = 0
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in re.split(r"[;\t]", line)]
        title = parts[0] if parts else ""
        if not title:
            skipped += 1
            continue
        cards.append(
            _make_contact(
                card_id="",
                title=title,
                email=parts[1] if len(parts) > 1 else "",
                domain=parts[2] if len(parts) > 2 else "",
            )
        )
    return cards, skipped


@router.get("/{corr_id}")
async def correspondence_detail(
    corr_id: int,
    request: Request,
    user=Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    if not _enabled():
        return redirect("/campaigns/", err="Раздел «Корреспонденция» выключен.")

    record = (
        await db.execute(select(Correspondence).where(Correspondence.id == corr_id))
    ).scalar_one_or_none()
    if record is None:
        return redirect("/correspondence/", err="Письмо не найдено.")

    events = (
        await db.execute(
            select(CorrespondenceEvent)
            .where(CorrespondenceEvent.tracking_id == record.tracking_id)
            .order_by(CorrespondenceEvent.at.asc())
        )
    ).scalars().all()

    # Разворачиваем JSON payload для показа в журнале.
    rows = []
    for e in events:
        try:
            payload = json.loads(e.payload) if e.payload else {}
        except ValueError:
            payload = {}
        rows.append((e, payload))

    # Связанные письма (ТЗ 2.7, последний пункт: «перейти от входящего ответа к
    # исходному письму одним действием»). Для входящего — наше исходящее, для
    # исходящего — пришедшие на него ответы.
    original = None
    if record.in_reply_to_tracking_id:
        original = (
            await db.execute(
                select(Correspondence).where(
                    Correspondence.tracking_id == record.in_reply_to_tracking_id
                )
            )
        ).scalar_one_or_none()
    replies = list(
        (
            await db.execute(
                select(Correspondence)
                .where(Correspondence.in_reply_to_tracking_id == record.tracking_id)
                .order_by(Correspondence.created_at.asc())
            )
        ).scalars()
    )

    from cbmail.web.templating import render

    return render(
        request,
        "correspondence/detail.html",
        {"corr": record, "events": rows, "original": original, "replies": replies},
    )


def render_correspondence(request: Request, page: Page, counts: dict, status: str, query: str = ""):
    from cbmail.web.templating import render

    return render(
        request,
        "correspondence/list.html",
        {"page": page, "counts": counts, "active_status": status, "query": query},
    )
