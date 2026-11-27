"""Возврат исходных ширин разметке, испорченной «ослаблением ширин».

Перенос ``restore-widths.ts`` из gravity-rpa-crm. Там с 13 по 15 октября 2026
сохранение шаблона переписывало ``width="900"`` в
``style="max-width:900px;width:100%"`` и записывало это в базу. Здесь то же
преобразование жило в отправке (см. html_document — «вёрстку не трогаем») и в
базу не попадало, но шаблоны переносят между контурами, и испорченная в
gravity разметка может приехать и сюда. Модуль возвращает ширины обратно.

Обратное преобразование однозначно не всегда: подпись
``max-width:Npx;width:100%`` мог написать и человек. Поэтому трогаем только то,
что преобразование вообще могло создать, — ширины больше ширины письма.
"""

from __future__ import annotations

import re
from typing import Any

from cbmail.domain.html_document import EMAIL_WIDTH

#: След преобразования: потолок и растяжка, выставленные одной парой.
_RELAXED_RE = re.compile(r"(^|;)\s*max-width\s*:\s*(\d+)px\s*;\s*width\s*:\s*100%\s*(?=;|$)", re.IGNORECASE)

#: Теги, у которых ширину принято задавать атрибутом: на него опирается Outlook.
_ATTR_WIDTH_TAGS = re.compile(r"^<(table|td|th)\b", re.IGNORECASE)

_STYLE_ATTR_RE = re.compile(r"\sstyle\s*=\s*([\"'])([^\"']*)\1", re.IGNORECASE)
_WIDTH_ATTR_RE = re.compile(r"\swidth\s*=\s*[\"']?[\w%]+[\"']?", re.IGNORECASE)
_TAG_RE = re.compile(r"<[a-z][^>]*>", re.IGNORECASE)
_TAG_END_RE = re.compile(r"\s*(/?)>$")


def _tidy_css(css: str) -> str:
    """Убрать двойные и висящие точки с запятой после вырезания объявления."""
    css = re.sub(r";\s*;", ";", css)
    css = re.sub(r"^\s*;\s*", "", css)
    css = re.sub(r"\s*;\s*$", "", css)
    return css.strip()


def _restore_tag(tag: str, limit: int) -> str:
    """Вернуть одному тегу его исходную ширину.

    Таблицам и ячейкам — атрибутом, даже если изначально она стояла стилем:
    рисуются эти варианты одинаково, а Outlook понимает только атрибут.
    Прочим тегам — встроенным стилем, как было.
    """
    style = _STYLE_ATTR_RE.search(tag)
    if not style:
        return tag
    match = _RELAXED_RE.search(style.group(2))
    if not match:
        return tag
    width = int(match.group(2))
    if width <= limit:
        return tag

    as_attribute = bool(_ATTR_WIDTH_TAGS.match(tag)) and not _WIDTH_ATTR_RE.search(tag)
    replacement = match.group(1) if as_attribute else f"{match.group(1)}width:{width}px"
    css = _tidy_css(_RELAXED_RE.sub(lambda _m: replacement, style.group(2), count=1))

    quote = style.group(1)
    new_style = f" style={quote}{css}{quote}" if css else ""
    out = tag[: style.start()] + new_style + tag[style.end() :]
    if as_attribute:
        out = _TAG_END_RE.sub(lambda m: f' width="{width}"{m.group(1)}>', out, count=1)
    return out


def restore_fixed_widths(html: str | None, limit: int = EMAIL_WIDTH) -> str | None:
    """Вернуть исходные ширины во всей разметке."""
    if not html:
        return html
    return _TAG_RE.sub(lambda m: _restore_tag(m.group(0), limit), html)


def restore_document_widths(doc: Any, limit: int = EMAIL_WIDTH) -> Any:
    """То же для документа конструктора.

    Преобразование трогало только блоки с готовой разметкой (``Html``) —
    остальные конструктор рисует сам, фиксированных ширин в них нет.
    """
    if not isinstance(doc, dict):
        return doc
    out: dict[str, Any] = {}
    for block_id, block in doc.items():
        props = (block.get("data") or {}).get("props") if isinstance(block, dict) else None
        contents = props.get("contents") if isinstance(props, dict) and block.get("type") == "Html" else None
        if isinstance(contents, str):
            out[block_id] = {
                **block,
                "data": {**block["data"], "props": {**props, "contents": restore_fixed_widths(contents, limit)}},
            }
            continue
        out[block_id] = block
    return out


def has_relaxed_widths(html: str | None, limit: int = EMAIL_WIDTH) -> bool:
    """Есть ли в разметке след преобразования — для отбора кандидатов на ремонт."""
    if not html:
        return False
    return restore_fixed_widths(html, limit) != html
