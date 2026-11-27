"""Строгая вёрстка письма, собранного в конструкторе.

Перенос ``email-harden.ts`` из gravity-rpa-crm: конструктор у нас тот же
(EmailBuilder.js), значит, и беды у получателя те же.

Конструктор рисует письмо так, как его видит браузер: блоки на ``<div>`` с
отступами, корневая таблица с ``width="100%"`` и потолком ``max-width:600px``,
картинки без размеров. В браузере и в веб-Gmail это выглядит как задумано. У
получателя — нет:

* Outlook для Windows и корпоративный OWA рисуют письмо движком Word. Он не
  знает ``max-width`` (письмо растягивается на всё окно), не видит ``padding``
  у ``<div>`` (поля между блоками пропадают), показывает картинку без атрибута
  ``width`` в исходном размере и не наследует шрифт из ``<div>`` в таблицу —
  текст уходит в Times New Roman.
* Почта на телефоне без ``viewport`` рисует страницу шириной 980 px и ужимает
  её целиком: письмо на 600 px выглядит мелким, а Gmail-приложение тот же
  документ рисует по ширине экрана — «на телефоне не так, как на компьютере».
* Картинка с заданными шириной и высотой на узком экране сжимается по ширине,
  а высота остаётся — фотография сплющивается.
* HTML-блок вставляется как есть, и таблица на 900 px распирает колонку в 600.

Поэтому письмо из конструктора при сохранении приводится к строгому виду:
холст ровно 600 px (Outlook получает их атрибутом, остальные — потолком),
отступы переезжают в ячейки таблиц, картинки получают размеры, шрифт для
Outlook закрепляется явно, тёмная тема не перекрашивает письмо.

Шаблоны, свёрстанные руками и перенесённые из прежней системы, сюда не
попадают: их вёрстку мы не трогаем (см. html_document) — она уже ломалась от
попыток «улучшить» её на лету. Здесь разметку порождает наш же конструктор, и
её устройство известно заранее.

В gravity разбор идёт через jsdom. Тащить браузерный DOM в Python ради одного
конструктора незачем: его вывод (``renderToStaticMarkup``) — правильно
закрытая разметка, и для неё хватает дерева на ``html.parser`` ниже. Отличия
от jsdom, которые здесь сознательно не воспроизводятся:

* jsdom по правилам HTML5 сам дописывает ``<tbody>`` и чинит криво вложенные
  теги; наше дерево берёт разметку как есть (строки таблицы ищутся и без
  ``<tbody>``, лишний закрывающий тег пропускается);
* сериализация не байт-в-байт: кавычки атрибутов всегда двойные, ``&`` в
  атрибутах пишется как ``&amp;``. Для почтовых клиентов это то же самое.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from html import escape
from html.parser import HTMLParser

#: Ширина холста письма — столько показывают все клиенты без прокрутки.
EMAIL_CANVAS = 600

#: Метка обработанного письма: по ней повторный вызов ничего не делает, а
#: сборка письма не ставит вторую рамку для Outlook.
HARDENED_MARK = "gravity-email-layout"

#: Gmail обрезает письмо тяжелее этого и прячет хвост за ссылкой «Показать
#: полностью» — вместе с отпиской.
GMAIL_CLIP_BYTES = 102 * 1024

#: Размеры картинок, измеренные в браузере автора: адрес → (ширина, высота).
ImageSizes = dict[str, tuple[int, int]]


def is_hardened(html: str | None) -> bool:
    return bool(html) and HARDENED_MARK in html


def is_builder_document(doc: object) -> bool:
    """Документ ли это нашего конструктора, а не перенесённая откуда-то разметка.

    Принимает и разобранный JSON, и строку ``mask_json`` как она лежит в базе.
    """
    if isinstance(doc, str):
        try:
            doc = json.loads(doc) if doc.strip() else None
        except ValueError:
            return False
    root = doc.get("root") if isinstance(doc, dict) else None
    return isinstance(root, dict) and root.get("type") == "EmailLayout"


def parse_image_sizes(raw: str | None) -> ImageSizes:
    """Размеры картинок из формы редактора.

    Значения проверяются так же, как zod-схемой в gravity: размер приходит из
    браузера и мог быть подделан, а на нём строится вёрстка письма.
    """
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    out: ImageSizes = {}
    if not isinstance(data, dict):
        return out
    for url, size in data.items():
        if not isinstance(url, str) or len(url) > 2048 or not isinstance(size, dict):
            continue
        w, h = size.get("width"), size.get("height")
        if isinstance(w, int) and isinstance(h, int) and 1 <= w <= 10000 and 1 <= h <= 20000:
            out[url] = (w, h)
    return out


# --- Дерево разметки -----------------------------------------------------------

_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
_RAW_TEXT = frozenset({"style", "script"})


@dataclass(eq=False)
class _Node:
    """Узел дерева. ``tag`` пуст у текста, ``"!--"`` у комментария, ``"!"`` у объявления."""

    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list[_Node] = field(default_factory=list)
    parent: _Node | None = None
    text: str = ""

    @property
    def is_element(self) -> bool:
        return bool(self.tag) and not self.tag.startswith("!")

    def get(self, name: str) -> str | None:
        return self.attrs.get(name)

    def set(self, name: str, value: str) -> None:
        self.attrs[name] = value

    def remove_attr(self, name: str) -> None:
        self.attrs.pop(name, None)

    def elements(self) -> list[_Node]:
        return [c for c in self.children if c.is_element]

    def iter(self) -> Iterator[_Node]:
        """Все элементы-потомки в порядке документа (как querySelectorAll)."""
        for child in self.children:
            if child.is_element:
                yield child
                yield from child.iter()

    def closest(self, tag: str) -> _Node | None:
        node: _Node | None = self
        while node is not None:
            if node.tag == tag:
                return node
            node = node.parent
        return None

    def append(self, child: _Node) -> None:
        if child.parent is not None:
            child.parent.children.remove(child)
        child.parent = self
        self.children.append(child)

    def insert(self, index: int, child: _Node) -> None:
        if child.parent is not None:
            child.parent.children.remove(child)
        child.parent = self
        self.children.insert(index, child)

    def replace_with(self, other: _Node) -> None:
        parent = self.parent
        assert parent is not None
        index = parent.children.index(self)
        parent.insert(index, other)
        parent.children.remove(self)
        self.parent = None

    def insert_before_self(self, other: _Node) -> None:
        parent = self.parent
        assert parent is not None
        parent.insert(parent.children.index(self), other)

    def text_content(self) -> str:
        if not self.tag:
            return self.text
        if self.tag.startswith("!"):
            return ""
        return "".join(c.text_content() for c in self.children)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(tag="#document")
        self._stack: list[_Node] = [self.root]

    @property
    def _top(self) -> _Node:
        return self._stack[-1]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag=tag, attrs=dict(attrs))
        self._top.append(node)
        if tag not in _VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # «<td/>» в HTML не закрывает элемент, но конструктор так пишет только
        # одиночные теги — и для них разницы нет.
        self._top.append(_Node(tag=tag, attrs=dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        # Лишний или перепутанный закрывающий тег не должен закрыть полдокумента:
        # закрываем до ближайшего открытого с тем же именем, иначе пропускаем.
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data: str) -> None:
        self._top.append(_Node(tag="", text=data))

    def handle_comment(self, data: str) -> None:
        self._top.append(_Node(tag="!--", text=data))

    def handle_decl(self, decl: str) -> None:
        self._top.append(_Node(tag="!", text=decl))

    def unknown_decl(self, data: str) -> None:
        self._top.append(_Node(tag="!", text=data))


def _parse(html: str) -> _Node:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def _parse_fragment(html: str) -> list[_Node]:
    root = _parse(html)
    nodes = list(root.children)
    for node in nodes:
        node.parent = None
    root.children.clear()
    return nodes


def _serialize(node: _Node, out: list[str], raw: bool = False) -> None:
    if not node.tag:
        out.append(node.text if raw else escape(node.text, quote=False))
        return
    if node.tag == "!--":
        out.append(f"<!--{node.text}-->")
        return
    if node.tag == "!":
        out.append(f"<!{node.text}>")
        return
    if node.tag != "#document":
        attrs = "".join(
            f" {name}" if value is None else f' {name}="{escape(value, quote=True)}"'
            for name, value in node.attrs.items()
        )
        out.append(f"<{node.tag}{attrs}>")
        if node.tag in _VOID:
            return
    for child in node.children:
        _serialize(child, out, raw=node.tag in _RAW_TEXT)
    if node.tag != "#document":
        out.append(f"</{node.tag}>")


def _to_html(root: _Node) -> str:
    out: list[str] = []
    _serialize(root, out)
    return "".join(out)


def _find(root: _Node, tag: str) -> _Node | None:
    return next((n for n in root.iter() if n.tag == tag), None)


def _ensure_document(root: _Node) -> tuple[_Node, _Node, _Node]:
    """``<html>``, ``<head>`` и ``<body>`` — дописывает недостающие, как jsdom."""
    html = _find(root, "html")
    if html is None:
        html = _Node(tag="html")
        for child in [c for c in root.children if c.tag not in ("!",)]:
            html.append(child)
        root.append(html)
    head = _find(html, "head")
    body = _find(html, "body")
    if body is None:
        body = _Node(tag="body")
        for child in [c for c in html.children if c is not head]:
            body.append(child)
        html.append(body)
    if head is None:
        head = _Node(tag="head")
        html.insert(0, head)
    return html, head, body


# --- Стили строкой -------------------------------------------------------------
#
# Стили читаем и пишем строкой, а не разбором CSS: значения должны остаться
# ровно такими, как их написал конструктор, вместе со свойствами mso-* и
# -ms-interpolation-mode — ровно теми, что нужны Outlook.

Style = dict[str, str]


def _read_style(el: _Node) -> Style:
    out: Style = {}
    raw = el.get("style") or ""
    depth = 0
    quote = ""
    chunk: list[str] = []

    def flush() -> None:
        text = "".join(chunk)
        i = text.find(":")
        if i > 0:
            prop = text[:i].strip().lower()
            value = text[i + 1 :].strip()
            if prop and value:
                out[prop] = value
        chunk.clear()

    for ch in raw:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            flush()
            continue
        chunk.append(ch)
    flush()
    return out


def _write_style(el: _Node, style: Style) -> None:
    if not style:
        el.remove_attr("style")
        return
    el.set("style", ";".join(f"{k}:{v}" for k, v in style.items()))


def _update_style(el: _Node, patch: dict[str, str | None]) -> None:
    style = _read_style(el)
    for key, value in patch.items():
        if value is None:
            style.pop(key, None)
        else:
            style[key] = value
    _write_style(el, style)


_PX_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(px)?\s*$", re.IGNORECASE)


def _px(value: str | None) -> float:
    if not value:
        return 0
    m = _PX_RE.match(value)
    return float(m.group(1)) if m else 0


def _num(value: float) -> str:
    """Число как его пишет JavaScript: 16, а не 16.0."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _js_round(value: float) -> int:
    # Math.round округляет половину вверх, round() в Python — к чётному.
    return math.floor(value + 0.5)


def _attr_px(el: _Node, name: str) -> float:
    """Числовой атрибут ширины; проценты не считаются."""
    raw = el.get(name)
    if not raw or "%" in raw:
        return 0
    return _px(raw)


_SIDES = ("top", "right", "bottom", "left")


def _padding_of(style: Style) -> list[float]:
    """Отступы [верх, право, низ, лево] с учётом и сокращённой записи, и отдельных свойств."""
    out = [0.0, 0.0, 0.0, 0.0]
    short = style.get("padding")
    if short:
        v = [_px(part) for part in short.split()]
        t = v[0]
        r = v[1] if len(v) > 1 else t
        b = v[2] if len(v) > 2 else t
        left = v[3] if len(v) > 3 else r
        out = [t, r, b, left]
    for i, side in enumerate(_SIDES):
        value = style.get(f"padding-{side}")
        if value is not None:
            out[i] = _px(value)
    return out


def _horizontal_padding(el: _Node) -> float:
    _, r, _, left = _padding_of(_read_style(el))
    return r + left


def _style_width(el: _Node, prop: str = "width") -> float:
    return _px(_read_style(el).get(prop))


_SERIF_END_RE = re.compile(r"(^|,)\s*serif\s*$")


def _outlook_font(stack: str) -> str:
    """Шрифт, который Outlook гарантированно найдёт.

    Стек конструктора начинается с «Helvetica Neue» и прочих шрифтов, которых
    нет в Windows. Word не всегда идёт дальше по списку и падает в Times New
    Roman — письмо в Outlook набрано совсем другим шрифтом.
    """
    s = stack.lower()
    if "monospace" in s:
        return '"Courier New", Courier, monospace'
    if _SERIF_END_RE.search(s) or ("serif" in s and "sans" not in s):
        return 'Georgia, "Times New Roman", serif'
    return "Arial, Helvetica, sans-serif"


def _presentation_table() -> tuple[_Node, _Node]:
    table = _Node(
        tag="table",
        attrs={
            "role": "presentation",
            "width": "100%",
            "cellpadding": "0",
            "cellspacing": "0",
            "border": "0",
            "style": "border-collapse:collapse",
        },
    )
    tbody, tr, td = _Node(tag="tbody"), _Node(tag="tr"), _Node(tag="td")
    tr.append(td)
    tbody.append(tr)
    table.append(tbody)
    return table, td


_HEX_RE = re.compile(r"^#[0-9a-f]{3,8}$", re.IGNORECASE)
_RGB_RE = re.compile(r"^rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)$", re.IGNORECASE)


def _to_hex(color: str) -> str | None:
    """``bgcolor`` понимает только hex; rgb() переводим."""
    if _HEX_RE.match(color):
        return color
    m = _RGB_RE.match(color)
    if not m:
        return None
    if m.group(4) is not None and float(m.group(4)) == 0:
        return None
    return "#" + "".join(f"{int(n):02x}" for n in m.group(1, 2, 3))


def _move_spacing_to_cells(root: _Node) -> None:
    """Перенести отступы и фон блока в ячейку таблицы.

    Единственное место, где Outlook честно соблюдает ``padding``, — ``<td>``.
    Блок из ``<div>`` с отступом превращается в таблицу из одной ячейки;
    заголовок остаётся заголовком, но отступ отдаёт обёртке.
    """
    blocks = [n for n in root.iter() if n.tag in ("div", "h1", "h2", "h3", "h4", "p")]
    for el in blocks:
        if el.parent is None or el.closest("a"):
            continue
        style = _read_style(el)
        padding = _padding_of(style)
        bg = style.get("background-color", "")
        if not any(v > 0 for v in padding) and not bg:
            continue

        table, td = _presentation_table()
        align = style.get("text-align", "")
        if align:
            td.set("align", align)
        hex_color = _to_hex(bg) if bg else None
        if hex_color:
            td.set("bgcolor", hex_color)

        spacing = " ".join(f"{_num(v)}px" for v in padding)
        if el.tag == "div":
            # Ячейка забирает всё оформление блока, сам <div> больше не нужен.
            cell = dict(style)
            cell.pop("min-height", None)
            for side in _SIDES:
                cell.pop(f"padding-{side}", None)
            cell["padding"] = spacing
            _write_style(td, cell)
            for child in list(el.children):
                td.append(child)
            el.replace_with(table)
            continue
        cell = {"padding": spacing}
        if bg:
            cell["background-color"] = bg
        if align:
            cell["text-align"] = align
        _write_style(td, cell)
        style.pop("padding", None)
        for side in _SIDES:
            style.pop(f"padding-{side}", None)
        style.pop("background-color", None)
        style.setdefault("margin", "0")
        _write_style(el, style)
        el.insert_before_self(table)
        td.append(el)


@dataclass
class _WidthContext:
    image_sizes: ImageSizes
    clamped: int = 0
    unsized: int = 0


def _declared_width(el: _Node) -> float:
    """Ширина таблицы, объявленная автором (атрибутом или стилем), либо 0."""
    return _style_width(el) or _attr_px(el, "width")


def _clamp_width(el: _Node, avail: float, ctx: _WidthContext) -> None:
    """Не дать элементу быть шире места, которое для него есть."""
    w = str(math.floor(avail))
    changed = False
    if _attr_px(el, "width") > avail:
        el.set("width", w)
        changed = True
    if _style_width(el) > avail:
        _update_style(el, {"width": f"{w}px"})
        changed = True
    if _style_width(el, "min-width") > avail:
        _update_style(el, {"min-width": f"{w}px"})
        changed = True
    if changed:
        ctx.clamped += 1


def _row_cells(row: _Node) -> list[_Node]:
    return [c for c in row.elements() if c.tag in ("td", "th")]


def _table_rows(table: _Node) -> list[_Node]:
    """Только свои строки таблицы, без строк вложенных таблиц."""
    rows: list[_Node] = []
    for child in table.elements():
        if child.tag == "tr":
            rows.append(child)
        elif child.tag in ("thead", "tbody", "tfoot"):
            rows.extend(c for c in child.elements() if c.tag == "tr")
    return rows


#: Свойства текста, которые Outlook не передаёт из обёртки во вложенную таблицу.
_INHERITED = ("color", "font-size", "line-height", "letter-spacing", "font-weight")


def _inherit(el: _Node, base: dict[str, str]) -> dict[str, str]:
    own = _read_style(el)
    nxt = dict(base)
    for prop in _INHERITED:
        if own.get(prop):
            nxt[prop] = own[prop]
    return nxt


def _pin_inherited(cell: _Node, base: dict[str, str]) -> None:
    """Прописать ячейке унаследованное явно.

    В браузере цвет и размер текста доходят из обёртки до любой глубины, а Word
    обрывает наследование на каждой таблице — и текст в Outlook выходит чёрным
    и другого кегля.
    """
    own = _read_style(cell)
    changed = False
    for prop in _INHERITED:
        value = base.get(prop)
        if value and prop not in own:
            own[prop] = value
            changed = True
    if changed:
        _write_style(cell, own)


def _walk(node: _Node, avail: float, ctx: _WidthContext, base: dict[str, str]) -> None:
    """Пройти письмо сверху вниз, зная, сколько места у каждого элемента.

    Нужно ради двух вещей: картинке проставить ширину, которая в эту колонку
    помещается (Outlook иначе покажет её в исходном размере), и не дать
    вставленной таблице быть шире письма. Заодно протягивает оформление текста
    в ячейки — см. _pin_inherited.
    """
    if node.tag == "img":
        _size_image(node, avail, ctx)
        return
    text = _inherit(node, base)
    if node.tag == "table":
        _clamp_width(node, avail, ctx)
        width = _declared_width(node) or avail
        for row in _table_rows(node):
            cells = _row_cells(row)
            fixed = [_style_width(c) or _attr_px(c, "width") for c in cells]
            paddings = [_horizontal_padding(c) for c in cells]
            auto_count = sum(1 for w in fixed if not w)
            taken = sum(fixed) + sum(paddings)
            share = max(0, (width - taken) / auto_count) if auto_count else 0
            for i, cell in enumerate(cells):
                if fixed[i] > width:
                    _clamp_width(cell, width, ctx)
                _pin_inherited(cell, text)
                content = min(fixed[i], width) if fixed[i] else share
                cell_text = _inherit(cell, text)
                for child in cell.elements():
                    _walk(child, max(0, content), ctx, cell_text)
        return
    # Блочный элемент шире письма — та же беда, что и таблица.
    if node.tag == "div":
        _clamp_width(node, avail, ctx)
    inner = avail - _horizontal_padding(node)
    for child in node.elements():
        _walk(child, inner, ctx, text)


def _size_image(img: _Node, avail: float, ctx: _WidthContext) -> None:
    """Размеры картинки, при которых она одинакова везде.

    Атрибут ``width`` — для Outlook, ``width:100%;max-width`` — для остальных: на
    компьютере картинка своего размера, на телефоне сжимается вместе с письмом.
    Высота становится ``auto``: иначе при сжатии по ширине фотография
    сплющивается.
    """
    natural = ctx.image_sizes.get(img.get("src") or "")
    nat_w, nat_h = natural if natural else (0, 0)
    attr_w = _attr_px(img, "width")
    attr_h = _attr_px(img, "height")
    style = _read_style(img)
    own = attr_w or _px(style.get("width"))
    own_h = attr_h or _px(style.get("height"))
    # Задана только высота (так конструктор ставит логотип) — ширина следует из
    # пропорций картинки.
    from_height = (nat_w * own_h) / nat_h if not own and own_h and nat_w and nat_h else 0
    base = own or from_height or (0 if own_h else nat_w)

    style["border"] = "0"
    style["-ms-interpolation-mode"] = "bicubic"

    # Аватар — круглая картинка фиксированного размера; её не растягиваем.
    if "border-radius" in style:
        if base and not attr_w:
            img.set("width", str(_js_round(base)))
        _write_style(img, style)
        return
    if not base:
        # Размер неизвестен: в браузерах удержит потолок, в Outlook — увы.
        # Заданную высоту не трогаем: без неё логотип вырос бы до исходной величины.
        ctx.unsized += 1
        style["max-width"] = "100%"
        if not own_h:
            style["height"] = "auto"
        _write_style(img, style)
        return

    width = max(1, math.floor(min(base, avail)))
    height = 0
    if own_h and own:
        height = _js_round(own_h * width / own)
    elif own_h and from_height:
        height = _js_round(own_h * width / from_height)
    elif nat_w and nat_h:
        height = _js_round(nat_h * width / nat_w)

    img.set("width", str(width))
    if height:
        img.set("height", str(height))
    else:
        img.remove_attr("height")
    style["width"] = "100%"
    style["max-width"] = f"{width}px"
    style["height"] = "auto"
    _write_style(img, style)


_HEAD_STYLE = (
    ":root{color-scheme:light only;supported-color-schemes:light only}"
    "body{margin:0!important;padding:0!important;width:100%!important;"
    "-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%}"
    "table,td{mso-table-lspace:0pt;mso-table-rspace:0pt}"
    "img{border:0;outline:none;text-decoration:none;-ms-interpolation-mode:bicubic}"
    # iOS превращает даты, адреса и телефоны в синие ссылки поверх оформления.
    "a[x-apple-data-detectors]{color:inherit!important;text-decoration:none!important;"
    "font-size:inherit!important;font-family:inherit!important;font-weight:inherit!important;"
    "line-height:inherit!important}"
)


def _mso_head(font: str) -> str:
    # PixelsPerInch=96: без этого Outlook на экране с масштабом 125–150 %
    # пересчитывает пиксели в точки и раздувает письмо.
    return (
        "<!--[if mso]><noscript><xml><o:OfficeDocumentSettings><o:AllowPNG/>"
        "<o:PixelsPerInch>96</o:PixelsPerInch></o:OfficeDocumentSettings></xml></noscript>"
        f"<style>body,table,td,th,div,p,a,span,h1,h2,h3,h4{{font-family:{font}!important}}</style><![endif]-->"
    )


def _build_head(head: _Node, font: str) -> None:
    for node in list(head.iter()):
        drop = (node.tag == "link" and node.get("rel") == "preload") or (
            node.tag == "meta" and ("charset" in node.attrs or node.get("name") == "viewport")
        )
        if drop and node.parent is not None:
            node.parent.children.remove(node)
            node.parent = None
    parts = (
        '<meta charset="utf-8">'
        # Холст резиновый до 600 px, колонки не перестраиваются — поэтому
        # viewport здесь безопасен и нужен: без него телефон рисует письмо в 980 px.
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="X-UA-Compatible" content="IE=edge">'
        '<meta name="x-apple-disable-message-reformatting">'
        '<meta name="format-detection" content="telephone=no,date=no,address=no,email=no,url=no">'
        '<meta name="color-scheme" content="light only">'
        '<meta name="supported-color-schemes" content="light only">'
        f'<meta name="generator" content="{HARDENED_MARK}">'
        f"<style>{_HEAD_STYLE}</style>" + _mso_head(font)
    )
    for i, node in enumerate(_parse_fragment(parts)):
        head.insert(i, node)


_CANVAS_RE = re.compile(r"max-width\s*:\s*600px", re.IGNORECASE)


@dataclass(frozen=True)
class HardenResult:
    html: str
    #: Сколько элементов пришлось сузить до ширины письма.
    clamped: int = 0
    #: Картинок без известного размера — в Outlook они могут выйти в исходную величину.
    unsized: int = 0


def harden_builder_html(html: str, image_sizes: ImageSizes | None = None) -> HardenResult:
    """Привести HTML из конструктора к строгому виду.

    Чужую разметку (без корневой таблицы конструктора) возвращает как есть,
    повторный вызов ничего не меняет.
    """
    untouched = HardenResult(html=html)
    if not html or is_hardened(html):
        return untouched

    try:
        root = _parse(html)
    except Exception:
        # Письмо уйдёт и без строгой вёрстки; не сохранить шаблон из-за
        # неожиданной разметки было бы хуже.
        return untouched
    canvas = next(
        (t for t in root.iter() if t.tag == "table" and _CANVAS_RE.search(t.get("style") or "")),
        None,
    )
    if canvas is None:
        return untouched

    html_el, head, body = _ensure_document(root)
    backdrop = canvas.closest("div")
    backdrop_style = _read_style(backdrop) if backdrop else {}
    font_stack = backdrop_style.get("font-family") or "Arial, Helvetica, sans-serif"
    backdrop_color = backdrop_style.get("background-color", "")

    # Холст: 600 атрибутом — для Outlook, 100% с потолком — для остальных.
    canvas.set("width", str(EMAIL_CANVAS))
    # border-collapse — иначе соседние ячейки в Outlook разъезжаются на пару пикселей.
    _update_style(canvas, {"width": "100%", "max-width": f"{EMAIL_CANVAS}px", "border-collapse": "collapse"})

    _move_spacing_to_cells(body)

    ctx = _WidthContext(image_sizes=image_sizes or {})
    # Оформление текста начинается с обёртки холста: там его задаёт конструктор.
    _walk(canvas, EMAIL_CANVAS, ctx, _inherit(backdrop, {}) if backdrop else {})

    _build_head(head, _outlook_font(font_stack))
    html_el.set("lang", "ru")
    html_el.set("xmlns:v", "urn:schemas-microsoft-com:vml")
    html_el.set("xmlns:o", "urn:schemas-microsoft-com:office:office")
    _update_style(body, {"margin": "0", "padding": "0", "word-spacing": "normal"})
    if backdrop_color:
        # Часть клиентов срезает фон у обёрток, но оставляет у body.
        _update_style(body, {"background-color": backdrop_color})
        hex_color = _to_hex(backdrop_color)
        if hex_color:
            body.set("bgcolor", hex_color)

    return HardenResult(html=_to_html(root), clamped=ctx.clamped, unsized=ctx.unsized)


_DATA_IMG_RE = re.compile(r"<img\b[^>]*\bsrc\s*=\s*[\"']data:", re.IGNORECASE)
_HTTP_IMG_RE = re.compile(r"<img\b[^>]*\bsrc\s*=\s*[\"']http://", re.IGNORECASE)


def email_warnings(html: str | None, result: HardenResult | None = None) -> list[str]:
    """Что в письме может подвести у получателя — тексты для автора шаблона."""
    html = html or ""
    out: list[str] = []
    # Подвал с отпиской и трекинг добавят ещё около двух килобайт.
    size = len(html.encode("utf-8")) + 2048
    if size > GMAIL_CLIP_BYTES:
        out.append(
            f"Письмо весит {_js_round(size / 1024)} КБ. Gmail обрезает письма тяжелее 102 КБ и прячет "
            "конец вместе со ссылкой «Отписаться» — сократите текст или уберите лишние блоки."
        )
    if _DATA_IMG_RE.search(html):
        out.append(
            "В письме есть картинка, вставленная внутрь кода (data:). Gmail и Outlook такие не "
            "показывают — загрузите её через блок «Картинка»."
        )
    if _HTTP_IMG_RE.search(html):
        out.append(
            "Есть картинка по адресу http://. Часть почтовых сервисов покажет её только по нажатию — "
            "нужна ссылка https://."
        )
    if result and result.clamped:
        out.append(f"Элементы шире письма ({result.clamped}) сужены до 600 px — проверьте HTML-блоки в предпросмотре.")
    if result and result.unsized:
        out.append(
            f"У картинок ({result.unsized}) не удалось узнать размер — в Outlook они могут выйти крупнее. "
            "Задайте им ширину в настройках блока."
        )
    return out


def prepare_template_html(html: str, document: object, image_sizes: ImageSizes | None = None) -> tuple[str, list[str]]:
    """Письмо из конструктора сохраняется сразу в строгой вёрстке.

    Тогда предпросмотр, тестовое письмо и рассылка показывают одно и то же, а
    не три разных варианта одного шаблона. Чужая разметка сохраняется как есть,
    но предупреждения о весе и картинках получает и она.
    """
    if not html:
        return html, []
    if not is_builder_document(document):
        return html, email_warnings(html)
    result = harden_builder_html(html, image_sizes)
    return result.html, email_warnings(result.html, result)
