import re
from email import policy
from email.errors import HeaderParseError, NonASCIILocalPartDefect
from functools import lru_cache
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_PRICE_MARKUP_PERCENT = 20
DEFAULT_DELIVERY_EXTRA_DAYS = 0


def _integration_url(value: str, *, origin: bool, allow_loopback: bool = False) -> bool:
    if not value or any(c.isspace() or ord(c) < 32 or c in "\\?#" for c in value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        port = url.port
    except ValueError:
        return False
    if not host or url.username is not None or url.password is not None:
        return False
    try:
        address = ip_address(host)
    except ValueError:
        loopback = host == "localhost"
        public = bool(
            re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", host)
        ) and not host.endswith((".local", ".localhost", ".internal"))
    else:
        loopback, public = address.is_loopback, address.is_global
    if origin:
        return url.path in ("", "/") and (
            (allow_loopback and loopback and url.scheme in ("http", "https"))
            or (public and url.scheme == "https")
        )
    return public and url.scheme == "https" and port in (None, 443) and bool(url.path.strip("/"))


def is_single_mailbox(value: str) -> bool:
    if len(value) > 254 or not value.isprintable() or value.count("@") != 1:
        return False
    try:
        header = policy.default.header_factory("To", value)
    except (HeaderParseError, ValueError, IndexError, RecursionError):
        return False
    # SMTPUTF8 поддерживает адреса с международной локальной частью.
    return (
        len(header.addresses) == 1
        and header.addresses[0].addr_spec == value
        and all(isinstance(defect, NonASCIILocalPartDefect) for defect in header.defects)
    )


def receipt_allows_status(method: str | None, order_status: str) -> bool:
    if method in {"full_prepayment", "full_payment_on_consent"}:
        return order_status in {"new", "confirmed"}
    if method == "full_payment":
        return order_status in {"shipped", "done"}
    return method in {None, ""}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    database_url: str = "postgresql+asyncpg://dasauto:dasauto@localhost:5432/dasauto"
    db_pool_size: int = Field(default=5, gt=0)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_recycle_seconds: int = -1
    app_env: Literal["local", "production"] = "local"
    session_https_only: bool = False
    allowed_hosts: list[str] = ["*"]
    debug: bool = False
    secret_key: str = "change-me-in-production"  # подпись cookie сессии
    session_max_age_days: int = 30

    price_provider: Literal["demo", "autoeuro"] = "demo"
    v01_enabled: bool = False
    v01_login: str = Field(default="", repr=False)
    v01_password_md5: SecretStr = SecretStr("")
    autoeuro_api_key: str = ""
    autoeuro_delivery_key: str = ""
    autoeuro_base_url: str = "https://api.autoeuro.ru/api/v2/json"
    price_cache_ttl_minutes: int = 30
    autoeuro_payer_key: str = ""  # плательщик из /get_payers; пусто — первый в списке
    # Отправлять ли заказы клиентов поставщику. На локальной машине держать выключенным:
    # включённая отправка создаёт настоящие заказы и списывает деньги с баланса в autoeuro
    supplier_orders_enabled: bool = False
    supplier_orders_retry_minutes: int = 5
    supplier_orders_max_attempts: int = 12
    price_markup_percent: float = DEFAULT_PRICE_MARKUP_PERCENT  # наценка к цене поставщика, %
    delivery_extra_days: int = DEFAULT_DELIVERY_EXTRA_DAYS  # сдвиг сроков поставки относительно поставщика, дней

    password_reset_enabled: bool = False
    password_reset_public_origin: str = ""
    password_reset_smtp_host: str = ""
    password_reset_smtp_port: int = Field(default=465, ge=1, le=65535)
    password_reset_smtp_security: Literal["ssl", "starttls"] = "ssl"
    password_reset_smtp_user: str = Field(default="", repr=False)
    password_reset_smtp_password: SecretStr = SecretStr("")
    password_reset_from_email: str = ""

    telegram_order_notifications_enabled: bool = False
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = Field(default="", repr=False)
    telegram_public_origin: str = ""

    tbank_demo_enabled: bool = False
    tbank_live_enabled: bool = False
    tbank_accept_new_payments: bool = True
    tbank_terminal_key: str = Field(default="", repr=False)
    tbank_password: SecretStr = SecretStr("")
    tbank_public_origin: str = ""
    tbank_notification_url: str = ""
    tbank_ca_file: str = ""
    tbank_receipt_mode: Literal["", "tbank", "external"] = ""
    tbank_receipt_ffd: Literal["", "1.05", "1.2"] = ""
    tbank_receipt_taxation: Literal[
        "", "osn", "usn_income", "usn_income_outcome", "esn", "patent"
    ] = ""
    tbank_receipt_tax: Literal[
        "", "none", "vat0", "vat5", "vat7", "vat10", "vat22", "vat105", "vat107", "vat110", "vat122"
    ] = ""
    tbank_receipt_payment_method: Literal[
        "", "full_payment", "full_prepayment", "full_payment_on_consent"
    ] = ""

    # Прайс-лист склада autoeuro (ZIP с CSV) для каталога по брендам и категориям.
    price_list_source: Literal["url", "mail"] = "url"
    price_list_mail_user: str = ""
    price_list_mail_password: SecretStr = SecretStr("")
    price_list_mail_sender: str = ""
    price_list_mail_warehouse_code: str = "Sankt-Peterburg_CS"
    price_list_url: str = ""
    price_list_refresh_minutes: int = 30  # как часто проверять, не обновился ли файл
    price_list_warehouse: str = "Санкт-Петербург ЦС"  # отображаемое имя склада из прайса
    price_list_request_timeout: float = 120.0  # таймаут скачивания, секунд

    site_name: str = "Das-Auto-Parts"
    site_city: str = "Санкт-Петербург, склад Шушары"
    site_phone: str = "+7 (993) 961-25-08"
    timezone: str = "Europe/Moscow"  # в каком поясе показывать даты и сроки

    @model_validator(mode="after")
    def validate_v01(self):
        if self.v01_enabled:
            if self.price_provider != "autoeuro":
                raise ValueError("V01 подключается только вместе с Автоевро")
            if not self.v01_login.strip() or not re.fullmatch(
                r"[0-9a-fA-F]{32}", self.v01_password_md5.get_secret_value()
            ):
                raise ValueError("Для М-Партс нужны V01_LOGIN и V01_PASSWORD_MD5")
        return self

    @field_validator("db_pool_recycle_seconds")
    @classmethod
    def validate_db_pool_recycle_seconds(cls, seconds: int) -> int:
        if seconds != -1 and seconds < 1:
            raise ValueError("DB_POOL_RECYCLE_SECONDS должен быть -1 или положительным")
        return seconds

    @property
    def site_phone_href(self) -> str:
        return "tel:" + self.site_phone.translate(str.maketrans("", "", " ()-"))

    def tbank_can_issue_receipt(self, order_status: str) -> bool:
        if not self.tbank_live_enabled or self.tbank_receipt_mode != "tbank":
            return True
        return receipt_allows_status(self.tbank_receipt_payment_method, order_status)

    @model_validator(mode="after")
    def acquiring_safety(self):
        if self.app_env == "production" and "demo" in self.tbank_terminal_key.lower():
            raise ValueError("Ключ DEMO-терминала запрещён в production")
        if self.tbank_demo_enabled and self.tbank_live_enabled:
            raise ValueError("Одновременно включены тестовый и боевой эквайринг")
        if self.tbank_demo_enabled:
            if self.app_env != "local" or self.supplier_orders_enabled:
                raise ValueError(
                    "Эквайринг DEMO требует APP_ENV=local и SUPPLIER_ORDERS_ENABLED=false"
                )
            if (
                not re.fullmatch(r"[A-Za-z0-9_-]{1,60}DEMO", self.tbank_terminal_key)
                or not self.tbank_password.get_secret_value().strip()
            ):
                raise ValueError("Для эквайринга нужны ключ тестового терминала DEMO и пароль")
            if not _integration_url(self.tbank_public_origin, origin=True, allow_loopback=True):
                raise ValueError(
                    "TBANK_PUBLIC_ORIGIN должен быть HTTPS origin или адресом localhost"
                )
            if self.tbank_notification_url and not _integration_url(
                self.tbank_notification_url, origin=False
            ):
                raise ValueError("TBANK_NOTIFICATION_URL должен вести на внешний HTTPS обработчик")
        if self.tbank_live_enabled:
            if self.app_env != "production":
                raise ValueError("Боевой эквайринг требует APP_ENV=production")
            if (
                not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.tbank_terminal_key)
                or not self.tbank_password.get_secret_value().strip()
            ):
                raise ValueError("Для боевого эквайринга нужны ключ рабочего терминала и пароль")
            origin = self.tbank_public_origin.rstrip("/")
            if not _integration_url(self.tbank_public_origin, origin=True):
                raise ValueError("TBANK_PUBLIC_ORIGIN должен быть публичным HTTPS origin магазина")
            host = urlsplit(origin).hostname
            if not any(
                host == allowed or (allowed.startswith("*.") and host.endswith(allowed[1:]))
                for allowed in self.allowed_hosts
            ):
                raise ValueError("Хост TBANK_PUBLIC_ORIGIN должен входить в ALLOWED_HOSTS")
            if (
                self.tbank_notification_url != f"{origin}/payments/tbank/notification"
                or not _integration_url(self.tbank_notification_url, origin=False)
            ):
                raise ValueError(
                    "TBANK_NOTIFICATION_URL должен вести на обработчик магазина по HTTPS"
                )
            fiscal = (
                self.tbank_receipt_ffd,
                self.tbank_receipt_taxation,
                self.tbank_receipt_tax,
                self.tbank_receipt_payment_method,
            )
            if self.tbank_receipt_mode == "tbank" and not all(fiscal):
                raise ValueError("Укажите ФФД, СНО, НДС и способ расчёта для каждого чека")
            if self.tbank_receipt_mode == "external" and any(fiscal):
                raise ValueError(
                    "Параметры чеков банка применимы только для TBANK_RECEIPT_MODE=tbank"
                )
            if not self.tbank_receipt_mode:
                raise ValueError("Укажите способ фискализации TBANK_RECEIPT_MODE")
        return self

    @model_validator(mode="after")
    def password_reset_configuration(self):
        if not self.password_reset_enabled:
            return self
        if not (
            self.password_reset_smtp_host.strip()
            and self.password_reset_smtp_user.strip()
            and self.password_reset_smtp_password.get_secret_value().strip()
            and is_single_mailbox(self.password_reset_from_email)
        ):
            raise ValueError(
                "Для восстановления пароля укажите SMTP-сервер, логин, пароль и email отправителя"
            )
        if not _integration_url(
            self.password_reset_public_origin, origin=True, allow_loopback=self.app_env == "local"
        ):
            raise ValueError(
                "PASSWORD_RESET_PUBLIC_ORIGIN должен быть HTTPS origin магазина или локальным адресом в APP_ENV=local"
            )
        if self.app_env == "production":
            host = urlsplit(self.password_reset_public_origin).hostname
            if not any(
                host == allowed or (allowed.startswith("*.") and host.endswith(allowed[1:]))
                for allowed in self.allowed_hosts
            ):
                raise ValueError("Хост PASSWORD_RESET_PUBLIC_ORIGIN должен входить в ALLOWED_HOSTS")
        return self

    @model_validator(mode="after")
    def telegram_configuration(self):
        if self.telegram_order_notifications_enabled:
            if not re.fullmatch(
                r"[1-9][0-9]*:[A-Za-z0-9_-]+", self.telegram_bot_token.get_secret_value()
            ):
                raise ValueError("Для уведомлений требуется TELEGRAM_BOT_TOKEN от BotFather")
            if not re.fullmatch(r"-[1-9][0-9]{0,15}", self.telegram_chat_id):
                raise ValueError("TELEGRAM_CHAT_ID должен быть отрицательным числовым ID группы")
            if not _integration_url(self.telegram_public_origin, origin=True):
                raise ValueError("TELEGRAM_PUBLIC_ORIGIN должен быть публичным HTTPS origin сайта")
        return self

    @model_validator(mode="after")
    def production_safety(self):
        if self.app_env == "production":
            if self.debug or not self.session_https_only:
                raise ValueError("Production требует DEBUG=false и SESSION_HTTPS_ONLY=true")
            if len(self.secret_key) < 32 or self.secret_key == "change-me-in-production":
                raise ValueError("Production требует отдельный SECRET_KEY длиной от 32 символов")
            if not self.allowed_hosts or "*" in self.allowed_hosts:
                raise ValueError("Production требует явный ALLOWED_HOSTS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
