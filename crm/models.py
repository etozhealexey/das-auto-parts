"""Таблицы CRM; существующие клиенты/заказы/оплаты остаются общими с магазином."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class Party(Base):
    __tablename__ = "crm_parties"
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="customer")
    address: Mapped[str] = mapped_column(Text, default="")
    kpp: Mapped[str] = mapped_column(String(9), default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    note: Mapped[str] = mapped_column(Text, default="")


class Product(Base):
    __tablename__ = "crm_products"
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    __table_args__ = (
        UniqueConstraint("code_key", "brand_key", name="uq_crm_product"),
        CheckConstraint("price >= 0 AND cost >= 0", name="ck_crm_product_prices"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(100))
    code_key: Mapped[str] = mapped_column(String(100), index=True)
    brand: Mapped[str] = mapped_column(String(150), default="")
    brand_key: Mapped[str] = mapped_column(String(150), default="")
    name: Mapped[str] = mapped_column(String(300))
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    cost: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class OrderMeta(Base):
    __tablename__ = "crm_order_meta"
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    color: Mapped[str] = mapped_column(String(7), default="")
    discount: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=0)
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    __table_args__ = (CheckConstraint("discount >= 0 AND discount <= 100", name="ck_crm_discount"),)


class Warehouse(Base):
    __tablename__ = "crm_warehouses"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150), unique=True)


class OrderLineMeta(Base):
    __tablename__ = "crm_order_lines"
    item_id: Mapped[int] = mapped_column(
        ForeignKey("order_items.id", ondelete="CASCADE"), primary_key=True
    )
    product_id: Mapped[int] = mapped_column(ForeignKey("crm_products.id"))
    warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("crm_warehouses.id"))
    cost_receipt_movement_id: Mapped[int | None] = mapped_column(
        ForeignKey("crm_stock_movements.id", name="fk_crm_line_cost_receipt")
    )
    base_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    issued: Mapped[bool] = mapped_column(Boolean, default=False)


class Stock(Base):
    __tablename__ = "crm_stock"
    __table_args__ = (CheckConstraint("qty >= 0 AND value >= 0", name="ck_crm_stock_nonnegative"),)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("crm_warehouses.id"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("crm_products.id"), primary_key=True)
    qty: Mapped[int] = mapped_column(Integer, default=0)
    value: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0)
    # NULL — уже списывали по смешанной средней, отделить неоценённые единицы нельзя.
    unpriced_qty: Mapped[int | None] = mapped_column(Integer)
    # Часть суммы, вернувшаяся с неоценёнными смешанными отгрузками, для точного сторно.
    unpriced_value: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0, server_default="0")


class StockDocument(Base):
    __tablename__ = "crm_stock_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("crm_warehouses.id"))
    party_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    reference: Mapped[str] = mapped_column(String(150), default="")
    correction_of: Mapped[int | None] = mapped_column(
        ForeignKey("crm_stock_documents.id"), index=True
    )
    invoice: Mapped[str] = mapped_column(String(150), default="")
    comment: Mapped[str] = mapped_column(Text, default="")
    actor_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class StockMovement(Base):
    __tablename__ = "crm_stock_movements"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("crm_stock_documents.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("crm_products.id"), index=True)
    qty: Mapped[int] = mapped_column(Integer)
    value: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    supplier_amount: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    cost_known: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    __table_args__ = (CheckConstraint("qty <> 0", name="ck_crm_movement_qty"),)


class CashAccount(Base):
    __tablename__ = "crm_cash_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    balance: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0)
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_crm_cash_balance"),)


class CashEntry(Base):
    __tablename__ = "crm_cash_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    account_id: Mapped[int] = mapped_column(ForeignKey("crm_cash_accounts.id"))
    target_id: Mapped[int | None] = mapped_column(ForeignKey("crm_cash_accounts.id"))
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), index=True)
    payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id"), unique=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    article: Mapped[str] = mapped_column(String(150))
    reference: Mapped[str] = mapped_column(String(150))
    comment: Mapped[str] = mapped_column(String(500), default="")
    reversal_of: Mapped[int | None] = mapped_column(ForeignKey("crm_cash_entries.id"), unique=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    __table_args__ = (CheckConstraint("amount > 0", name="ck_crm_cash_amount"),)


class Operation(Base):
    __tablename__ = "crm_operations"
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    action: Mapped[str] = mapped_column(String(100))
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Audit(Base):
    __tablename__ = "crm_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    action: Mapped[str] = mapped_column(String(100))
    entity: Mapped[str] = mapped_column(String(100))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Organization(Base):
    __tablename__ = "crm_organization"
    id: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)


class PrintDocument(Base):
    __tablename__ = "crm_print_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    snapshot: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReturnCredit(Base):
    """Одна фактически принятая позиция заявки или её полное сторно."""

    __tablename__ = "crm_return_credits"
    __table_args__ = (
        CheckConstraint(
            "(reversal_of IS NULL AND qty > 0) OR (reversal_of IS NOT NULL AND qty < 0)",
            name="ck_crm_credit_qty",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    return_line_id: Mapped[int] = mapped_column(ForeignKey("return_lines.id"), index=True)
    qty: Mapped[int] = mapped_column(Integer)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    stock_basis: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    stock_document_id: Mapped[int | None] = mapped_column(ForeignKey("crm_stock_documents.id"))
    reversal_of: Mapped[int | None] = mapped_column(
        ForeignKey("crm_return_credits.id"), unique=True
    )
    actor_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    reason: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
