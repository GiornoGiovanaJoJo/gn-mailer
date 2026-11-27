"""Шаблоны писем: список/создание/редактирование/копирование/удаление.

Редактирование — через визуальный конструктор (emailbuilder), встроенный
iframe'ом. Обмен с ним идёт через postMessage (см. шаблоны form.html): при
сохранении конструктор отдаёт HTML (`mask`) и JSON-документ (`mask_json`),
при открытии существующего — получает `mask_json` обратно и восстанавливает вид.

Шаблон бывает двух уровней (ТЗ 2.5): личный — виден только своему автору, и
общий — виден всей организации. Шаблоны, заведённые до появления уровней,
остались без владельца и считаются общими.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from cbmail.core.config import get_settings
from cbmail.db.models import MessageTemplate, Profile
from cbmail.domain.email_harden import parse_image_sizes, prepare_template_html
from cbmail.web.deps import get_db, redirect, require_user, verify_csrf
from cbmail.web.pagination import Page, offset, parse_page
from cbmail.web.templating import render

router = APIRouter(prefix="/templates")

_ALLOWED_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
_PER_PAGE = 25


def _with_warnings(message: str, warnings: list[str]) -> str:
    """Сообщение о сохранении вместе с тем, что может подвести у получателя.

    Предупреждения показываются сразу после сохранения: автор шаблона ещё
    помнит, что вставлял, и поправит за минуту, а после рассылки — поздно.
    """
    if not warnings:
        return message
    return message + " Обратите внимание: " + " ".join(warnings)


def _visible_to(user: Profile):
    """Условие видимости шаблона: общие плюс личные этого сотрудника (ТЗ 2.5).

    Общим считается и шаблон без владельца: такими были все шаблоны до
    появления уровней, и прятать их от людей при обновлении нельзя.
    """
    return or_(
        MessageTemplate.scope == MessageTemplate.SCOPE_ORGANIZATION,
        MessageTemplate.owner_id.is_(None),
        MessageTemplate.owner_id == user.id,
    )


async def _get(db: AsyncSession, template_id: int, user: Profile) -> MessageTemplate | None:
    """Шаблон, если он доступен этому сотруднику. Чужой личный — «не найден».

    Проверка видимости живёт здесь, а не в каждом обработчике: пропустить её в
    одном из шести маршрутов слишком легко, а цена — чужой личный шаблон,
    открытый по прямой ссылке.
    """
    return (
        await db.execute(
            select(MessageTemplate).where(
                MessageTemplate.id == template_id, _visible_to(user)
            )
        )
    ).scalar_one_or_none()


@router.get("/")
async def list_templates(
    request: Request, user: Profile = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    page_no = parse_page(request.query_params.get("page"))
    visible = _visible_to(user)
    total = (
        await db.execute(select(func.count()).select_from(MessageTemplate).where(visible))
    ).scalar() or 0
    rows = await db.execute(
        select(MessageTemplate)
        .where(visible)
        .order_by(MessageTemplate.id.desc())
        .offset(offset(page_no, _PER_PAGE))
        .limit(_PER_PAGE)
    )
    page = Page(items=list(rows.scalars()), page=page_no, per_page=_PER_PAGE, total=total)
    return render(request, "templates/list.html", {"page": page})


@router.get("/new")
async def new_template(request: Request, user: Profile = Depends(require_user)):
    return render(
        request,
        "templates/form.html",
        {"template": None, "action": "/templates/", "title": "Создание шаблона"},
    )


@router.post("/", dependencies=[Depends(verify_csrf)])
async def create_template(
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    name: str = Form(""),
    mask: str = Form(""),
    mask_json: str = Form(""),
    image_sizes: str = Form(""),
    scope: str = Form(MessageTemplate.SCOPE_ORGANIZATION),
):
    mask, warnings = prepare_template_html(mask, mask_json, parse_image_sizes(image_sizes))
    personal = scope == MessageTemplate.SCOPE_USER
    template = MessageTemplate(
        name=name.strip() or "Без названия",
        mask=mask,
        mask_json=mask_json,
        scope=MessageTemplate.SCOPE_USER if personal else MessageTemplate.SCOPE_ORGANIZATION,
        # Владелец проставляется и общему шаблону: по нему видно, кто его
        # завёл. Видимость определяет ``scope``, а не наличие владельца.
        owner_id=user.id,
    )
    db.add(template)
    await db.commit()
    return redirect("/templates/", ok=_with_warnings("Шаблон создан.", warnings))


@router.get("/{template_id}")
async def template_detail(
    template_id: int,
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    template = await _get(db, template_id, user)
    if template is None:
        return redirect("/templates/", err="Шаблон не найден.")
    return render(request, "templates/detail.html", {"template": template})


@router.get("/{template_id}/content")
async def template_content(
    template_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """HTML и JSON шаблона — для подстановки в кампанию и загрузки в редактор."""
    template = await _get(db, template_id, user)
    if template is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(
        {"html": template.mask or "", "mask_json": template.mask_json or "", "name": template.name or ""}
    )


@router.get("/{template_id}/edit")
async def edit_template(
    template_id: int,
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    template = await _get(db, template_id, user)
    if template is None:
        return redirect("/templates/", err="Шаблон не найден.")
    return render(
        request,
        "templates/form.html",
        {"template": template, "action": f"/templates/{template_id}/edit", "title": "Редактирование шаблона"},
    )


@router.post("/{template_id}/edit", dependencies=[Depends(verify_csrf)])
async def update_template(
    template_id: int,
    request: Request,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    name: str = Form(""),
    mask: str = Form(""),
    mask_json: str = Form(""),
    image_sizes: str = Form(""),
    scope: str = Form(MessageTemplate.SCOPE_ORGANIZATION),
):
    template = await _get(db, template_id, user)
    if template is None:
        return redirect("/templates/", err="Шаблон не найден.")
    mask, warnings = prepare_template_html(mask, mask_json, parse_image_sizes(image_sizes))
    template.name = name.strip() or "Без названия"
    template.mask = mask
    template.mask_json = mask_json
    template.scope = (
        MessageTemplate.SCOPE_USER
        if scope == MessageTemplate.SCOPE_USER
        else MessageTemplate.SCOPE_ORGANIZATION
    )
    if template.owner_id is None:
        # Старый шаблон без владельца: делая его личным, нужно указать чьим,
        # иначе он остался бы виден всем вопреки выбранному уровню.
        template.owner_id = user.id
    await db.commit()
    return redirect("/templates/", ok=_with_warnings("Шаблон обновлён.", warnings))


@router.post("/{template_id}/copy", dependencies=[Depends(verify_csrf)])
async def copy_template(
    template_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    template = await _get(db, template_id, user)
    if template is None:
        return redirect("/templates/", err="Шаблон не найден.")
    copy = MessageTemplate(
        name=f"{template.name or 'Без названия'} (копия)",
        mask=template.mask,
        mask_json=template.mask_json,
        # Копия достаётся тому, кто её сделал, и начинает жизнь личной: копируют
        # обычно чтобы переделать под себя, а не чтобы завести второй общий.
        scope=MessageTemplate.SCOPE_USER,
        owner_id=user.id,
    )
    db.add(copy)
    await db.commit()
    return redirect("/templates/", ok="Шаблон скопирован.")


@router.post("/{template_id}/delete", dependencies=[Depends(verify_csrf)])
async def delete_template(
    template_id: int,
    user: Profile = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    # Отбор по видимости обязателен: без него прямой POST удалял бы чужой
    # личный шаблон, который человеку даже не показывали.
    await db.execute(
        delete(MessageTemplate).where(MessageTemplate.id == template_id, _visible_to(user))
    )
    await db.commit()
    return redirect("/templates/", ok="Шаблон удалён.")


# --- Загрузка картинок для конструктора --------------------------------------
# Конструктор (emailbuilder) шлёт multipart с полем `image` на этот адрес и ждёт
# ответ {success: true, url: "..."}. Путь ЖЁСТКО задан в собранном JS редактора
# (`/mail/api/upload-image/`), поэтому эндпоинт висит именно на нём. CSRF здесь
# не проверяем: запрос идёт из iframe того же origin под сессионной cookie, а
# токен редактор передаёт своим заголовком не всегда.

image_router = APIRouter()


@image_router.post("/mail/api/upload-image/")
async def upload_image(
    user: Profile = Depends(require_user),
    image: UploadFile = File(...),
):
    ext = Path(image.filename or "").suffix.lower()
    if ext not in _ALLOWED_IMAGE_EXT:
        return JSONResponse({"success": False, "error": "Недопустимый тип файла"}, status_code=400)
    settings = get_settings()
    content = await image.read()
    if len(content) > settings.smtp_attachment_max_bytes:
        return JSONResponse({"success": False, "error": "Файл слишком большой"}, status_code=400)
    dest_dir = Path(settings.media_root) / "email_images"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    (dest_dir / name).write_bytes(content)
    return JSONResponse({"success": True, "url": f"/media/email_images/{name}"})
