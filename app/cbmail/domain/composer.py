"""Сборка тела письма: шапка, подвал, подстановки, текстовая версия.

Чистые функции без ввода-вывода — вся логика подстановок покрыта тестами.

Главное исправление: текстовая версия письма больше не получается прогоном
HTML через ``strip_tags``. Тот подход оставлял в тексте содержимое ``<style>``
и ``<script>``, склеивал слова из соседних ячеек таблицы и терял ссылки —
получатели с текстовыми клиентами (и превью в списке писем у большинства
почтовых сервисов) видели кашу из CSS вперемешку с обрывками фраз.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

from cbmail.domain.email_harden import EMAIL_CANVAS, is_hardened
from cbmail.domain.html_document import (
    absolutize_images,
    cap_images,
    constrain_for_outlook,
    ensure_email_document,
    insert_into_body,
)

# Плейсхолдер, который пользователь ставит в тело письма руками — обычно внутри
# ссылки отписки вида https://site/unsubscribe/{{email}}/
EMAIL_PLACEHOLDER = "{{email}}"
UNSUBSCRIBE_PLACEHOLDER = "{{unsubscribe_url}}"
# Обращение к адресату. Имя берётся из списка получателей (колонка/формат
# «email, Имя»); если имени нет — подставляется запасное слово DEFAULT_NAME,
# чтобы «Здравствуйте, {{name}}!» не превращалось в «Здравствуйте, !».
NAME_PLACEHOLDER = "{{name}}"
DEFAULT_NAME = "коллеги"

#: Любая переменная в теле письма: ``{{номер_документа}}``, ``{{дата}}``.
#: Имя может быть русским — шаблоны пишет канцелярия, а не разработчик.
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}", re.UNICODE)

#: Имена, под которыми подставляются значения, известные самой системе
#: (ТЗ 2.4: «имя получателя, дата, номер документа»). Заданы здесь, а не по
#: месту использования, чтобы подсказка в редакторе и подстановка при отправке
#: не разошлись.
VAR_DATE = "дата"
VAR_REG_NUMBER = "номер"
VAR_RECIPIENT = "получатель"
VAR_CONTACT = "контрагент"

#: Что показывать в подсказке над редактором шаблона.
KNOWN_VARIABLES: dict[str, str] = {
    "name": "имя получателя из списка (иначе «коллеги»)",
    "email": "адрес получателя",
    VAR_DATE: "дата отправки, ДД.ММ.ГГГГ",
    VAR_REG_NUMBER: "регистрационный номер письма",
    VAR_RECIPIENT: "адрес получателя",
    VAR_CONTACT: "наименование контрагента из карточки",
}


def used_variables(*texts: str | None) -> list[str]:
    """Какие переменные встречаются в тексте — для подсказки в интерфейсе."""
    found: set[str] = set()
    for text in texts:
        if text:
            found.update(_PLACEHOLDER_RE.findall(text))
    return sorted(found)


def standard_variables(
    *,
    now: datetime | None = None,
    reg_number: str | None = None,
    recipient: str | None = None,
    contact: str | None = None,
) -> dict[str, str]:
    """Значения переменных, которые система знает сама.

    Незаполненное значение в словарь НЕ кладётся: пропущенная переменная должна
    остаться видимой в письме (см. :meth:`ComposedMessage.personalize`), а не
    превратиться в пустое место, которого никто не заметит.
    """
    values: dict[str, str] = {VAR_DATE: (now or datetime.now()).strftime("%d.%m.%Y")}
    if reg_number:
        values[VAR_REG_NUMBER] = reg_number
    if recipient:
        values[VAR_RECIPIENT] = recipient
    if contact:
        values[VAR_CONTACT] = contact
    return values


_UNSUBSCRIBE_RE = re.compile(r"\{\{\s*unsubscribe(?:_url)?\s*\}\}", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ComposedMessage:
    subject: str
    text_body: str
    html_body: str | None

    def personalize(
        self,
        email: str,
        unsubscribe_url: str | None = None,
        name: str | None = None,
        variables: dict[str, str] | None = None,
    ) -> ComposedMessage:
        """Подставить адрес, обращение и переменные шаблона в собранное тело.

        Выполняется для каждого получателя отдельно, но разбор и сборка тела —
        один раз на кампанию: раньше HTML-шаблон рендерился заново на каждое
        письмо, что на рассылке в 10 000 адресов означало 10 000 рендеров.

        ``name`` — имя адресата из списка получателей. Пустое имя заменяется
        запасным обращением DEFAULT_NAME. В HTML-версии имя и значения
        переменных ЭКРАНИРУЮТСЯ: значение вроде ``A & B <отдел>`` иначе сломало
        бы вёрстку письма или позволило бы подмешать разметку из списка
        получателей.

        ``variables`` — произвольные переменные шаблона (ТЗ 2.5), ``{{дата}}``,
        ``{{номер}}`` и прочие. Переменная, для которой значения нет, остаётся
        в письме как есть: пустое место на месте номера документа канцелярия не
        заметит, а ``{{номер}}`` в тексте увидит сразу.
        """
        display = name.strip() if name and name.strip() else DEFAULT_NAME

        # Ключи — имена переменных без скобок и в нижнем регистре: так
        # «{{ Name }}», «{{EMAIL}}» и «{{Дата}}» находят своё значение.
        base = {_var_key(key): str(value) for key, value in (variables or {}).items()}
        base.update({"email": email, "name": display})
        if unsubscribe_url is not None:
            base["unsubscribe_url"] = unsubscribe_url

        # Адрес отписки — наш собственный URL, экранировать его не нужно и
        # нельзя: ``&`` в параметрах превратился бы в ``&amp;`` и ссылка бы
        # перестала работать.
        html_repl = {
            key: (value if key == "unsubscribe_url" else _escape_name(value))
            for key, value in base.items()
        }

        return ComposedMessage(
            subject=_apply(self.subject, base),
            text_body=_apply(self.text_body, base),
            html_body=_apply(self.html_body, html_repl) if self.html_body else None,
        )


def _var_key(name: str) -> str:
    """Имя переменной в том виде, по которому ищется значение.

    Люди набирают «{{ name }}», «{{Name}}», «{{EMAIL}}» — точное совпадение
    строки пропускало всё, кроме канонической записи, и получатель видел в
    письме буквальное «{{ name }}». ``{{unsubscribe}}`` — синоним
    ``{{unsubscribe_url}}``: так ссылку отписки называет конструктор gravity.
    """
    key = name.strip().casefold()
    return "unsubscribe_url" if key == "unsubscribe" else key


def _apply(text: str, replacements: dict[str, str]) -> str:
    # Замена функцией, а не строкой: значение берётся как есть, без разбора
    # «» и «\g<…>», которые могли бы оказаться в имени из списка получателей.
    # Переменная без значения остаётся в тексте видимой — см. personalize.
    def substitute(match: re.Match[str]) -> str:
        return replacements.get(_var_key(match.group(1)), match.group(0))

    return _PLACEHOLDER_RE.sub(substitute, text)


def _escape_name(value: str) -> str:
    """Экранировать имя для вставки в HTML-тело (без превращения \\n в <br>)."""
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def compose(
    *,
    subject: str,
    body: str,
    header: str | None = None,
    footer: str | None = None,
    body_is_html: bool | None = None,
    add_unsubscribe: bool = False,
    images_base_url: str | None = None,
) -> ComposedMessage:
    """Собрать письмо из тела, шапки и подвала.

    ``body_is_html`` по умолчанию определяется автоматически: тело, пришедшее
    из визуального редактора, содержит разметку, а набранное руками — нет.
    Раньше HTML-версия строилась всегда, даже для простого текста, из-за чего
    переносы строк в набранном вручную письме схлопывались в один абзац.

    ``add_unsubscribe`` (только для массовых рассылок) добавляет ссылку отписки,
    если пользователь не вставил ``{{unsubscribe_url}}`` сам. Ключевой момент:
    даже для письма из простого текста строится HTML-версия, где «Отписаться» —
    это КЛИКАБЕЛЬНОЕ СЛОВО-ссылка, а не голый URL. Текстовая версия (для клиентов
    без HTML) сохраняет адрес ссылки рядом. Плейсхолдер подставляется адресно при
    отправке каждому получателю.

    ``images_base_url`` — домен сервиса. Если задан, относительные адреса
    картинок в HTML-версии превращаются в полные: иначе у получателя на месте
    картинки пусто (см. html_document.absolutize_images). Для предпросмотра в
    браузере не нужен — там относительный адрес и так открывается.
    """
    body = body or ""
    if body_is_html is None:
        body_is_html = looks_like_html(body)

    has_placeholder = bool(_UNSUBSCRIBE_RE.search(body))
    want_footer = add_unsubscribe and not has_placeholder

    if body_is_html:
        html_body = _wrap_html(body, header=header, footer=footer, add_unsubscribe=want_footer)
        html_body = absolutize_images(html_body, images_base_url)
        text_body = html_to_text(html_body)
        return ComposedMessage(subject=subject, text_body=text_body, html_body=html_body)

    text_body = _join_parts(header, body, footer)
    if want_footer:
        # HTML-версия из простого текста нужна ровно ради кликабельной «Отписаться».
        html_body = _plain_to_html(text_body) + _html_unsub_footer()
        html_body = absolutize_images(html_body, images_base_url)
        text_body = text_body + _text_unsub_footer()
        return ComposedMessage(subject=subject, text_body=text_body, html_body=html_body)

    return ComposedMessage(subject=subject, text_body=text_body, html_body=None)


def _join_parts(header: str | None, body: str, footer: str | None) -> str:
    parts = [part.strip() for part in (header, body, footer) if part and part.strip()]
    return "\n\n".join(parts)


def _wrap_html(
    body: str,
    *,
    header: str | None,
    footer: str | None,
    add_unsubscribe: bool = False,
) -> str:
    """Добавить шапку, подвал и ссылку отписки к HTML-телу.

    Шапка и подвал задаются в настройках профиля обычным текстом, поэтому
    экранируются — иначе символ ``<`` в подписи ломал вёрстку письма, а
    вставленный туда тег мог изменить его содержимое.

    Кладутся они внутрь ``<body>``, а не вокруг документа. Раньше шапка
    попадала перед ``<!DOCTYPE>``, а подвал и ссылка отписки — после
    ``</html>``: строгие почтовые клиенты такое выбрасывают, и получатель
    оставался без «Отписаться», ради которой подвал и добавляется.

    Заодно письмо приводится к годному для почты виду: в ``<head>`` появляется
    кодировка, картинкам ставится потолок, а вокруг содержимого добавляется
    рамка для Outlook. Сама вёрстка при этом не трогается — попытка «починить»
    её на лету уже ломала письма у получателей, см. html_document.
    """
    document = ensure_email_document(cap_images(body))
    # У строгого письма шапка и подвал встают в ту же колонку 600 px, что и
    # само письмо: иначе на широком экране подпись висит у левого края окна,
    # а письмо стоит по центру.
    frame = _in_canvas if is_hardened(body) else (lambda inner: inner)
    before = frame(f"<div>{_escape_to_html(header)}</div>") if header and header.strip() else ""
    tail: list[str] = []
    if footer and footer.strip():
        tail.append(frame(f"<div>{_escape_to_html(footer)}</div>"))
    if add_unsubscribe:
        tail.append(frame(_html_unsub_footer()))
    # Рамка ставится последней, чтобы накрыть и шапку с подвалом: они тоже
    # растягивались бы на всю ширину окна Outlook.
    return constrain_for_outlook(
        insert_into_body(document, before=before, after="\n".join(tail))
    )


def _in_canvas(inner: str) -> str:
    return (
        f'<table role="presentation" align="center" width="{EMAIL_CANVAS}" cellpadding="0" '
        f'cellspacing="0" border="0" style="width:100%;max-width:{EMAIL_CANVAS}px;margin:0 auto;'
        'border-collapse:collapse"><tr><td style="padding:8px 24px;font-family:Arial,Helvetica,'
        f'sans-serif;font-size:14px;color:#555555">{inner}</td></tr></table>'
    )


def _escape_to_html(text: str) -> str:
    escaped = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    return escaped.replace("\n", "<br>")


_HTML_MARKER_RE = re.compile(
    r"<\s*(?:!doctype|html|body|div|p|table|tr|td|br|span|a|img|h[1-6]|ul|ol|li|strong|em)\b",
    re.IGNORECASE,
)


def looks_like_html(text: str | None) -> bool:
    if not text:
        return False
    return bool(_HTML_MARKER_RE.search(text))


# --- Преобразование HTML в читаемый текст ------------------------------------

# Теги, чьё содержимое в текстовую версию попадать не должно вообще.
_INVISIBLE_TAGS = frozenset({"style", "script", "head", "title", "meta", "link"})

# Из них — одиночные: закрывающей пары у них не бывает.
#
# Раньше ``<meta>`` увеличивал счётчик невидимой области и ничем его не
# возвращал, поэтому весь текст после него пропадал. Любое письмо из визуального
# редактора начинается с ``<meta charset>`` — значит, уходило оно с ПУСТОЙ
# текстовой версией: в превью почтовых сервисов такое письмо выглядит пустым, а
# спам-фильтры считают его подозрительным.
_VOID_INVISIBLE_TAGS = frozenset({"meta", "link"})

# Теги, после которых нужен перенос строки.
_LINE_BREAK_TAGS = frozenset({"br", "tr", "li", "div", "p", "h1", "h2", "h3", "h4", "h5", "h6"})

# Теги, вокруг которых нужна пустая строка (границы абзацев).
_BLOCK_TAGS = frozenset({"p", "div", "table", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"})

# Ячейки таблицы: между ними нужен разделитель, иначе соседние ячейки
# склеиваются в одно слово. Вёрстка писем почти всегда табличная, поэтому
# случай не краевой, а основной.
_CELL_TAGS = frozenset({"td", "th"})


class _TextExtractor(HTMLParser):
    """Извлекает читаемый текст, сохраняя структуру абзацев и адреса ссылок."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._suppress_depth = 0
        self._link_target: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _INVISIBLE_TAGS:
            # Одиночный тег закрывать нечем — область подавления не открываем,
            # иначе весь текст после него пропадёт.
            if tag not in _VOID_INVISIBLE_TAGS:
                self._suppress_depth += 1
            return
        if self._suppress_depth:
            return

        if tag == "a":
            href = dict(attrs).get("href")
            # Якоря и mailto: в тексте бесполезны — дублировать их не нужно.
            if href and not href.startswith(("#", "javascript:")):
                self._link_target = href
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self._parts.append(f"[{alt}]")
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n\n")
        elif tag in _LINE_BREAK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # ``<meta/>`` и подобное: открывать и закрывать область нечего, а
        # базовая реализация позвала бы handle_starttag и оставила счётчик
        # поднятым навсегда.
        if tag in _INVISIBLE_TAGS:
            return
        super().handle_startendtag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _INVISIBLE_TAGS:
            if tag not in _VOID_INVISIBLE_TAGS:
                self._suppress_depth = max(0, self._suppress_depth - 1)
            return
        if self._suppress_depth:
            return

        if tag == "a" and self._link_target:
            # Ссылку выводим рядом с текстом: иначе в текстовой версии
            # предложение «нажмите здесь» теряет всякий смысл.
            self._parts.append(f" ({self._link_target})")
            self._link_target = None
        elif tag in _CELL_TAGS:
            self._parts.append("\t")
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n\n")
        elif tag in _LINE_BREAK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._suppress_depth:
            return
        self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def html_to_text(html: str) -> str:
    """Преобразовать HTML письма в читаемую текстовую версию."""
    if not html:
        return ""

    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        # Разметка из внешних редакторов бывает некорректной. Текстовая версия
        # важна, но не настолько, чтобы из-за неё не ушло письмо целиком.
        return _fallback_strip_tags(html)

    text = unescape(parser.get_text())
    # Схлопываем пробелы внутри строк, но сохраняем переносы.
    lines = [_WHITESPACE_RE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    return _BLANK_LINES_RE.sub("\n\n", text).strip()


_TAG_RE = re.compile(r"<[^>]+>")
_INVISIBLE_BLOCK_RE = re.compile(
    r"<(style|script|head)\b.*?</\1>", re.IGNORECASE | re.DOTALL
)


def _fallback_strip_tags(html: str) -> str:
    without_invisible = _INVISIBLE_BLOCK_RE.sub(" ", html)
    text = unescape(_TAG_RE.sub(" ", without_invisible))
    return _BLANK_LINES_RE.sub("\n\n", _WHITESPACE_RE.sub(" ", text)).strip()


def build_unsubscribe_url(base_url: str, email: str, scope: str = "") -> str:
    """Ссылка отписки для конкретного адреса и отправителя.

    Email передаётся через query-параметр ``e`` (не в пути), потому что символ
    ``@`` в URL-пути ненадёжен: nginx/прокси трактуют всё после ``@`` как хост
    и обрезают путь, что приводит к 400 при любом кодировании.

    ``scope`` — домен отправителя. Он попадает в параметр ``d`` и делает отписку
    адресной: человек, отписавшийся от писем одного домена, продолжает получать
    письма от другого. Пустой ``scope`` (старые письма) означает глобальную
    отписку — обратная совместимость сохранена.

    Формат: {base_url}/unsubscribe?e=user%40domain.com&d=sender-domain.ru
    """
    from urllib.parse import quote

    url = f"{base_url.rstrip('/')}/unsubscribe?e={quote(email, safe='')}"
    if scope:
        url += f"&d={quote(scope, safe='')}"
    return url


_UNSUB_TEXT = (
    "Вы получили это письмо, потому что ваш адрес есть в списке рассылки."
)


def _html_unsub_footer() -> str:
    """HTML-подвал: «Отписаться» — кликабельное слово-ссылка."""
    return (
        '\n<div style="margin-top:24px;padding-top:12px;border-top:1px solid #e5e5e5;'
        'font-size:12px;color:#888888;text-align:center">'
        f'{_UNSUB_TEXT} '
        f'<a href="{UNSUBSCRIBE_PLACEHOLDER}" style="color:#888888">Отписаться</a></div>'
    )


def _text_unsub_footer() -> str:
    """Текстовый подвал: для клиентов без HTML показываем адрес ссылки рядом."""
    return f"\n\n—\n{_UNSUB_TEXT}\nОтписаться: {UNSUBSCRIBE_PLACEHOLDER}"


def _plain_to_html(text: str) -> str:
    """Простой текст → минимальный HTML: экранирование + переносы строк.

    Нужен, чтобы у письма из простого текста была HTML-версия, в которой ссылка
    отписки кликабельна. Без неё «Отписаться» пришлось бы показывать голым URL.
    """
    return f'<div style="white-space:pre-wrap">{_escape_to_html(text)}</div>'


def combine_body(template_body: str | None, extra_text: str | None) -> str:
    """Объединить готовый шаблон и собственный текст пользователя.

    Поддерживаются все сочетания, как и просил пользователь:

    * только шаблон (текст пуст) → возвращается шаблон;
    * только текст (шаблон не выбран) → возвращается текст;
    * и то и другое → СВЕРХУ идёт личный текст пользователя, НИЖЕ — оформление
      шаблона. Так письмо начинается с обращения, а под ним — готовый макет.

    Если в игре есть HTML (обычно шаблон из конструктора), результат — HTML:
    простой текст пользователя аккуратно оборачивается, чтобы переносы строк не
    схлопнулись и вёрстка шаблона не поехала.
    """
    template_body = template_body or ""
    extra_text = (extra_text or "").strip()

    if not template_body:
        return extra_text
    if not extra_text:
        return template_body

    if looks_like_html(template_body) or looks_like_html(extra_text):
        extra_html = extra_text if looks_like_html(extra_text) else _plain_to_html(extra_text)
        return f"{extra_html}\n{template_body}"
    return f"{extra_text}\n\n{template_body}"
