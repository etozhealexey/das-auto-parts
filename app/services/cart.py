"""Корзина и оформление заказа."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import (
    CartItem,
    Customer,
    Order,
    OrderItem,
    PaymentMethod,
    PriceOffer,
    TelegramOrderNotification,
)
from app.receipt_consent import (
    CHECKOUT_RECEIPT_VERSION,
    RECEIPT_CONSENT_TEXT,
    offers_single_receipt,
)
from app.services.pricing.base import PriceProviderError, normalize_code
from app.services.pricing.policy import PricePolicy
from app.services.pricing.service import PricingService, latest_generation, utc_timestamp
from app.services.supplier_orders import DISABLED_MESSAGE

MAX_QTY = 999


class CartError(Exception):
    pass


class CheckoutReview(CartError):
    def __init__(self, messages: list[str], *, unavailable: bool = False, alternatives=None):
        super().__init__("Проверьте изменения перед оформлением")
        self.messages = messages
        self.unavailable = unavailable
        self.alternatives = alternatives or []


def _delivery_day(value):
    if value is None:
        return None
    # SQLite теряет tzinfo; PostgreSQL сохраняет абсолютное время.
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(
        ZoneInfo(get_settings().timezone)
    ).date()


def delivery_range(item) -> str:
    first = _delivery_day(item.delivery_time)
    last = _delivery_day(item.delivery_time_max)
    dates = dict.fromkeys(day.strftime("%d.%m.%Y") for day in (first, last) if day)
    return " – ".join(dates) or "уточняется"


def cart_version(items: list[CartItem]) -> str:
    rows = [
        [i.id, i.customer_id, i.provider, i.offer_key, i.brand, i.code,
         i.qty, str(Decimal(str(i.price)).quantize(Decimal("0.01"))), delivery_range(i)]
        for i in sorted(items, key=lambda item: item.id)
    ]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()


async def recheck_items(items: list[CartItem], pricing: PricingService) -> list[str]:
    """Только свежие предложения; не подменять исчезнувший ключ другим складом."""
    totals = Counter()
    for item in items:
        totals[item.provider, item.offer_key] += item.qty
    found = {}
    messages = []
    updates = []
    alternatives = {}
    for item in items:
        label = f"{item.brand} {item.code}"
        if item.provider != pricing.provider.name:
            messages.append(f"{label}: источник предложения изменился. Выберите товар заново.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        key = (item.brand.upper(), normalize_code(item.code))
        if key not in found:
            try:
                found[key] = await pricing.provider.search_items(
                    item.brand, item.code, with_crosses=False
                )
            except PriceProviderError as exc:
                raise CheckoutReview([
                    ("Не удалось проверить цену и наличие у поставщика. "
                     "Корзина сохранена. Повторите подтверждение позже.")
                ], unavailable=True) from exc
        matches = [o for o in found[key] if o.offer_key == item.offer_key
                   and o.brand.upper() == item.brand.upper()
                   and normalize_code(o.code) == normalize_code(item.code)]
        if len(matches) != 1:
            messages.append(f"{label}: предложение больше недоступно. Выберите товар заново.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        raw = matches[0]
        if raw.currency != "RUB" or not Decimal(str(raw.price)).is_finite() or raw.price <= 0:
            messages.append(f"{label}: поставщик не подтвердил корректную цену.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        quantity = totals[item.provider, item.offer_key]
        available = max(0, min(raw.amount, MAX_QTY))
        if quantity > available:
            messages.append(f"{label}: доступно {available} шт., в корзине {quantity} шт. "
                            "Измените количество или удалите позицию в корзине.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        if raw.packing > 1 and quantity % raw.packing:
            messages.append(f"{label}: количество должно быть кратно {raw.packing}. "
                            "Измените количество в корзине.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        offer = pricing.policy.apply(raw)
        price = Decimal(str(offer.price))
        if price != item.price:
            messages.append(f"{label}: цена изменилась с {item.price:.2f} ₽ на {price:.2f} ₽ за шт.")
        if delivery_range(offer) != delivery_range(item):
            messages.append(f"{label}: новый срок поставки — {delivery_range(offer)}.")
        updates.append((item, offer, price))
    if alternatives:
        raise CheckoutReview(messages, alternatives=list(alternatives.values()))
    for item, offer, price in updates:
        item.price = price
        item.supplier_price = Decimal(str(offer.supplier_price))
        item.delivery_time = utc_timestamp(offer.delivery_time)
        item.delivery_time_max = utc_timestamp(offer.delivery_time_max)
    return messages


def checkout_payment_options() -> dict[str, str]:
    settings = get_settings()
    options: dict[str, str] = {}
    if settings.tbank_live_enabled and settings.tbank_accept_new_payments:
        options[PaymentMethod.ONLINE_CARD] = PaymentMethod.ONLINE_CARD.label
    options[PaymentMethod.CASH_ON_DELIVERY] = PaymentMethod.CASH_ON_DELIVERY.label
    if settings.tbank_demo_enabled:
        options["tbank_demo"] = "Тестовая оплата картой через Т-Банк"
    return options


def checkout_offers_single_receipt() -> bool:
    settings = get_settings()
    return settings.tbank_accept_new_payments and offers_single_receipt(settings)


@dataclass(frozen=True)
class CheckoutForm:
    delivery_method: str  # Для новых заказов только delivery
    contact_name: str
    phone: str
    address: str = ""
    comment: str = ""
    payment_method: str = "standard"
    accepted_receipt_terms: bool = False

    def validate(self) -> dict[str, str]:
        errors: dict[str, str] = {}
        if self.payment_method != "standard" and self.payment_method not in checkout_payment_options():
            errors["payment_method"] = "Выберите доступный способ оплаты"
        if self.delivery_method != "delivery":
            errors["delivery_method"] = "Доступна только доставка по адресу"
        if len(self.address.strip()) < 5:
            errors["address"] = "Укажите адрес доставки"
        if len(self.contact_name.strip()) < 2:
            errors["contact_name"] = "Укажите контактное лицо"
        if len("".join(ch for ch in self.phone if ch.isdigit())) < 10:
            errors["phone"] = "Укажите телефон"
        if len(self.contact_name.strip()) > 150:
            errors['contact_name'] = 'Контактное лицо — не более 150 символов'
        if len(self.phone.strip()) > 50:
            errors['phone'] = 'Телефон — не более 50 символов'
        return errors


def _owner_filter(customer: Customer | None, cart_token: str | None):
    if customer is not None:
        owner = CartItem.customer_id == customer.id
    else:
        owner = CartItem.customer_id.is_(None) & (CartItem.cart_token == cart_token)
    return owner & CartItem.merged_into_id.is_(None)


async def get_cart_items(
    session: AsyncSession, customer: Customer | None, cart_token: str | None
) -> list[CartItem]:
    if customer is None and not cart_token:
        return []
    return list(
        (await session.scalars(select(CartItem).where(_owner_filter(customer, cart_token)).order_by(CartItem.id))).all()
    )


async def cart_count(session: AsyncSession, customer: Customer | None, cart_token: str | None) -> int:
    if customer is None and not cart_token:
        return 0
    return int(
        await session.scalar(select(func.coalesce(func.sum(CartItem.qty), 0)).where(_owner_filter(customer, cart_token)))
        or 0
    )


def cart_total(items: list[CartItem]) -> Decimal:
    return sum((Decimal(str(i.price)) * i.qty for i in items), Decimal(0))


async def _lock_cart(session, customer, cart_token):
    """Lock the owner even when the cart has no rows. All mutations take this lock first."""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite has no row locks. Start a write transaction before reading the cart.
        await session.execute(update(CartItem).where(false()).values(qty=CartItem.qty))
        return
    if customer is not None:
        await session.execute(select(Customer.id).where(Customer.id == customer.id).with_for_update())
    if cart_token:
        key = int.from_bytes(hashlib.sha256(("guest-cart:" + cart_token).encode()).digest()[:8], signed=True)
        await session.execute(select(func.pg_advisory_xact_lock(key)))


async def add_to_cart(
    session: AsyncSession,
    *,
    customer: Customer | None,
    cart_token: str | None,
    provider: str,
    offer_key: str,
    qty: int,
    policy: PricePolicy,
) -> CartItem:
    """Положить предложение в корзину. Цена берётся из кэша предложений, а не от клиента."""
    if qty < 1 or qty > MAX_QTY:
        raise CartError("Количество должно быть от 1 до 999")
    if customer is None and not cart_token:
        raise CartError("Нет сессии корзины")
    await _lock_cart(session, customer, None if customer else cart_token)
    lookup = select(PriceOffer).where(
        PriceOffer.provider == provider, PriceOffer.offer_key == offer_key,
        PriceOffer.fetched_at == latest_generation(),
    )
    if session.get_bind().dialect.name == "postgresql":
        # Компактный индекс вместо сканирования всего кэша. Полный ключ выше
        # обязательно проверяется: совпадение хэша не означает совпадение предложения.
        lookup = lookup.where(func.md5(PriceOffer.offer_key) == func.md5(offer_key))
    row = await session.scalar(
        lookup.order_by(PriceOffer.fetched_at.desc(), PriceOffer.id.desc()).limit(1)
    )
    if row is None:
        raise CartError("Предложение устарело. Повторите поиск и добавьте товар заново")
    raw = PricingService._row_to_offer(row)
    if not raw.can_order or qty % max(1, raw.packing):
        raise CartError('Предложение недоступно для заказа в этом количестве')
    offer = policy.apply(raw)

    existing = await session.scalar(
        select(CartItem).where(
            _owner_filter(customer, cart_token), CartItem.provider == provider, CartItem.offer_key == offer_key
        ).with_for_update().execution_options(populate_existing=True)
    )
    if existing is not None:
        if existing.qty + qty > min(raw.amount, MAX_QTY):
            raise CartError('Недостаточно товара для выбранного количества')
        existing.qty += qty
        existing.price = Decimal(str(offer.price))
        existing.supplier_price = Decimal(str(offer.supplier_price))
        existing.delivery_time = utc_timestamp(offer.delivery_time)
        existing.delivery_time_max = utc_timestamp(offer.delivery_time_max)
        await session.commit()
        return existing

    if qty > raw.amount:
        raise CartError('Недостаточно товара для выбранного количества')
    item = CartItem(
        customer_id=customer.id if customer else None,
        cart_token=None if customer else cart_token,
        provider=provider,
        offer_key=offer_key,
        brand=offer.brand,
        code=offer.code,
        name=offer.name,
        supplier=offer.supplier,
        is_stock=offer.is_stock,
        supplier_price=Decimal(str(offer.supplier_price)),
        price=Decimal(str(offer.price)),
        qty=qty,
        delivery_time=utc_timestamp(offer.delivery_time),
        delivery_time_max=utc_timestamp(offer.delivery_time_max),
    )
    session.add(item)
    await session.commit()
    return item


async def set_qty(
    session: AsyncSession, customer: Customer | None, cart_token: str | None, item_id: int, qty: int
) -> None:
    if customer is None and not cart_token:
        raise CartError("Позиция не найдена")
    await _lock_cart(session, customer, None if customer else cart_token)
    item = await session.scalar(
        select(CartItem).where(CartItem.id == item_id, _owner_filter(customer, cart_token))
        .with_for_update()
    )
    if item is None:
        raise CartError("Позиция не найдена")
    if qty <= 0:
        await session.delete(item)
    else:
        item.qty = min(qty, MAX_QTY)
    await session.commit()


async def remove_item(
    session: AsyncSession, customer: Customer | None, cart_token: str | None, item_id: int
) -> None:
    await set_qty(session, customer, cart_token, item_id, 0)


async def merge_cart_on_login(session: AsyncSession, customer: Customer, cart_token: str | None) -> None:
    """После входа анонимная корзина переезжает к клиенту; одинаковые предложения складываются."""
    if not cart_token:
        return
    await _lock_cart(session, customer, cart_token)
    anon_items = list(
        (await session.scalars(select(CartItem).where(_owner_filter(None, cart_token)))).all()
    )
    if not anon_items:
        return
    own = {
        (i.provider, i.offer_key): i
        for i in (await session.scalars(select(CartItem).where(_owner_filter(customer, None)))).all()
    }
    for item in anon_items:
        twin = own.get((item.provider, item.offer_key))
        if twin is not None:
            twin.qty = min(twin.qty + item.qty, MAX_QTY)
            await session.delete(item)
        else:
            item.customer_id = customer.id
            item.cart_token = None
    # Корзина фиксируется вместе с новой сессией в login_customer.


async def checkout(
    session: AsyncSession, customer: Customer, form: CheckoutForm, pricing: PricingService, *, confirmed_version: str
) -> Order:
    """Создать заказ из корзины клиента и очистить корзину."""
    await _lock_cart(session, customer, None)
    items = list((await session.scalars(
        select(CartItem).where(_owner_filter(customer, None))
        .order_by(CartItem.id).with_for_update().execution_options(populate_existing=True)
    )).all())
    if not items:
        raise CartError("Корзина пуста")
    if cart_version(items) != confirmed_version:
        raise CheckoutReview(['Корзина изменилась. Проверьте актуальный состав, цены и сроки.'])
    messages = await recheck_items(items, pricing)
    if messages:
        # Новые условия сохраняются, но заказ требует отдельного подтверждения.
        await session.commit()
        raise CheckoutReview(messages)
    tbank_demo = form.payment_method == "tbank_demo"
    send_to_supplier = get_settings().supplier_orders_enabled and not tbank_demo
    disabled_message = "Тестовый заказ Т-Банка" if tbank_demo else DISABLED_MESSAGE
    order = Order(
        customer_id=customer.id,
        number=f"TMP-{uuid4().hex[:24]}",
        status="new",
        supplier_status="queued" if send_to_supplier else "disabled",
        supplier_message=None if send_to_supplier else disabled_message,
        tbank_demo=tbank_demo,
        payment_method=(
            None if form.payment_method in ("standard", "tbank_demo") else PaymentMethod(form.payment_method)
        ),
        total=cart_total(items),
        delivery_method=form.delivery_method,
        address=form.address.strip() or None,
        contact_name=form.contact_name.strip(),
        phone=form.phone.strip(),
        comment=form.comment.strip() or None,
    )
    if (
        form.accepted_receipt_terms
        and form.payment_method in ("standard", PaymentMethod.ONLINE_CARD)
        and checkout_offers_single_receipt()
    ):
        order.receipt_consent_version = CHECKOUT_RECEIPT_VERSION
        order.receipt_consent_text = RECEIPT_CONSENT_TEXT
        order.receipt_consented_at = func.now()
    for i in items:
        order.items.append(
            OrderItem(
                provider=i.provider,
                offer_key=i.offer_key,
                brand=i.brand,
                code=i.code,
                name=i.name,
                supplier=i.supplier,
                supplier_price=i.supplier_price,
                price=i.price,
                qty=i.qty,
                delivery_time=i.delivery_time,
                delivery_time_max=i.delivery_time_max,
            )
        )
        await session.delete(i)
    session.add(order)
    await session.flush()
    order.number = f"DAP-{10000 + order.id}"
    if get_settings().telegram_order_notifications_enabled and not tbank_demo:
        session.add(
            TelegramOrderNotification(
                order_id=order.id,
                number=order.number,
                total=order.total,
                quantity=sum(i.qty for i in items),
            )
        )
    await session.commit()
    await session.refresh(order)
    return order


async def attach_manager_defaults(session: AsyncSession, customer: Customer) -> None:
    """Новому клиенту назначается менеджер по умолчанию (пока один на всех)."""
    if not customer.manager_name:
        await session.execute(
            update(Customer)
            .where(Customer.id == customer.id)
            .values(manager_name="Дмитрий", manager_phone="+7 (911) 297-94-71")
        )
        await session.commit()
