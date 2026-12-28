"""Снимок корзины и контрольная проверка условий перед оформлением заказа."""

import asyncio
import hashlib
import hmac
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models import CartItem
from app.services.pricing.base import MAX_MONEY, Offer, PriceProviderError, normalize_code
from app.services.pricing.service import PricingService, utc_timestamp

MAX_QTY = 999


class CartError(Exception):
    pass


class CheckoutReview(CartError):
    def __init__(self, messages: list[str], *, unavailable: bool = False, alternatives=None):
        super().__init__("Проверьте изменения перед оформлением")
        self.messages = messages
        self.unavailable = unavailable
        self.alternatives = alternatives or {}


def _delivery_day(value):
    if value is None:
        return None
    # SQLite теряет tzinfo; PostgreSQL сохраняет абсолютное время.
    return (
        value.replace(tzinfo=value.tzinfo or UTC)
        .astimezone(ZoneInfo(get_settings().timezone))
        .date()
    )


def delivery_range(item) -> str:
    first = _delivery_day(item.delivery_time)
    last = _delivery_day(item.delivery_time_max)
    dates = dict.fromkeys(day.strftime("%d.%m.%Y") for day in (first, last) if day)
    return " – ".join(dates) or "уточняется"


def cart_version(items: list[CartItem]) -> str:
    rows = [
        [
            i.id,
            i.customer_id,
            i.provider,
            i.offer_key,
            i.brand,
            i.code,
            i.qty,
            str(Decimal(str(i.price)).quantize(Decimal("0.01"))),
            delivery_range(i),
        ]
        for i in sorted(items, key=lambda item: item.id)
    ]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Replacement:
    token: str
    price: Decimal
    delivery: str


def pricing_for_provider(pricing: PricingService, name: str) -> PricingService | None:
    lookup = getattr(pricing, "for_provider", None)
    service = lookup(name) if lookup else pricing
    return service if service is not None and service.provider.name == name else None


async def fresh_offers(item: CartItem, pricing: PricingService) -> list[Offer]:
    try:
        async with asyncio.timeout(30):
            offers = await pricing.provider.search_items(item.brand, item.code, with_crosses=False)
            return [o for o in offers if o.provider in (None, item.provider)]
    except (PriceProviderError, TimeoutError) as exc:
        raise CheckoutReview(
            [
                (
                    "Не удалось проверить цену и наличие у поставщика. "
                    "Корзина сохранена. Повторите подтверждение позже."
                )
            ],
            unavailable=True,
        ) from exc


def same_part(item, offer) -> bool:
    return item.brand.upper() == offer.brand.upper() and normalize_code(
        item.code
    ) == normalize_code(offer.code)


def quantities(items):
    totals = Counter()
    for item in items:
        totals[item.provider, item.offer_key] += item.qty
    return totals


def _valid_amount(value) -> bool:
    amount = Decimal(str(value))
    return amount.is_finite() and Decimal("0.01") <= amount <= MAX_MONEY


def _priced_offer(raw: Offer, pricing: PricingService) -> Offer | None:
    if raw.currency != "RUB" or not _valid_amount(raw.price):
        return None
    offer = pricing.policy.apply(raw)
    if not _valid_amount(offer.price) or not _valid_amount(offer.supplier_price):
        return None
    return offer


def check_original(item, offers, quantity, pricing):
    label = f"{item.brand} {item.code}"
    matches = [o for o in offers if o.offer_key == item.offer_key and same_part(item, o)]
    if len(matches) != 1:
        return None, f"{label}: предложение больше недоступно."
    offer = _priced_offer(matches[0], pricing)
    if offer is None or Decimal(str(offer.price)) * quantity > MAX_MONEY:
        return None, f"{label}: не удалось подтвердить корректную цену и сумму позиции."
    available = max(0, min(offer.amount, MAX_QTY))
    if quantity > available:
        return offer, f"{label}: доступно {available} шт., в корзине {quantity} шт."
    if offer.packing > 1 and quantity % offer.packing:
        return offer, f"{label}: количество должно быть кратно {offer.packing}."
    return offer, None


def record_limits(item, raw, checked_at):
    item.limits_checked_at = checked_at
    item.checked_amount = max(0, min(raw.amount, MAX_QTY)) if raw else 0
    item.checked_packing = max(1, raw.packing) if raw else 1


def set_checkout_terms(item, offer):
    item.price = Decimal(str(offer.price))
    item.supplier_price = Decimal(str(offer.supplier_price))
    item.delivery_time = utc_timestamp(offer.delivery_time)
    item.delivery_time_max = utc_timestamp(offer.delivery_time_max)


def replacements(item, items, offers, pricing, version):
    """Клиент видит только условия покупки и код выбора для конкретной строки и версии."""
    by_key = Counter(o.offer_key for o in offers)
    existing = {i.offer_key: i for i in items if i.provider == item.provider}
    subtotal = sum(i.total for i in items if i is not item)
    options = []
    for raw in offers:
        if (
            raw.offer_key == item.offer_key
            or by_key[raw.offer_key] != 1
            or not raw.is_original_request
            or not same_part(item, raw)
            or not raw.can_order
        ):
            continue
        twin = existing.get(raw.offer_key)
        if twin and not same_part(item, twin):
            continue
        quantity = item.qty + (twin.qty if twin else 0)
        if quantity > min(raw.amount, MAX_QTY) or quantity % max(1, raw.packing):
            continue
        offer = _priced_offer(raw, pricing)
        if offer is None:
            continue
        price = Decimal(str(offer.price))
        if subtotal - (twin.total if twin else 0) + price * quantity > MAX_MONEY:
            continue
        delivery = delivery_range(offer)
        data = json.dumps(
            ["checkout-replace", version, item.id, raw.offer_key, str(price), delivery]
        )
        digest = hmac.new(get_settings().secret_key.encode(), data.encode(), "sha256").hexdigest()
        choice = Replacement(f"{item.id}.{digest}", price, delivery)
        options.append((choice, raw))
    return sorted(options, key=lambda pair: pair[0].price)


def selected_replacement(item, items, offers, pricing, version, token):
    quantity = quantities(items)[item.provider, item.offer_key]
    _, problem = check_original(item, offers, quantity, pricing)
    if not problem:
        raise CheckoutReview(["Исходное предложение снова доступно. Проверьте состав заказа."])
    options = replacements(item, items, offers, pricing, version)
    for choice, raw in options:
        if hmac.compare_digest(token.encode(), choice.token.encode()):
            return raw
    raise CheckoutReview(
        ["Условия замены изменились. Проверьте актуальные предложения."],
        alternatives={item.id: [choice for choice, raw in options]},
    )


async def recheck_items(items: list[CartItem], pricing: PricingService) -> list[str]:
    """Только свежие предложения; не подменять исчезнувший ключ другим складом."""
    totals = quantities(items)
    found = {}
    messages = []
    updates = []
    alternatives = {}
    version = cart_version(items)
    for item in items:
        label = f"{item.brand} {item.code}"
        service = pricing_for_provider(pricing, item.provider)
        if service is None:
            messages.append(f"{label}: источник предложения изменился. Выберите товар заново.")
            alternatives[item.id] = []
            continue
        key = (item.provider, item.brand.upper(), normalize_code(item.code))
        if key not in found:
            found[key] = await fresh_offers(item, service)
        offers = found[key]
        offer, problem = check_original(
            item, offers, totals[item.provider, item.offer_key], service
        )
        record_limits(item, offer, datetime.now(UTC))
        if problem:
            messages.append(problem)
            alternatives[item.id] = [
                choice for choice, raw in replacements(item, items, offers, service, version)
            ]
            continue
        price = Decimal(str(offer.price))
        if price != item.price:
            messages.append(
                f"{label}: цена изменилась с {item.price:.2f} ₽ на {price:.2f} ₽ за шт."
            )
        if delivery_range(offer) != delivery_range(item):
            messages.append(f"{label}: новый срок поставки — {delivery_range(offer)}.")
        updates.append((item, offer))
    if alternatives:
        raise CheckoutReview(messages, alternatives=alternatives)
    for item, offer in updates:
        set_checkout_terms(item, offer)
    return messages
