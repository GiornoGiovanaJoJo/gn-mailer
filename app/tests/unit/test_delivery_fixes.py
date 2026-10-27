"""Исправления по жалобам «шаблон ломается» и «на Яндексе нет картинок»."""

from __future__ import annotations

from email import message_from_bytes
from email.policy import default as default_policy

import pytest

from cbmail.core.config import get_settings
from cbmail.domain import composer, html_document
from cbmail.services import campaign_sender
from cbmail.smtp.sender import Attachment, OutgoingMessage


class TestPlaceholders:
    @pytest.mark.parametrize("placeholder", ["{{name}}", "{{ name }}", "{{Name}}", "{{ NAME }}"])
    def test_name_placeholder_in_any_spelling(self, placeholder: str) -> None:
        msg = composer.compose(subject=f"Привет, {placeholder}", body=f"Здравствуйте, {placeholder}!")
        out = msg.personalize("a@x.ru", name="Анна")
        assert out.subject == "Привет, Анна"
        assert out.text_body == "Здравствуйте, Анна!"

    def test_email_placeholder_with_spaces(self) -> None:
        msg = composer.compose(subject="s", body="Ваш адрес: {{ email }}")
        assert msg.personalize("a@x.ru").text_body == "Ваш адрес: a@x.ru"

    def test_name_with_markup_is_escaped_in_html_only(self) -> None:
        msg = composer.compose(subject="s", body="<p>Здравствуйте, {{name}}!</p>")
        out = msg.personalize("a@x.ru", name="ООО «A & B» <отдел>")
        assert "ООО «A &amp; B» &lt;отдел&gt;" in (out.html_body or "")
        assert "<отдел>" not in (out.html_body or "")

    def test_backslash_sequences_in_name_are_taken_literally(self) -> None:
        msg = composer.compose(subject="{{name}}", body="текст")
        assert msg.personalize("a@x.ru", name=r"Иван \1 \g<0>").subject == r"Иван \1 \g<0>"

    def test_unsubscribe_short_placeholder_is_filled_in_text(self) -> None:
        msg = composer.compose(subject="s", body="Отписаться: {{unsubscribe}}", add_unsubscribe=True)
        out = msg.personalize("a@x.ru", "https://svc/unsubscribe?e=a%40x.ru")
        assert "https://svc/unsubscribe?e=a%40x.ru" in out.text_body
        # Свой плейсхолдер вписан — второй подвал с отпиской не нужен.
        assert out.text_body.count("unsubscribe?e=") == 1


class TestLocalImages:
    HTML = (
        '<html><body><img src="/media/email_images/a.png">'
        '<img alt="x" src="https://svc.example/media/email_images/b.png">'
        '<img src="https://cdn.example/logo.png"><img src="/media/email_images/a.png"></body></html>'
    )

    def test_finds_only_own_images_once(self) -> None:
        found = html_document.local_image_sources(
            self.HTML, media_url="/media/", base_url="https://svc.example"
        )
        assert found == ["/media/email_images/a.png", "https://svc.example/media/email_images/b.png"]

    def test_replaces_sources(self) -> None:
        out = html_document.replace_image_sources(self.HTML, {"/media/email_images/a.png": "cid:x"})
        assert out.count('src="cid:x"') == 2
        assert 'src="https://cdn.example/logo.png"' in out


class TestInlineImagesInMessage:
    def test_inline_image_is_related_part_not_attachment(self) -> None:
        msg = OutgoingMessage(
            subject="s",
            text_body="t",
            html_body='<html><body><img src="cid:img1@cbmail.local"></body></html>',
            from_email="from@x.ru",
            attachments=[
                Attachment("a.png", b"\x89PNG", "image/png", content_id="img1@cbmail.local"),
                Attachment("doc.pdf", b"%PDF", "application/pdf"),
            ],
        ).build("to@x.ru")

        parsed = message_from_bytes(msg.as_bytes(), policy=default_policy)
        related = [p for p in parsed.walk() if p.get_content_type() == "multipart/related"]
        assert related, "картинка должна идти внутри multipart/related рядом с HTML"
        image = next(p for p in parsed.walk() if p.get_content_type() == "image/png")
        assert image["Content-ID"] == "<img1@cbmail.local>"
        assert image.get_content_disposition() == "inline"
        attachments = [p.get_filename() for p in parsed.iter_attachments()]
        assert attachments == ["doc.pdf"]


class TestEmbedLocalImages:
    @pytest.fixture(autouse=True)
    def fresh_settings(self):
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    @pytest.fixture
    def media(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        root = tmp_path / "media"
        images = root / "email_images"
        images.mkdir(parents=True)
        (images / "a.png").write_bytes(b"\x89PNG-data")
        monkeypatch.setenv("MEDIA_ROOT", str(root))
        return root

    def _message(self, base: str) -> composer.ComposedMessage:
        return composer.compose(
            subject="s",
            body='<p><img src="/media/email_images/a.png"><img src="/media/../secret.png"></p>',
            images_base_url=base or None,
        )

    def test_bare_ip_service_embeds_images(self, media, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PUBLIC_BASE_URL", "http://195.161.41.62:8002")
        message, images = campaign_sender.embed_local_images(self._message("http://195.161.41.62:8002"))

        assert len(images) == 1
        assert images[0].content == b"\x89PNG-data"
        assert f'src="cid:{images[0].content_id}"' in (message.html_body or "")
        assert "195.161.41.62:8002/media/email_images/a.png" not in (message.html_body or "")

    def test_path_outside_media_is_never_read(self, media, monkeypatch: pytest.MonkeyPatch) -> None:
        (media.parent / "secret.png").write_bytes(b"secret")
        monkeypatch.setenv("PUBLIC_BASE_URL", "")
        _, images = campaign_sender.embed_local_images(self._message(""))
        assert [i.content for i in images] == [b"\x89PNG-data"]

    def test_https_domain_keeps_links(self, media, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://mail.example.ru")
        message, images = campaign_sender.embed_local_images(self._message("https://mail.example.ru"))
        assert images == []
        assert "https://mail.example.ru/media/email_images/a.png" in (message.html_body or "")

    def test_mode_can_be_forced(self, media, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://mail.example.ru")
        monkeypatch.setenv("INLINE_IMAGES", "always")
        _, images = campaign_sender.embed_local_images(self._message("https://mail.example.ru"))
        assert len(images) == 1
