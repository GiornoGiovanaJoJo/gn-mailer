"""Строгая вёрстка письма из конструктора и возврат ширин.

Проверки повторяют ``email-harden.test.ts`` и ``restore-widths.test.ts`` из
gravity-rpa-crm: конструктор тот же, и вести себя письма должны одинаково в
обоих продуктах.
"""

from __future__ import annotations

import re

import pytest

from cbmail.domain import composer, email_harden, html_document, restore_widths
from cbmail.domain.email_harden import _Node, _parse

# Разметка ровно такая, какую отдаёт конструктор (renderToStaticMarkup
# EmailBuilder.js): корневой <div> с фоном и отступом, холст с max-width,
# блоки на <div> с padding, картинка без размеров.
BUILDER_HTML = (
    '<!DOCTYPE html><html><head><link rel="preload" as="image" href="https://x.test/a.jpg"/></head><body>'
    '<div style="background-color:#F5F5F5;color:#262626;font-family:&quot;Helvetica Neue&quot;, Arial, '
    'sans-serif;font-size:16px;line-height:1.5;padding:32px 0;width:100%;min-height:100%">'
    '<table align="center" width="100%" style="margin:0 auto;max-width:600px;background-color:#FFFFFF" '
    'role="presentation" cellSpacing="0" cellPadding="0" border="0"><tbody><tr style="width:100%"><td>'
    '<h2 style="font-weight:bold;margin:0;font-size:24px;padding:16px 24px 0px 24px">Заголовок</h2>'
    '<div style="font-size:14px;padding:16px 24px 16px 24px">Текст письма</div>'
    '<div style="padding:0px 0px 0px 0px;text-align:center"><img alt="" src="https://x.test/a.jpg" '
    'style="outline:none;border:none;display:inline-block;max-width:100%"/></div>'
    '<div style="padding:8px 24px"><img alt="" src="https://x.test/b.jpg" width="300" height="200" '
    'style="width:300px;height:200px;max-width:100%"/></div>'
    '<div style="padding:0 24px"><table width="900"><tr><td>широкая вставка</td></tr></table></div>'
    "</td></tr></tbody></table></div></body></html>"
)

SIZES = {"https://x.test/a.jpg": (1200, 600)}
BUILDER_JSON = '{"root": {"type": "EmailLayout", "data": {}}}'


def _all(root: _Node, tag: str) -> list[_Node]:
    return [n for n in root.iter() if n.tag == tag]


def _img(root: _Node, src_end: str) -> _Node:
    return next(n for n in _all(root, "img") if (n.get("src") or "").endswith(src_end))


@pytest.fixture(scope="module")
def hardened() -> email_harden.HardenResult:
    return email_harden.harden_builder_html(BUILDER_HTML, SIZES)


@pytest.fixture(scope="module")
def doc(hardened: email_harden.HardenResult) -> _Node:
    return _parse(hardened.html)


class TestHardenBuilderHtml:
    def test_canvas_is_600_by_attribute(self, doc: _Node) -> None:
        # Его понимает Outlook, max-width — нет.
        canvas = next(t for t in _all(doc, "table") if t.get("align") == "center")
        assert canvas.get("width") == "600"
        assert "max-width:600px" in canvas.get("style")
        assert "width:100%" in canvas.get("style")

    def test_viewport_and_light_scheme(self, doc: _Node) -> None:
        metas = _all(doc, "meta")
        assert any(m.get("name") == "viewport" for m in metas)
        assert any(m.get("name") == "color-scheme" and m.get("content") == "light only" for m in metas)
        assert not any(link.get("rel") == "preload" for link in _all(doc, "link"))

    def test_padding_moved_into_cells(self, doc: _Node) -> None:
        for div in _all(doc, "div"):
            assert not re.search(r"padding:\s*[1-9]", div.get("style") or "")
        h2 = _all(doc, "h2")[0]
        assert "padding" not in h2.get("style")
        assert "padding:16px 24px 0px 24px" in h2.parent.get("style")

    def test_unsized_image_gets_width_of_column(self, doc: _Node) -> None:
        img = _img(doc, "a.jpg")
        assert img.get("width") == "600"
        assert img.get("height") == "300"
        assert "height:auto" in img.get("style")

    def test_sized_image_shrinks_proportionally(self, doc: _Node) -> None:
        img = _img(doc, "b.jpg")
        assert img.get("width") == "300"
        assert "max-width:300px" in img.get("style")
        assert "height:auto" in img.get("style")

    def test_logo_with_height_only_does_not_grow(self) -> None:
        logo = '<img src="https://x.test/logo.png" height="16" style="height:16px;max-width:100%">'
        html = BUILDER_HTML.replace("Текст письма", logo)
        unknown = _img(_parse(email_harden.harden_builder_html(html).html), "logo.png")
        assert "height:16px" in unknown.get("style")
        known = _img(
            _parse(email_harden.harden_builder_html(html, {"https://x.test/logo.png": (400, 64)}).html),
            "logo.png",
        )
        assert known.get("width") == "100"
        assert known.get("height") == "16"

    def test_wide_insert_is_clamped(self, doc: _Node, hardened: email_harden.HardenResult) -> None:
        wide = next(
            t for t in _all(doc, "table") if t.text_content() == "широкая вставка" and t.get("role") != "presentation"
        )
        assert wide.get("width") == "552"
        assert hardened.clamped >= 1
        assert hardened.unsized == 0

    def test_text_style_pinned_into_cells(self, doc: _Node) -> None:
        # Word не наследует цвет и кегль из обёртки во вложенную таблицу.
        cell = next(td for td in _all(doc, "td") if td.text_content() == "Текст письма")
        assert "color:#262626" in cell.get("style")
        assert "font-size:14px" in cell.get("style")

    def test_font_pinned_for_outlook(self, hardened: email_harden.HardenResult) -> None:
        assert "font-family:Arial, Helvetica, sans-serif!important" in hardened.html
        assert 'bgcolor="#F5F5F5"' in hardened.html
        assert "<!DOCTYPE html>" in hardened.html

    def test_second_pass_changes_nothing(self, hardened: email_harden.HardenResult) -> None:
        assert email_harden.is_hardened(hardened.html)
        assert email_harden.harden_builder_html(hardened.html).html == hardened.html

    def test_no_second_outlook_frame(self, hardened: email_harden.HardenResult) -> None:
        assert html_document.constrain_for_outlook(hardened.html) == hardened.html

    def test_foreign_markup_untouched(self) -> None:
        hand = '<html><body><table width="900"><tr><td>x</td></tr></table></body></html>'
        assert email_harden.harden_builder_html(hand).html == hand

    def test_unsubscribe_footer_in_same_column(self, hardened: email_harden.HardenResult) -> None:
        out = composer.compose(subject="Т", body=hardened.html, add_unsubscribe=True).html_body
        footer = [t for t in _all(_parse(out), "table") if t.get("width") == "600" and "Отписаться" in t.text_content()]
        assert footer
        assert "mso-email-frame" not in out

    def test_placeholders_survive(self) -> None:
        html = BUILDER_HTML.replace("Текст письма", 'Здравствуйте, {{name}}! <a href="{{unsubscribe_url}}">x</a>')
        out = email_harden.harden_builder_html(html).html
        assert "{{name}}" in out and 'href="{{unsubscribe_url}}"' in out

    def test_builder_document_detection(self) -> None:
        assert email_harden.is_builder_document({"root": {"type": "EmailLayout", "data": {}}})
        assert email_harden.is_builder_document(BUILDER_JSON)
        assert not email_harden.is_builder_document({"blocks": []})
        assert not email_harden.is_builder_document(None)
        assert not email_harden.is_builder_document("не json")

    def test_warnings_heavy_and_data_images(self) -> None:
        heavy = f"<p>{'а' * 60_000}</p><img src=\"data:image/png;base64,AAA\">"
        warnings = email_harden.email_warnings(heavy)
        assert any("102 КБ" in w for w in warnings)
        assert any("data:" in w for w in warnings)

    def test_prepare_template_html(self) -> None:
        html, warnings = email_harden.prepare_template_html(BUILDER_HTML, BUILDER_JSON, SIZES)
        assert email_harden.is_hardened(html)
        assert any("сужены до 600 px" in w for w in warnings)
        # Без документа конструктора вёрстка не трогается.
        same, _ = email_harden.prepare_template_html(BUILDER_HTML, "", SIZES)
        assert same == BUILDER_HTML

    def test_image_sizes_are_validated(self) -> None:
        raw = '{"https://a/1.png": {"width": 10, "height": 20}, "x": {"width": -1, "height": 5}, "y": 3}'
        assert email_harden.parse_image_sizes(raw) == {"https://a/1.png": (10, 20)}
        assert email_harden.parse_image_sizes("мусор") == {}


class TestRestoreWidths:
    """Ремонт разметки, испорченной «ослаблением ширин»."""

    @pytest.mark.parametrize(
        ("damaged", "restored"),
        [
            (
                '<table style="max-width:900px;width:100%"><tr><td>текст</td></tr></table>',
                '<table width="900"><tr><td>текст</td></tr></table>',
            ),
            (
                '<table style="background:#fff;max-width:900px;width:100%;color:#222">',
                '<table style="background:#fff;color:#222" width="900">',
            ),
            # Атрибут width у div ничего не значит — там ширина и была стилем.
            ('<div style="max-width:880px;width:100%">', '<div style="width:880px">'),
            ('<td style="max-width:880px;width:100%">', '<td width="880">'),
            ('<table width="700" style="max-width:900px;width:100%">', '<table width="700" style="width:900px">'),
            ('<td style="max-width:880px;width:100%"/>', '<td width="880"/>'),
        ],
    )
    def test_restores(self, damaged: str, restored: str) -> None:
        assert restore_widths.restore_fixed_widths(damaged) == restored

    @pytest.mark.parametrize(
        "own",
        [
            '<table style="max-width:600px;width:100%">',
            '<table align="center" width="100%" style="margin:0 auto;max-width:600px">',
            '<table style="width:100%">',
        ],
    )
    def test_leaves_healthy_markup(self, own: str) -> None:
        assert restore_widths.restore_fixed_widths(own) == own

    def test_idempotent(self) -> None:
        once = restore_widths.restore_fixed_widths('<table style="max-width:900px;width:100%">')
        assert restore_widths.restore_fixed_widths(once) == once

    def test_candidates(self) -> None:
        assert restore_widths.has_relaxed_widths('<table style="max-width:900px;width:100%">')
        assert not restore_widths.has_relaxed_widths('<table width="900">')
        assert not restore_widths.has_relaxed_widths(None)
        assert not restore_widths.has_relaxed_widths("")

    def test_builder_document(self) -> None:
        doc = {
            "root": {"type": "EmailLayout", "data": {"childrenIds": ["b1"]}},
            "b1": {
                "type": "Html",
                "data": {"props": {"contents": '<table style="max-width:900px;width:100%"></table>'}},
            },
        }
        out = restore_widths.restore_document_widths(doc)
        assert out["b1"]["data"]["props"]["contents"] == '<table width="900"></table>'
        assert out["root"] == doc["root"]
        assert restore_widths.restore_document_widths(None) is None
        assert restore_widths.restore_document_widths({}) == {}
