"""Модели данных. Один модуль, пока их немного; при росте разнесём по пакету."""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    column,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import get_settings
from app.db import Base


class Brand(Base):
    """Марка автомобиля для каталогов."""

    __tablename__ = "brands"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    is_popular: Mapped[bool] = mapped_column(Boolean, default=False)
    sort: Mapped[int] = mapped_column(Integer, default=0)


class Category(Base):
    """Сопутствующая категория товаров на главной."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    icon: Mapped[str] = mapped_column(String(50), default="box")
    accent: Mapped[str] = mapped_column(String(20), default="steel")  # steel | orange | green
    sort: Mapped[int] = mapped_column(Integer, default=0)


class NewsItem(Base):
    __tablename__ = "news"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    highlight: Mapped[str | None] = mapped_column(String(100))  # слово, выделяемое оранжевым
    body: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Promo(Base):
    """Акция. kind=card — тёмная карточка справа от марок, kind=slide — слайд карусели."""

    __tablename__ = "promos"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="slide")
    kicker: Mapped[str | None] = mapped_column(String(150))
    title: Mapped[str] = mapped_column(String(300))
    text: Mapped[str | None] = mapped_column(Text)
    cta_text: Mapped[str | None] = mapped_column(String(100))
    cta_url: Mapped[str | None] = mapped_column(String(300))
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sort: Mapped[int] = mapped_column(Integer, default=0)


class Customer(Base):
    """Клиент платформы (юрлицо: СТО или магазин)."""

    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))  # название компании
    initials: Mapped[str] = mapped_column(String(4))
    email: Mapped[str | None] = mapped_column(String(200), unique=True)
    password_hash: Mapped[str | None] = mapped_column(String(300))
    reset_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    reset_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    inn: Mapped[str | None] = mapped_column(String(12))
    contact_name: Mapped[str | None] = mapped_column(String(150))
    phone: Mapped[str | None] = mapped_column(String(50))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    is_manager: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    manager_name: Mapped[str | None] = mapped_column(String(100))
    manager_phone: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    vehicles: Mapped[list["Vehicle"]] = relationship(back_populates="customer")
    estimates: Mapped[list["Estimate"]] = relationship(back_populates="customer")
    orders: Mapped[list["Order"]] = relationship(back_populates="customer")
    cart_items: Mapped[list["CartItem"]] = relationship(
        back_populates="customer",
        primaryjoin="and_(Customer.id == CartItem.customer_id, CartItem.merged_into_id.is_(None))",
    )


class CustomerArticles(Base):
    __tablename__ = "customer_articles"

    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), primary_key=True
    )
    favorites: Mapped[list[str]] = mapped_column(JSON, default=list)
    recent: Mapped[list[str]] = mapped_column(JSON, default=list)


class CustomerSession(Base):
    __tablename__ = "customer_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Vehicle(Base):
    """Автомобиль в гараже клиента."""

    __tablename__ = "vehicles"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"))
    brand: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(100))
    year: Mapped[int | None] = mapped_column(Integer)
    vin: Mapped[str | None] = mapped_column(String(17))
    plate: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    customer: Mapped[Customer] = relationship(back_populates="vehicles")


class Estimate(Base):
    """Смета / заказ-наряд."""

    __tablename__ = "estimates"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"))
    vehicle_id: Mapped[int | None] = mapped_column(ForeignKey("vehicles.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(30), default="open")  # open | confirmed | closed
    total: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    customer: Mapped[Customer] = relationship(back_populates="estimates")
    vehicle: Mapped[Vehicle | None] = relationship()


class PaymentMethod(StrEnum):
    ONLINE_CARD = "online_card"
    CASH_ON_DELIVERY = "cash_on_delivery"

    @property
    def label(self) -> str:
        return {
            PaymentMethod.ONLINE_CARD: "Онлайн картой",
            PaymentMethod.CASH_ON_DELIVERY: "Наличными при получении",
        }[self]


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"))
    number: Mapped[str] = mapped_column(String(30), unique=True)
    status: Mapped[str] = mapped_column(
        String(30), default="new"
    )  # new | confirmed | shipped | done | cancelled
    total: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    # NULL — заказ без явного выбора покупателя (в том числе до миграции и из CRM).
    payment_method: Mapped[PaymentMethod | None] = mapped_column(
        Enum(
            PaymentMethod,
            values_callable=lambda methods: [method.value for method in methods],
            native_enum=False,
            create_constraint=True,
            name="ck_orders_payment_method",
            length=20,
        )
    )
    delivery_method: Mapped[str] = mapped_column(
        String(20), default="delivery", server_default="delivery"
    )
    address: Mapped[str | None] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(String(150))
    phone: Mapped[str | None] = mapped_column(String(50))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    receipt_consent_text: Mapped[str | None] = mapped_column(Text)
    receipt_consent_version: Mapped[str | None] = mapped_column(String(32))
    receipt_consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tbank_demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    # Передача заказа поставщику (autoeuro) от имени нашего аккаунта
    supplier: Mapped[str | None] = mapped_column(String(30))
    supplier_status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending"
    )  # pending | sent | failed | disabled
    supplier_order_id: Mapped[str | None] = mapped_column(String(50))
    supplier_message: Mapped[str | None] = mapped_column(Text)
    supplier_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    supplier_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    customer: Mapped[Customer] = relationship(back_populates="orders")
    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderItem.id"
    )

    @property
    def payment_method_label(self) -> str | None:
        return PaymentMethod(self.payment_method).label if self.payment_method is not None else None


class TelegramOrderNotification(Base):
    """Снимок нового заказа для менеджеров и состояние доставки сообщения."""

    __tablename__ = "telegram_order_notifications"
    __table_args__ = (
        Index(
            "ix_telegram_order_notifications_due",
            "next_attempt_at",
            "order_id",
            postgresql_where=column("next_attempt_at").is_not(None),
            sqlite_where=column("next_attempt_at").is_not(None),
        ),
    )

    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True
    )
    number: Mapped[str] = mapped_column(String(30))
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    quantity: Mapped[int] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AcquiringAttempt:
    """Снимок запроса Init и проверенные сведения банка."""

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    bank_order_id: Mapped[str] = mapped_column(String(32), unique=True)
    terminal_digest: Mapped[str] = mapped_column(String(64))
    init_not_created: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    amount: Mapped[int] = mapped_column(BigInteger)  # Копейки, зафиксированные до вызова Init.
    payment_id: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str | None] = mapped_column(String(24))
    payment_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PaymentAttempt(AcquiringAttempt, Base):
    """Попытка DEMO-оплаты одного заказа. Статус присваивает банк."""

    __tablename__ = "tbank_demo_attempts"
    __table_args__ = (
        UniqueConstraint("terminal_digest", "payment_id", name="uq_tbank_demo_terminal_payment"),
        CheckConstraint("amount > 0", name="ck_tbank_demo_amount"),
    )


class LivePaymentAttempt(AcquiringAttempt, Base):
    """Попытка рабочего терминала и атомарно проведённая оплата."""

    __tablename__ = "tbank_live_attempts"
    __table_args__ = (
        UniqueConstraint("terminal_digest", "payment_id", name="uq_tbank_live_terminal_payment"),
        CheckConstraint("amount > 0", name="ck_tbank_live_amount"),
    )
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    receipt_method: Mapped[str | None] = mapped_column(String(20))
    receipt_consent_text: Mapped[str | None] = mapped_column(Text)
    booked_payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id"), unique=True)


class OrderItem(Base):
    """Позиция заказа. Цены фиксируются на момент оформления."""

    __tablename__ = "order_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(30))
    offer_key: Mapped[str | None] = mapped_column(Text)
    brand: Mapped[str] = mapped_column(String(150))
    code: Mapped[str] = mapped_column(String(100))
    name: Mapped[str | None] = mapped_column(String(300))
    supplier: Mapped[str | None] = mapped_column(String(150))
    supplier_price: Mapped[float] = mapped_column(Numeric(12, 2))
    price: Mapped[float] = mapped_column(Numeric(12, 2))
    qty: Mapped[int] = mapped_column(Integer, default=1)
    delivery_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_time_max: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(back_populates="items")

    @property
    def total(self) -> Decimal:
        return Decimal(str(self.price)) * self.qty


def cart_offer_digest(context) -> str:
    key = context.get_current_parameters()["offer_key"]
    return hashlib.sha256(key.encode()).hexdigest()


class CartItem(Base):
    """Корзина. До входа привязана к cart_token из cookie-сессии, после входа — к клиенту."""

    __tablename__ = "cart_items"
    __table_args__ = (
        Index("uq_cart_customer_offer", "customer_id", "provider", "offer_digest", unique=True,
              postgresql_where=column("merged_into_id").is_(None),
              sqlite_where=column("merged_into_id").is_(None)),
        Index("uq_cart_guest_offer", "cart_token", "provider", "offer_digest", unique=True,
              postgresql_where=column("merged_into_id").is_(None) & column("customer_id").is_(None),
              sqlite_where=column("merged_into_id").is_(None) & column("customer_id").is_(None)),

    )

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), index=True
    )
    cart_token: Mapped[str | None] = mapped_column(String(64), index=True)
    provider: Mapped[str] = mapped_column(String(30))
    offer_key: Mapped[str] = mapped_column(Text)
    # Preserve the original rows and quantities when consolidating legacy duplicate carts.
    merged_into_id: Mapped[int | None] = mapped_column(Integer)
    before_merge_qty: Mapped[int | None] = mapped_column(Integer)
    limits_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_amount: Mapped[int | None] = mapped_column(Integer)
    checked_packing: Mapped[int | None] = mapped_column(Integer)
    offer_digest: Mapped[str] = mapped_column(String(64), default=cart_offer_digest)
    brand: Mapped[str] = mapped_column(String(150))
    code: Mapped[str] = mapped_column(String(100))
    name: Mapped[str | None] = mapped_column(String(300))
    supplier: Mapped[str | None] = mapped_column(String(150))
    is_stock: Mapped[bool] = mapped_column(Boolean, default=False)
    supplier_price: Mapped[float] = mapped_column(Numeric(12, 2))
    price: Mapped[float] = mapped_column(Numeric(12, 2))
    qty: Mapped[int] = mapped_column(Integer, default=1)
    delivery_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_time_max: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    customer: Mapped[Customer | None] = relationship(back_populates="cart_items")

    @property
    def total(self) -> Decimal:
        return Decimal(str(self.price)) * self.qty


class PriceOffer(Base):
    """Кэш предложений внешнего поставщика по паре бренд + артикул.

    Хранятся исходные значения поставщика (цена и сроки без наценки); наценка и сдвиг
    сроков применяются при выдаче (см. services.pricing.policy).
    """

    __tablename__ = "price_offers"
    __table_args__ = (
        Index("ix_price_offers_generation", "provider", "query_code", "fetched_at"),
        Index(
            "ix_price_offers_cart_lookup",
            "provider",
            func.md5(column("offer_key")),  # Компактный индекс длинных ключей.
            column("fetched_at").desc(),
            column("id").desc(),
        ).ddl_if(dialect="postgresql"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(30), index=True)
    query_code: Mapped[str] = mapped_column(
        String(100), index=True
    )  # нормализованный артикул запроса
    brand: Mapped[str] = mapped_column(String(150))
    code: Mapped[str] = mapped_column(String(100))
    name: Mapped[str | None] = mapped_column(String(300))
    price: Mapped[float] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(10), default="RUB")
    amount: Mapped[int] = mapped_column(Integer, default=0)
    is_stock: Mapped[bool] = mapped_column(Boolean, default=False)
    cross_type: Mapped[int | None] = mapped_column(
        Integer
    )  # NULL — искомый товар, иначе тип аналога
    delivery_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_time_max: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    order_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejects: Mapped[float | None] = mapped_column(Numeric(5, 2))
    supplier: Mapped[str | None] = mapped_column(
        String(150)
    )  # кто поставляет: склад АЕ, партнёр, дилер
    warehouse: Mapped[str | None] = mapped_column(String(150))
    is_dealer: Mapped[bool] = mapped_column(Boolean, default=False)
    packing: Mapped[int] = mapped_column(Integer, default=0)
    unit: Mapped[str | None] = mapped_column(String(20))
    offer_key: Mapped[str | None] = mapped_column(Text)  # у autoeuro ключ длиннее 200 символов
    raw: Mapped[dict | None] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PriceListImport(Base):
    """Запуск импорта прайс-листа склада поставщика: источник, счётчики, статус."""

    __tablename__ = "price_list_imports"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="running")  # running | done | skipped | failed
    source: Mapped[str] = mapped_column(String(300))  # идентификатор источника либо имя локального файла
    etag: Mapped[str | None] = mapped_column(String(120))
    last_modified: Mapped[str | None] = mapped_column(String(80))
    file_name: Mapped[str | None] = mapped_column(String(200))
    warehouse: Mapped[str] = mapped_column(String(100))
    rows_total: Mapped[int] = mapped_column(Integer, default=0)
    rows_imported: Mapped[int] = mapped_column(Integer, default=0)
    rows_skipped: Mapped[int] = mapped_column(Integer, default=0)
    brands_count: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text)

    @property
    def loaded_at(self) -> datetime | None:
        value = self.finished_at or self.started_at
        return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value

    @property
    def source_updated_at(self) -> datetime | None:
        if self.last_modified:
            try:
                value = parsedate_to_datetime(self.last_modified)
                return value.replace(tzinfo=UTC) if value.tzinfo is None else value
            except (ValueError, TypeError, OverflowError):
                pass
        # В выгрузке autoeuro время формирования включено в имя CSV.
        match = re.search(r"_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.csv$", self.file_name or "")
        if match:
            try:
                return datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S").replace(
                    tzinfo=ZoneInfo(get_settings().timezone)
                )
            except ValueError:
                pass
        return None

    @property
    def is_stale(self) -> bool:
        stamp = self.source_updated_at or self.loaded_at
        return stamp is None or datetime.now(UTC) - stamp > timedelta(days=1)


class PriceListItem(Base):
    """Позиция прайс-листа склада поставщика.

    Цена закупочная (как в файле); наценка применяется при показе через PricePolicy.
    Категория — slug из services.pricelist.categories, выводится из названия при импорте.
    """

    __tablename__ = "price_list_items"
    __table_args__ = (
        UniqueConstraint("provider", "warehouse", "item_key", name="uq_price_list_items_key"),
        Index("ix_price_list_items_brand_category", "brand_slug", "category"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(20), default="autoeuro")
    warehouse: Mapped[str] = mapped_column(String(100))
    item_key: Mapped[str] = mapped_column(String(80))  # КаталожныйНомер «Бренд^Артикул» как есть
    brand: Mapped[str] = mapped_column(String(100))
    brand_slug: Mapped[str] = mapped_column(String(100), index=True)
    code: Mapped[str] = mapped_column(String(60))
    code_norm: Mapped[str] = mapped_column(String(60), index=True)
    oem_code: Mapped[str | None] = mapped_column(String(60))
    oem_code_norm: Mapped[str | None] = mapped_column(String(60), index=True)
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(50), index=True)
    supplier_price: Mapped[float] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(8), default="RUB")
    unit: Mapped[str] = mapped_column(String(20))
    qty: Mapped[int] = mapped_column(Integer)
    min_pack: Mapped[int] = mapped_column(Integer, default=1)
    gtin: Mapped[str | None] = mapped_column(String(20))
    tnved: Mapped[str | None] = mapped_column(String(20))
    okpd2: Mapped[str | None] = mapped_column(String(20))
    certificate: Mapped[str | None] = mapped_column(String(120))
    certificate_url: Mapped[str | None] = mapped_column(String(200))
    import_id: Mapped[int | None] = mapped_column(
        ForeignKey("price_list_imports.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EstimateLine(Base):
    __tablename__ = "estimate_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    estimate_id: Mapped[int] = mapped_column(ForeignKey("estimates.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="part")
    name: Mapped[str] = mapped_column(String(300))
    code: Mapped[str | None] = mapped_column(String(100))
    qty: Mapped[int] = mapped_column(Integer)
    price: Mapped[float] = mapped_column(Numeric(12, 2))

    @property
    def total(self) -> Decimal:
        return Decimal(str(self.price)) * self.qty


class Payment(Base):
    """Клиентский платёж. У автоматической банковской проводки manager_id пуст."""

    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("customer_id", "reference", name="uq_payment_reference"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    manager_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"))
    amount: Mapped[float] = mapped_column(Numeric(12, 2))
    reference: Mapped[str] = mapped_column(String(150))
    comment: Mapped[str | None] = mapped_column(String(500))
    reversal_of: Mapped[int | None] = mapped_column(ForeignKey("payments.id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReturnRequest(Base):
    """Заявка клиента; не выполняет возврат денег или заказ поставщику."""

    __tablename__ = "return_requests"
    __table_args__ = (
        CheckConstraint("status IN ('new', 'in_review', 'approved', 'rejected')", name="ck_return_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    request_key: Mapped[str] = mapped_column(String(32), unique=True)
    reason: Mapped[str] = mapped_column(String(1000))
    comment: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="new", server_default="new")
    manager_comment: Mapped[str | None] = mapped_column(Text)
    manager_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    order: Mapped[Order] = relationship()
    customer: Mapped[Customer] = relationship(foreign_keys=[customer_id])
    lines: Mapped[list["ReturnLine"]] = relationship(
        cascade="all, delete-orphan", order_by="ReturnLine.id"
    )


class ReturnLine(Base):
    __tablename__ = "return_lines"
    __table_args__ = (
        UniqueConstraint("return_id", "order_item_id", name="uq_return_line_item"),
        CheckConstraint("qty > 0", name="ck_return_line_qty"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    return_id: Mapped[int] = mapped_column(ForeignKey("return_requests.id", ondelete="CASCADE"), index=True)
    order_item_id: Mapped[int] = mapped_column(ForeignKey("order_items.id"), index=True)
    qty: Mapped[int] = mapped_column(Integer)

    item: Mapped[OrderItem] = relationship()
