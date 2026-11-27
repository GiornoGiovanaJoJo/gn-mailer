"""Кампании массовой рассылки: список, создание, редактирование, СТОП, удаление.

«Стоп» — это перевод в статус ``cancelled`` без удаления: воркер проверяет
статус перед каждым письмом и пачкой и прекращает отправку, а кампания
остаётся в списке с накопленной статистикой. Именно этого просил клиент —
остановить идущую рассылку, не теряя её.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cbmail.core.config import get_settings
from cbmail.db.models import (
    Campaign,
    CampaignFile,
    CampaignLog,
    CampaignSmtp,
    MailProject,
    MessageTemplate,
    Profile,
    SmtpProfile,
)
from cbmail.domain import composer, recipient_list
from cbmail.domain.campaign import (
    CampaignStatus,
    RepeatRule,
    clamp_batch_size,
    clamp_interval,
    parse_repeat_rule,
)
from cbmail.domain.emails import (
    is_valid_email,
    join_emails,
    normalize_email,
    parse_emails,
)
from cbmail.domain.recipients import RecipientFileError, extract_emails
from cbmail.web.deps import get_db, redirect, require_user, verify_csrf
from cbmail.web.pagination import Page, offset, parse_page
from cbmail.web.templating import render

router = APIRouter(prefix="/campaigns")

logger = logging.getLogger(__name__)

_MAX_ATTACHMENTS = 3
_PER_PAGE = 25
_STOPPABLE = {
    CampaignStatus.SENDING.value,
    CampaignStatus.SCHEDULED.value,
    CampaignStatus.QUEUED.value,
}


async def _user_profiles(db: AsyncSession, user: Profile) -> list[SmtpProfile]:
    rows = await db.execute(
        select(SmtpProfile).where(SmtpProfile.user_id == user.id).order_by(SmtpProfile.id)
    )
    return list(rows.scalars())


async def _user_projects(db: AsyncSession, user: Profile) -> list[MailProject]:
    rows = await db.execute(
        select(MailProject).where(MailProject.user_id == user.id).order_by(MailProject.name)
    )
    return list(rows.scalars())


async def _templates(db: AsyncSession) -> list[MessageTemplate]:
    rows = await db.execute(select(MessageTemplate).order_by(MessageTemplate.id.desc()))
    return list(rows.scalars())


async def _resolve_message(db: AsyncSession, message: str, template_id: str) -> str:
    """Собрать тело письма из выбранного шаблона и/или собственного текста.

    Поддерживаются все три сочетания, как просил пользователь:

    * только шаблон (поле письма пустое) — тело берётся из шаблона;
    * только текст (шаблон не выбран) — тело как есть;
    * и то и другое — текст пользователя сверху, оформление шаблона ниже.

    Раньше при выбранном шаблоне и пустом поле выдавалось «Письмо не может быть
    пустым», а при заполненном поле шаблон молча игнорировался. Объединение идёт
    на сервере и не зависит от JS.
    """
    tid = _int_or_none(template_id)
    if tid is None:
        return message
    template = (
        await db.execute(select(MessageTemplate).where(MessageTemplate.id == tid))
    ).scalar_one_or_none()
    if template is None:
        return message
    return composer.combine_body(template.mask, message)


async def _get_owned(db: AsyncSession, campaign_id: int, user: Profile) -> Campaign | None:
    row = await db.execute(
        select(Campaign).where(Campaign.id == campaign_id, Campaign.user_id == user.id)
    )
    return row.scalar_one_or_none()


def _parse_schedule(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    tz = ZoneInfo(get_settings().timezone)
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


async def _save_attachments(
    db: AsyncSession, campaign: Campaign, files: list[UploadFile], existing: int
) -> tuple[int, list[str]]:
    settings = get_settings()
    warnings: list[str] = []
    allowed = max(0, _MAX_ATTACHMENTS - existing)
    saved = 0
    incoming = [f for f in files if f and f.filename]
    if len(incoming) > allowed:
        warnings.append(f"Можно прикрепить не более {_MAX_ATTACHMENTS} файлов — лишние пропущены.")
    dest_dir = Path(settings.media_root) / "mass_mail" / str(campaign.id)
    for upload in incoming[:allowed]:
        content = await upload.read()
        if len(content) > settings.smtp_attachment_max_bytes:
            warnings.append(f"Файл «{upload.filename}» больше 10 МБ — пропущен.")
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(upload.filename).name
        (dest_dir / safe_name).write_bytes(content)
        db.add(
            CampaignFile(campaign_id=campaign.id, file=f"mass_mail/{campaign.id}/{safe_name}")
        )
        saved += 1
    return saved, warnings


async def _named_from_file(
    upload: UploadFile | None,
) -> tuple[list[tuple[str, str]], str | None, str | None]:
    """Получатели из загруженного файла: (пары адрес-имя, сообщение, ошибка).

    Списки приходят выгрузкой из 1С или CRM, а не текстом в поле. Разбор
    отделён от формы, чтобы ошибку файла можно было показать рядом с полем, а
    не терять рассылку целиком: адреса, вписанные руками, при этом сохраняются.
    Имя (для обращения {{name}}) берётся из колонки с подходящим заголовком,
    если она есть.
    """
    if upload is None or not upload.filename:
        return [], None, None
    data = await upload.read()
    try:
        result = extract_emails(upload.filename, data)
    except RecipientFileError as exc:
        return [], None, f"Файл «{upload.filename}»: {exc}"

    with_names = sum(1 for _, name in result.pairs if name)
    parts = [f"из файла добавлено адресов: {len(result.emails)}"]
    if with_names:
        parts.append(f"с именами: {with_names}")
    if result.skipped_duplicates:
        parts.append(f"повторов пропущено: {result.skipped_duplicates}")
    if result.skipped_invalid:
        parts.append(f"строк не принято: {result.skipped_invalid}")
    return result.pairs, "; ".join(parts), None


# --- Список ------------------------------------------------------------------


@router.get("/")
async def list_campaigns(
    request: Request, user: Profile = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    page_no = parse_page(request.query_params.get("page"))
    total = (
        await db.execute(
            select(func.count()).select_from(Campaign).where(Campaign.user_id == user.id)
        )
    ).scalar() or 0
    rows = await db.execute(
        select(Campaign)
        .where(Campaign.user_id == user.id)
        .order_by(Campaign.created_at.desc())
        .offset(offset(page_no, _PER_PAGE))
        .limit(_PER_PAGE)
    )
    page = Page(items=list(rows.scalars()), page=page_no, per_page=_PER_PAGE, total=total)
    return render(request, "campaigns/list.html", {"page": page})


# --- Создание ----------------------------------------------------------------


@router.get("/new")
async def new_campaign(
    request: Request, user: Profile = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    profiles = await _user_profiles(db, user)
    return render(
        request,
        "campaigns/form.html",
        {
            "campaign": None,
            "profiles": profiles,
            "selected_smtp_ids": [],
            "projects": await _user_projects(db, user),
            "templates": await _templates(db),
            "action": "/campaigns/",
        },
    )


def _wanted_mailboxes(raw: list[str], profiles: list[SmtpProfile]) -> list[int]:
    """Отмеченные ящики, оставляя только принадлежащие этому пользователю.

    Чужой идентификатор в форме иначе позволил бы отправлять с чужой почты:
    форму шлёт браузер, и значения в ней — то, что прислали, а не то, что
    показали.
    """
    own = {p.id for p in profiles}
    seen: set[int] = set()
    result: list[int] = []
    for value in raw:
        parsed = _int_or_none(value)
        if parsed is None or parsed not in own or parsed in seen:
            continue
        seen.add(parsed)
        result.append(parsed)
    return result


async def _set_mailboxes(db: AsyncSession, campaign: Campaign, ids: list[int]) -> None:
    """Перезаписать набор ящиков кампании.

    Именно перезаписать: набор пришёл из формы, где человек видел его целиком.
    Дописывать к сохранённому значило бы, что снять галочку невозможно.
    """
    await db.execute(delete(CampaignSmtp).where(CampaignSmtp.campaign_id == campaign.id))
    for smtp_id in ids:
        db.add(CampaignSmtp(campaign_id=campaign.id, smtp_id=smtp_id))


async def _selected_mailboxes(db: AsyncSession, campaign: Campaign | None) -> list[int]:
    """Какие ящики отмечены у кампании — для отрисовки формы."""
    if campaign is None or not getattr(campaign, "id", None):
        return []
    rows = await db.execute(
        select(CampaignSmtp.smtp_id).where(CampaignSmtp.campaign_id == campaign.id)
    )
    return list(rows.scalars())


@router.post("/", dependencies=[Depends(verify_csrf)])
async def create_campaign(
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    name: str = Form(""),
    subject: str = Form(""),
    message: str = Form(""),
    template_id: str = Form(""),
    recipient_emails: str = Form(""),
    stop_list: str = Form(""),
    use_smtp_settings_id: str = Form(""),
    # Несколько ящиков на одну рассылку: они шлют одновременно, каждый свою
    # долю списка. Пусто — прежнее поведение с одним ящиком.
    smtp_ids: list[str] = Form(default=[]),
    message_count: str = Form("50"),
    message_interval: str = Form("2"),
    from_email: str = Form(""),
    from_name: str = Form(""),
    scheduled_time: str = Form(""),
    repeat_rule: str = Form("none"),
    repeat_until: str = Form(""),
    intent: str = Form("draft"),
    attachments: list[UploadFile] = File(default=[]),
    recipients_file: UploadFile | None = File(default=None),
):
    message = await _resolve_message(db, message, template_id)
    typed, invalid = recipient_list.split_named(recipient_emails)
    from_file, file_notice, file_error = await _named_from_file(recipients_file)
    # Получатели из файла дописываются к вписанным руками: человек нередко
    # добавляет к выгрузке пару адресов «и ещё этим». Имя из ручного ввода
    # приоритетнее файла (merge_pairs: первый список главнее).
    recipients = recipient_list.merge_pairs(typed, from_file)
    valid = recipient_list.emails_only(recipients)
    error = file_error or _validate(name, subject, message, valid)
    scheduled = _parse_schedule(scheduled_time)
    # send_now не требует даты; schedule — требует
    if intent == "schedule" and scheduled is None:
        error = error or "Для планирования укажите корректные дату и время."

    repeat = parse_repeat_rule(repeat_rule)
    until = _parse_schedule(repeat_until)
    # Периодическая рассылка без даты первого запуска невозможна: от неё
    # отсчитываются все повторы.
    if repeat is not RepeatRule.NONE and scheduled is None:
        error = error or "Для периодической рассылки укажите дату и время первой отправки."
    if until is not None and scheduled is not None and until < scheduled:
        error = error or "Дата окончания повторов раньше первой отправки."

    if error:
        profiles = await _user_profiles(db, user)
        draft = _echo_form(
            name, subject, message, recipient_emails, stop_list,
            use_smtp_settings_id, message_count, message_interval,
            from_email, from_name, scheduled_time,
        )
        return render(
            request,
            "campaigns/form.html",
            {
                "campaign": draft,
                "profiles": profiles,
                "selected_smtp_ids": _wanted_mailboxes(smtp_ids, profiles),
                "templates": await _templates(db),
                "action": "/campaigns/",
                "error": error,
            },
            status_code=400,
        )

    status = CampaignStatus.SCHEDULED.value if intent == "schedule" else CampaignStatus.DRAFT.value
    campaign = Campaign(
        name=name.strip(),
        subject=subject.strip(),
        message=message,
        recipient_emails=recipient_list.format_lines(recipients),
        stop_list=join_emails(parse_emails(stop_list)),
        use_smtp_settings_id=_int_or_none(use_smtp_settings_id),
        message_count=clamp_batch_size(message_count),
        message_interval=clamp_interval(message_interval),
        from_email=from_email.strip() or None,
        from_name=from_name.strip() or None,
        scheduled_time=scheduled,
        repeat_rule=repeat.value,
        # Дата первого запуска. От неё берётся число месяца для ежемесячного
        # правила, поэтому её нельзя подменять сдвигающимся scheduled_time.
        repeat_start_at=scheduled if repeat is not RepeatRule.NONE else None,
        repeat_until=until,
        status=status,
        total_recipients=len(valid),
        user_id=user.id,
    )
    db.add(campaign)
    await db.commit()
    await db.refresh(campaign)

    await _set_mailboxes(db, campaign, _wanted_mailboxes(smtp_ids, await _user_profiles(db, user)))
    await db.commit()

    _, warnings = await _save_attachments(db, campaign, attachments, existing=0)
    await db.commit()

    note = "Кампания создана."
    if file_notice:
        warnings.append(file_notice.capitalize() + ".")
    if invalid:
        warnings.append(f"Не приняты как адреса: {len(invalid)} шт.")
    if warnings:
        note += " " + " ".join(warnings)

    if intent == "send_now":
        await _enqueue(db, campaign)
        note = "Кампания создана и поставлена в очередь — обновите страницу через минуту."
    return redirect(f"/campaigns/{campaign.id}", ok=note)


# --- Детали ------------------------------------------------------------------


@router.get("/{campaign_id}")
async def campaign_detail(
    campaign_id: int,
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")

    logs = await db.execute(
        select(CampaignLog)
        .where(CampaignLog.campaign_id == campaign_id)
        .order_by(CampaignLog.created_at.desc())
        .limit(200)
    )
    counts = await db.execute(
        select(CampaignLog.status, func.count())
        .where(CampaignLog.campaign_id == campaign_id)
        .group_by(CampaignLog.status)
    )
    all_recipients = parse_emails(campaign.recipient_emails)
    # Предпросмотр «как в письме»: то же тело, что уйдёт адресату (с автоподписью
    # отписки), с подстановкой примера адреса вместо плейсхолдеров.
    profile = campaign.smtp
    preview = composer.compose(
        subject=campaign.subject,
        body=campaign.message,
        header=profile.message_header if profile else None,
        footer=profile.message_footer if profile else None,
        # Ровно так же, как при отправке (см. campaign_sender._compose): в
        # закрытом контуре футера отписки нет, и предпросмотр не должен
        # показывать то, чего в письме не будет.
        add_unsubscribe=get_settings().tracking_allowed,
    ).personalize("example@mail.ru", "#", name="Иван")
    return render(
        request,
        "campaigns/detail.html",
        {
            "campaign": campaign,
            "logs": list(logs.scalars()),
            "log_counts": dict(counts.all()),
            "recipients_preview": all_recipients[:200],
            "recipients_total": len(all_recipients),
            "preview_html": preview.html_body,
            "preview_text": preview.text_body,
            "stoppable": campaign.status in _STOPPABLE,
        },
    )


# --- Редактирование ----------------------------------------------------------


@router.get("/{campaign_id}/edit")
async def edit_campaign(
    campaign_id: int,
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")
    if campaign.status == CampaignStatus.SENDING.value:
        return redirect(f"/campaigns/{campaign_id}", err="Нельзя редактировать идущую рассылку.")
    profiles = await _user_profiles(db, user)
    return render(
        request,
        "campaigns/form.html",
        {
            "campaign": campaign,
            "profiles": profiles,
            "selected_smtp_ids": await _selected_mailboxes(db, campaign),
            "projects": await _user_projects(db, user),
            "templates": await _templates(db),
            "action": f"/campaigns/{campaign_id}/edit",
        },
    )


@router.post("/{campaign_id}/edit", dependencies=[Depends(verify_csrf)])
async def update_campaign(
    campaign_id: int,
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    name: str = Form(""),
    subject: str = Form(""),
    message: str = Form(""),
    template_id: str = Form(""),
    recipient_emails: str = Form(""),
    stop_list: str = Form(""),
    use_smtp_settings_id: str = Form(""),
    # Несколько ящиков на одну рассылку: они шлют одновременно, каждый свою
    # долю списка. Пусто — прежнее поведение с одним ящиком.
    smtp_ids: list[str] = Form(default=[]),
    message_count: str = Form("50"),
    message_interval: str = Form("2"),
    from_email: str = Form(""),
    from_name: str = Form(""),
    scheduled_time: str = Form(""),
    repeat_rule: str = Form("none"),
    repeat_until: str = Form(""),
    intent: str = Form("draft"),
    attachments: list[UploadFile] = File(default=[]),
    recipients_file: UploadFile | None = File(default=None),
):
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")
    if campaign.status == CampaignStatus.SENDING.value:
        return redirect(f"/campaigns/{campaign_id}", err="Нельзя редактировать идущую рассылку.")

    message = await _resolve_message(db, message, template_id)
    typed, invalid = recipient_list.split_named(recipient_emails)
    from_file, file_notice, file_error = await _named_from_file(recipients_file)
    recipients = recipient_list.merge_pairs(typed, from_file)
    valid = recipient_list.emails_only(recipients)
    error = file_error or _validate(name, subject, message, valid)
    scheduled = _parse_schedule(scheduled_time)
    if intent == "schedule" and scheduled is None:
        error = error or "Для планирования укажите корректные дату и время."

    repeat = parse_repeat_rule(repeat_rule)
    until = _parse_schedule(repeat_until)
    if repeat is not RepeatRule.NONE and scheduled is None:
        error = error or "Для периодической рассылки укажите дату и время первой отправки."
    if until is not None and scheduled is not None and until < scheduled:
        error = error or "Дата окончания повторов раньше первой отправки."

    if error:
        profiles = await _user_profiles(db, user)
        return render(
            request,
            "campaigns/form.html",
            {
                "campaign": campaign,
                "profiles": profiles,
                "selected_smtp_ids": _wanted_mailboxes(smtp_ids, profiles),
                "templates": await _templates(db),
                "action": f"/campaigns/{campaign_id}/edit",
                "error": error,
            },
            status_code=400,
        )

    campaign.name = name.strip()
    campaign.subject = subject.strip()
    campaign.message = message
    campaign.recipient_emails = recipient_list.format_lines(recipients)
    campaign.stop_list = join_emails(parse_emails(stop_list))
    campaign.use_smtp_settings_id = _int_or_none(use_smtp_settings_id)
    await _set_mailboxes(db, campaign, _wanted_mailboxes(smtp_ids, await _user_profiles(db, user)))
    campaign.message_count = clamp_batch_size(message_count)
    campaign.message_interval = clamp_interval(message_interval)
    campaign.from_email = from_email.strip() or None
    campaign.from_name = from_name.strip() or None
    campaign.scheduled_time = scheduled
    campaign.repeat_rule = repeat.value
    campaign.repeat_until = until
    if repeat is RepeatRule.NONE:
        campaign.repeat_start_at = None
    elif campaign.repeat_start_at is None or campaign.repeat_cycle == 0:
        # Пока рассылка ни разу не ушла, правка времени меняет и точку отсчёта.
        # После первого прохода — нет: иначе число месяца у ежемесячной
        # рассылки съезжало бы при любом редактировании карточки.
        campaign.repeat_start_at = scheduled
    campaign.total_recipients = len(valid)
    if intent == "schedule":
        campaign.status = CampaignStatus.SCHEDULED.value
    elif campaign.status == CampaignStatus.SCHEDULED.value and scheduled is None:
        campaign.status = CampaignStatus.DRAFT.value

    existing = await db.execute(
        select(func.count()).select_from(CampaignFile).where(CampaignFile.campaign_id == campaign_id)
    )
    _, warnings = await _save_attachments(db, campaign, attachments, existing=existing.scalar() or 0)
    await db.commit()

    note = "Изменения сохранены."
    if file_notice:
        warnings.append(file_notice.capitalize() + ".")
    if invalid:
        warnings.append(f"Не приняты как адреса: {len(invalid)} шт.")
    if warnings:
        note += " " + " ".join(warnings)
    return redirect(f"/campaigns/{campaign_id}", ok=note)


# --- СТОП / удаление / отправка ----------------------------------------------


@router.post("/{campaign_id}/stop", dependencies=[Depends(verify_csrf)])
async def stop_campaign(
    campaign_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")
    if campaign.status not in _STOPPABLE:
        return redirect(f"/campaigns/{campaign_id}", err="Эту кампанию сейчас нельзя остановить.")
    campaign.status = CampaignStatus.CANCELLED.value
    db.add(
        CampaignLog(
            campaign_id=campaign_id,
            email="system",
            status="stopped",
            error_message="Остановлено пользователем",
        )
    )
    await db.commit()
    return redirect(f"/campaigns/{campaign_id}", ok="Рассылка остановлена. Кампания сохранена.")


@router.post("/{campaign_id}/test", dependencies=[Depends(verify_csrf)])
async def send_test(
    campaign_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    test_email: str = Form(""),
):
    """Отправить письмо кампании на один адрес — посмотреть глазами до рассылки.

    Вёрстку письма видно только в настоящем почтовом клиенте: предпросмотр в
    браузере не показывает, как Mail.ru обрежет стили, а Outlook — таблицы.
    Раньше проверяли рассылкой на «свой» адрес, заведя кампанию-двойник, и
    иногда отправляли этого двойника всем.
    """
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")

    address = normalize_email(test_email)
    if not is_valid_email(address):
        return redirect(f"/campaigns/{campaign_id}", err="Укажите корректный адрес для проверки.")

    # Импорт внутри обработчика: отправка тянет SMTP-слой и синхронную сессию,
    # и модулю маршрутов они нужны ровно здесь.
    from cbmail.db.session import sync_session_scope
    from cbmail.services.campaign_sender import CampaignNotSendable, send_test_email
    from cbmail.smtp.sender import SmtpError

    def _send() -> None:
        # Отдельная синхронная сессия: SMTP-отправка блокирующая, и держать на
        # ней асинхронное соединение запроса нельзя.
        with sync_session_scope() as session:
            target = session.get(Campaign, campaign_id)
            if target is None:
                raise CampaignNotSendable("Кампания не найдена")
            send_test_email(session, target, address)

    try:
        await run_in_threadpool(_send)
    except (SmtpError, CampaignNotSendable) as exc:
        return redirect(f"/campaigns/{campaign_id}", err=f"Проверочное письмо не ушло: {exc}")

    return redirect(
        f"/campaigns/{campaign_id}",
        ok=f"Проверочное письмо отправлено на {address}. В статистику кампании оно не попадёт.",
    )


@router.post("/{campaign_id}/delete", dependencies=[Depends(verify_csrf)])
async def delete_campaign(
    campaign_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")
    await db.execute(delete(Campaign).where(Campaign.id == campaign_id))
    await db.commit()
    return redirect("/campaigns/", ok="Кампания удалена.")


async def _enqueue(db: AsyncSession, campaign: Campaign) -> None:
    """Поставить кампанию в очередь на отправку.

    Статус меняем ЗДЕСЬ, не дожидаясь воркера. Одновременно работают не все
    кампании сразу: лишние ждут своей очереди, и ожидание это может длиться
    часами. Пока статус оставался «Черновик», человек видел рассылку, которая
    «не запустилась», перезапускал её и заводил вторую такую же — а она просто
    стояла в очереди.

    Статус именно «В очереди», а не «Запланирована». Разница не косметическая:
    «Запланирована» означает «ждёт назначенного времени», и человек, видя её у
    кампании, запущенной только что, считал сервис сломанным. Плюс по этому
    статусу тик расписания отличает уже поставленные кампании от ожидающих и
    не кладёт в очередь вторую копию каждую минуту.

    Время отправки ставим текущее: если задача до воркера не доедет (перезапуск,
    потерянное сообщение), кампанию вернёт в расписание сборщик зависших.
    Повторного запуска это не вызывает — захват кампании атомарный.
    """
    campaign.status = CampaignStatus.QUEUED.value
    campaign.scheduled_time = datetime.now(timezone.utc)
    await db.commit()

    from cbmail.workers.tasks import send_campaign_task

    try:
        # retry=False: одна попытка вместо повторов с паузами. Повторы здесь —
        # это минута ожидания в запросе человека ради того, что и так сделает
        # тик расписания; при недоступной очереди он всё равно не поможет.
        send_campaign_task.apply_async(
            args=(campaign.id,), kwargs={"force": True}, retry=False
        )
    except Exception:  # недоступен брокер очереди
        # Не ошибка для человека: кампания уже поставлена в очередь в базе, и
        # время отправки у неё наступило — её подберёт тик расписания, как
        # только очередь поднимется. Показывать отказ значило бы предложить
        # нажать ещё раз, хотя нажимать нечего.
        logger.warning(
            "Кампания %s поставлена в очередь, но задача не отправлена — ждём тика расписания",
            campaign.id,
            exc_info=True,
        )


@router.post("/{campaign_id}/send", dependencies=[Depends(verify_csrf)])
async def send_now(
    campaign_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    campaign = await _get_owned(db, campaign_id, user)
    if campaign is None:
        return redirect("/campaigns/", err="Кампания не найдена.")
    if campaign.status in (CampaignStatus.SENDING.value, CampaignStatus.SENT.value):
        return redirect(f"/campaigns/{campaign_id}", err="Кампания уже отправляется или отправлена.")
    if campaign.status == CampaignStatus.QUEUED.value:
        # Повторное нажатие ничего бы не сломало (захват атомарный), но молча
        # ничего не делать нельзя: именно так и появлялись кампании-двойники.
        return redirect(
            f"/campaigns/{campaign_id}",
            err="Кампания уже в очереди — она уйдёт, как только освободится место.",
        )

    await _enqueue(db, campaign)
    return redirect(
        f"/campaigns/{campaign_id}",
        ok="Рассылка поставлена в очередь — обновите страницу через минуту.",
    )


# --- Вспомогательное ---------------------------------------------------------


def _validate(name: str, subject: str, message: str, recipients: list[str]) -> str | None:
    if not name.strip():
        return "Укажите название кампании."
    if not subject.strip():
        return "Укажите тему письма."
    if not message.strip():
        return "Письмо не может быть пустым."
    if not recipients:
        return "Не указан ни один корректный адрес получателя."
    return None


def _int_or_none(value: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _echo_form(*args) -> dict:
    keys = [
        "name", "subject", "message", "recipient_emails", "stop_list",
        "use_smtp_settings_id", "message_count", "message_interval",
        "from_email", "from_name", "scheduled_time",
    ]
    data = dict(zip(keys, args, strict=False))
    data["id"] = None
    data["status"] = CampaignStatus.DRAFT.value
    return data
