"""Конфигурация приложения.

Все настройки читаются из окружения один раз при старте и дальше неизменны.
Отсутствие обязательной переменной — ошибка запуска, а не сюрприз в рантайме:
в старой версии половина настроек бралась через ``getattr(settings, ..., default)``,
из-за чего опечатка в имени переменной тихо превращалась в дефолт.
"""

from __future__ import annotations

from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, PostgresDsn, RedisDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # --- Общие ---
    debug: bool = Field(default=False, alias="DJANGO_DEBUG")
    secret_key: str = Field(alias="DJANGO_SECRET_KEY")
    timezone: str = Field(default="Europe/Moscow", alias="TIME_ZONE")

    # --- База данных ---
    postgres_db: str = Field(alias="POSTGRES_DB")
    postgres_user: str = Field(alias="POSTGRES_USER")
    postgres_password: str = Field(alias="POSTGRES_PASSWORD")
    postgres_host: str = Field(default="localhost", alias="DJANGO_POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="DJANGO_POSTGRES_PORT")

    # --- Redis / Celery ---
    redis_host: str = Field(default="localhost", alias="DJANGO_REDIS_HOST")
    redis_port: int = Field(default=6379, alias="DJANGO_REDIS_PORT")

    # --- Файлы ---
    media_root: Path = Field(default=Path("_media"), alias="MEDIA_ROOT")
    static_root: Path = Field(default=Path("_static"), alias="STATIC_ROOT")
    media_url: str = "/media/"
    static_url: str = "/static/"

    # --- Публичный адрес сервиса ---
    # Полный внешний адрес (https://домен). По нему строятся абсолютные ссылки
    # в письмах: отписка, трекинг и, главное, адреса картинок — относительный
    # /media/... у получателя не открывается. Пустой — ссылки останутся
    # относительными/локальными (годно только для локальной разработки).
    public_base_url: str = Field(default="", alias="PUBLIC_BASE_URL")
    # Вкладывать ли собственные картинки в письмо (cid:) вместо ссылки на сервис.
    # auto — вкладывать, пока у сервиса нет адреса https://: прокси картинок
    # Яндекса и Gmail не ходят на голый IP с портом, и получатель видит пустоту.
    # always / never — принудительно.
    inline_images: str = Field(default="auto", alias="INLINE_IMAGES")

    # --- Модуль канцелярии (нумерация и трекинг корреспонденции) ---
    # Дополнительный функционал поверх рассылки: автонумерация писем, журнал
    # событий, сроки ответа, привязка к карточкам контрагентов, мета-ссылка
    # «Ответить» (тред по заголовкам). ВЫКЛЮЧЕН по умолчанию: на установках, где
    # он не нужен (например, обычная рассылка), поведение остаётся прежним —
    # ни заголовки писем, ни интерфейс не меняются, пока флаг не включён.
    correspondence_enabled: bool = Field(default=False, alias="CORRESPONDENCE_ENABLED")
    # Префикс регистрационного номера и tracking-токена (разный у разных
    # заказчиков). Короткий буквенный код организации.
    correspondence_prefix: str = Field(default="COR", alias="CORRESPONDENCE_PREFIX")

    # --- Приём входящей почты (ТЗ 2.7, 3.2) ---
    # Ящик, который модуль читает по IMAP, чтобы ставить входящие на учёт и
    # привязывать ответы к нашим исходящим письмам. Пустой хост — приём просто
    # выключен: до выдачи доступа к Zimbra система работает только на отправку.
    correspondence_imap_host: str = Field(default="", alias="CORRESPONDENCE_IMAP_HOST")
    correspondence_imap_port: int = Field(default=993, alias="CORRESPONDENCE_IMAP_PORT")
    correspondence_imap_user: str = Field(default="", alias="CORRESPONDENCE_IMAP_USER")
    correspondence_imap_password: str = Field(default="", alias="CORRESPONDENCE_IMAP_PASSWORD")
    correspondence_imap_ssl: bool = Field(default=True, alias="CORRESPONDENCE_IMAP_SSL")
    correspondence_imap_folder: str = Field(default="INBOX", alias="CORRESPONDENCE_IMAP_FOLDER")

    # --- Работа внутри периметра (ТЗ 3.3) ---
    # На установке Заказчика Модулю запрещено выпускать данные наружу контура.
    # Само приложение в интернет и так не ходит, но ПИСЬМА, которые оно шлёт,
    # до сих пор уводили получателя за периметр: в каждое массовое письмо
    # вставлялись счётчик открытий (картинка с нашего адреса), переходы по
    # ссылкам через редирект и футер «Отписаться». Для маркетинговой рассылки
    # это норма, для служебной корреспонденции — нарушение требования и просто
    # неуместно. Флаг выключает всё перечисленное разом, чтобы это не зависело
    # от того, вспомнил ли кто-то снять галочку.
    closed_perimeter: bool = Field(default=False, alias="CLOSED_PERIMETER")

    @property
    def tracking_allowed(self) -> bool:
        """Можно ли встраивать в письма счётчики и ссылки на наш адрес."""
        return not self.closed_perimeter

    # --- Лицензия ---
    license_file: Path | None = Field(default=None, alias="LICENSE_FILE")

    # --- Сессии ---
    session_cookie_name: str = "sessionid"
    session_max_age_seconds: int = 60 * 60 * 24 * 14  # 2 недели

    # --- Ограничения SMTP ---
    smtp_timeout_seconds: int = 30
    smtp_max_attachments: int = 3
    smtp_attachment_max_bytes: int = 10 * 1024 * 1024

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("debug", mode="before")
    @classmethod
    def _parse_debug(cls, value: object) -> bool:
        """DJANGO_DEBUG в .env записан как ``1  # 0|1 - false|true``.

        Значение с висящим комментарием ломало bool-приведение, поэтому режем
        по первому пробелу и принимаем привычные текстовые варианты.
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return bool(value)
        if isinstance(value, str):
            head = value.split("#", 1)[0].strip().lower()
            return head in {"1", "true", "yes", "on"}
        return False

    @model_validator(mode="after")
    def _public_url_stays_inside(self) -> Settings:
        """В закрытом контуре адрес сервиса не должен быть публичным.

        Проверяем только то, о чём можно судить достоверно, — адрес, записанный
        числовым IP. Если он глобально маршрутизируемый, значит в ``.env``
        осталось значение от внешней установки, и картинки в письмах повели бы
        получателя наружу периметра. Доменное имя не проверяем: снаружи нельзя
        отличить внутреннее ``mail.niipp.ru`` от внешнего, а падать на верной
        настройке хуже, чем пропустить неверную.
        """
        if not self.closed_perimeter or not self.public_base_url:
            return self

        host = urlsplit(self.public_base_url).hostname or ""
        try:
            address = ip_address(host)
        except ValueError:
            return self  # имя, а не адрес — судить не беремся

        if address.is_global:
            raise ValueError(
                f"CLOSED_PERIMETER=1, но PUBLIC_BASE_URL указывает на внешний адрес {host}. "
                "Укажите адрес сервиса внутри контура Заказчика."
            )
        return self

    @property
    def database_url(self) -> str:
        return str(
            PostgresDsn.build(
                scheme="postgresql+asyncpg",
                username=self.postgres_user,
                password=self.postgres_password,
                host=self.postgres_host,
                port=self.postgres_port,
                path=self.postgres_db,
            )
        )

    @property
    def sync_database_url(self) -> str:
        """Синхронный URL — нужен Alembic и Celery-воркеру."""
        return str(
            PostgresDsn.build(
                scheme="postgresql+psycopg",
                username=self.postgres_user,
                password=self.postgres_password,
                host=self.postgres_host,
                port=self.postgres_port,
                path=self.postgres_db,
            )
        )

    @property
    def redis_url(self) -> str:
        return str(
            RedisDsn.build(
                scheme="redis",
                host=self.redis_host,
                port=self.redis_port,
                path="0",
            )
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
