"""Корзина и оформление заказа."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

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
from app.services.checkout_review import (
    MAX_MONEY,
    MAX_QTY,
    CartError,
    CheckoutReview,
    cart_version,
    fresh_offers,
    pricing_for_provider,
    recheck_items,
    record_limits,
    same_part,
    selected_replacement,
    set_checkout_terms,
)
from app.services.pricing.base import normalize_code
from app.services.pricing.policy import PricePolicy
from app.services.pricing.service import PricingService, latest_generation, utc_timestamp
from app.services.supplier_orders import DISABLED_MESSAGE, MANUAL_MESSAGE
from app.services.tbank import MAX_RECEIPT_LINES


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


class CartQuantityError(CartError):
    """Товар принадлежит покупателю, но количество или предложение изменилось."""


def _checkout_query(item_id):
    # Нормализованные артикулы обычного поиска не содержат двоеточий.
    return f":checkout:{item_id}"


async def _cart_offer(session, provider, offer_key, *, item=None):
    scope = PriceOffer.query_code.not_like(":checkout:%")
    if item is not None:
        # Более свежий поиск, в том числе пустой, отменяет снимок этой строки.
        newer = aliased(PriceOffer)
        refreshed = select(newer.id).where(
            newer.provider == provider,
            newer.query_code == normalize_code(item.code),
            newer.fetched_at > PriceOffer.fetched_at,
        ).correlate(PriceOffer).exists()
        scope |= (PriceOffer.query_code == _checkout_query(item.id)) & ~refreshed
    lookup = select(PriceOffer).where(
        scope,
        PriceOffer.provider == provider, PriceOffer.offer_key == offer_key,
        PriceOffer.fetched_at == latest_generation(),
    )
    lookup = lookup.order_by(PriceOffer.fetched_at.desc(), PriceOffer.id.desc()).limit(1)
    if session.get_bind().dialect.name == "postgresql":
        # Индекс по хэшу ускоряет поиск, полный ключ проверяется выше.
        lookup = lookup.where(func.md5(PriceOffer.offer_key) == func.md5(offer_key))
        # Блокируем именно выбранный id, чтобы при замене поколения не взять
        # более старую копию из другого запроса. Очистка пропускает занятые строки.
        chosen = lookup.with_only_columns(PriceOffer.id).correlate(None).scalar_subquery()
        locked = select(PriceOffer).where(PriceOffer.id == chosen).with_for_update(
            read=True, key_share=True, of=PriceOffer
        )
        row = await session.scalar(locked)
        if row is None:
            # Пока ждали блокировку, поиск мог заменить строку через DELETE + INSERT.
            # В READ COMMITTED повтор увидит новое поколение с тем же ключом.
            row = await session.scalar(locked)
    else:
        row = await session.scalar(lookup)
    if row is None:
        raise CartQuantityError("Предложение устарело. Повторите поиск и добавьте товар заново")
    return PricingService._row_to_offer(row), utc_timestamp(row.fetched_at)


def _latest_limits(offer, fetched_at, item):
    if item is not None and item.limits_checked_at and utc_timestamp(item.limits_checked_at) > fetched_at:
        return offer.model_copy(update={
            "amount": item.checked_amount, "packing": item.checked_packing,
        })
    return offer


def _check_quantity(offer, qty):
    available = min(offer.amount, MAX_QTY)
    if qty > available:
        raise CartQuantityError(f"Недостаточно товара. Доступно {max(0, available)} шт.")
    if not offer.can_order:
        raise CartQuantityError("Предложение недоступно для заказа")
    if qty % max(1, offer.packing):
        raise CartQuantityError(f"Количество должно быть кратно {offer.packing}.")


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
    raw, fetched_at = await _cart_offer(session, provider, offer_key)
    offer = policy.apply(raw)
    if Decimal(str(offer.price)) > MAX_MONEY:
        raise CartQuantityError("Цена предложения превышает допустимую сумму заказа")

    existing = await session.scalar(
        select(CartItem).where(
            _owner_filter(customer, cart_token), CartItem.provider == provider, CartItem.offer_key == offer_key
        ).with_for_update().execution_options(populate_existing=True)
    )
    _check_quantity(_latest_limits(raw, fetched_at, existing), qty + (existing.qty if existing else 0))
    if existing is not None:
        existing.qty += qty
        existing.price = Decimal(str(offer.price))
        existing.supplier_price = Decimal(str(offer.supplier_price))
        existing.delivery_time = utc_timestamp(offer.delivery_time)
        existing.delivery_time_max = utc_timestamp(offer.delivery_time_max)
        await session.commit()
        return existing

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
        offer, fetched_at = await _cart_offer(
            session, item.provider, item.offer_key, item=item
        )
        _check_quantity(_latest_limits(offer, fetched_at, item), qty)
        item.qty = qty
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


async def _locked_checkout_items(session, customer, confirmed_version):
    await _lock_cart(session, customer, None)
    items = list((await session.scalars(
        select(CartItem).where(_owner_filter(customer, None))
        .order_by(CartItem.id).with_for_update().execution_options(populate_existing=True)
    )).all())
    if not items:
        raise CartError("Корзина пуста")
    if cart_version(items) != confirmed_version:
        raise CheckoutReview(['Корзина изменилась. Проверьте актуальный состав, цены и сроки.'])
    return items


async def replace_checkout_offer(
    session: AsyncSession,
    customer: Customer,
    pricing: PricingService,
    *,
    confirmed_version: str,
    replacement: str,
) -> None:
    items = await get_cart_items(session, customer, None)
    source_id, _, digest = replacement.partition(".")
    source = next((i for i in items if str(i.id) == source_id), None)
    if (
        source is None
        or len(digest) != 64
        or cart_version(items) != confirmed_version
    ):
        raise CheckoutReview(["Корзина изменилась. Проверьте актуальные предложения."])

    service = pricing_for_provider(pricing, source.provider)
    if service is None:
        raise CheckoutReview(["Источник предложения изменился. Выберите товар заново."])

    # Пока ждём сеть, покупатель может менять корзину в другой вкладке.
    offers = await fresh_offers(source, service)
    checked_at = datetime.now(UTC)
    items = await _locked_checkout_items(session, customer, confirmed_version)
    source = next(i for i in items if str(i.id) == source_id)
    raw = selected_replacement(source, items, offers, service, confirmed_version, replacement)
    target = next(
        (i for i in items if i.provider == source.provider and i.offer_key == raw.offer_key),
        source,
    )
    qty = source.qty + (target.qty if target is not source else 0)
    _check_quantity(raw, qty)
    # Не подменяем кэш всех марок ответом по одной. Время снимка — время
    # проверки, чтобы более новый поиск (включая пустой) мог отменить замену.
    await service._store(session, _checkout_query(target.id), [raw], fetched_at=checked_at)
    await session.flush()
    changed = "Предложение обновилось. Повторите проверку заказа."
    try:
        cached, fetched_at = await _cart_offer(session, source.provider, raw.offer_key, item=target)
    except CartQuantityError as exc:
        raise CheckoutReview([changed]) from exc
    if not same_part(source, cached) or fetched_at != checked_at:
        raise CheckoutReview([changed])

    if target is not source:
        await session.delete(source)
    target.offer_key = raw.offer_key
    target.offer_digest = hashlib.sha256(raw.offer_key.encode()).hexdigest()
    target.brand = raw.brand
    target.code = raw.code
    target.name = raw.name
    target.supplier = raw.supplier
    target.is_stock = raw.is_stock
    target.qty = qty
    record_limits(target, raw, checked_at)
    set_checkout_terms(target, service.policy.apply(raw))
    await session.commit()


async def checkout(
    session: AsyncSession, customer: Customer, form: CheckoutForm, pricing: PricingService, *, confirmed_version: str
) -> Order:
    """Создать заказ из корзины клиента и очистить корзину."""
    items = await _locked_checkout_items(session, customer, confirmed_version)
    settings = get_settings()
    if (
        form.payment_method in ("standard", PaymentMethod.ONLINE_CARD)
        and settings.tbank_live_enabled
        and settings.tbank_accept_new_payments
        and settings.tbank_receipt_mode == "tbank"
        and len(items) > MAX_RECEIPT_LINES
    ):
        raise CheckoutReview([
            (f"Для оплаты картой в заказе должно быть не больше {MAX_RECEIPT_LINES} позиций. "
            "Разделите корзину на несколько заказов или выберите оплату наличными при получении.")
        ])
    try:
        messages = await recheck_items(items, pricing)
    except CheckoutReview as exc:
        # При недоступности поставщика не фиксируем незавершённую перепроверку.
        if exc.alternatives and not exc.unavailable:
            await session.commit()
        raise
    total = cart_total(items)
    if not 0 < total <= MAX_MONEY:
        raise CheckoutReview(["Проверьте сумму заказа. Разделите корзину на несколько заказов."])
    if messages:
        # Новые условия сохраняются, но заказ требует отдельного подтверждения.
        await session.commit()
        raise CheckoutReview(messages)
    tbank_demo = form.payment_method == "tbank_demo"
    manual = any(item.provider == "v01" for item in items)
    send_to_supplier = settings.supplier_orders_enabled and not (manual or tbank_demo)
    if manual:
        disabled_message = MANUAL_MESSAGE
    else:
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
        total=total,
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
