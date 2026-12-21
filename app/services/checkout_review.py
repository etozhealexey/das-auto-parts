"""Снимок корзины и контрольная проверка условий перед оформлением заказа."""

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models import CartItem
from app.services.pricing.base import PriceProviderError, normalize_code
from app.services.pricing.service import PricingService, utc_timestamp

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
                raise CheckoutReview(
                    [
                        (
                            "Не удалось проверить цену и наличие у поставщика. "
                            "Корзина сохранена. Повторите подтверждение позже."
                        )
                    ],
                    unavailable=True,
                ) from exc
        matches = [
            o
            for o in found[key]
            if o.offer_key == item.offer_key
            and o.brand.upper() == item.brand.upper()
            and normalize_code(o.code) == normalize_code(item.code)
        ]
        if len(matches) != 1:
            item.limits_checked_at = datetime.now(UTC)
            item.checked_amount = 0
            item.checked_packing = 1
            messages.append(f"{label}: предложение больше недоступно. Выберите товар заново.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        raw = matches[0]
        if raw.currency != "RUB" or not Decimal(str(raw.price)).is_finite() or raw.price <= 0:
            messages.append(f"{label}: поставщик не подтвердил корректную цену.")
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        # Поиск может быть старше контрольного запроса при оформлении.
        item.limits_checked_at = datetime.now(UTC)
        item.checked_amount = max(0, min(raw.amount, MAX_QTY))
        item.checked_packing = max(1, raw.packing)
        quantity = totals[item.provider, item.offer_key]
        available = item.checked_amount
        if quantity > available:
            messages.append(
                f"{label}: доступно {available} шт., в корзине {quantity} шт. "
                "Измените количество или удалите позицию в корзине."
            )
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        if raw.packing > 1 and quantity % raw.packing:
            messages.append(
                f"{label}: количество должно быть кратно {raw.packing}. "
                "Измените количество в корзине."
            )
            alternatives[(item.brand, item.code)] = {"brand": item.brand, "code": item.code}
            continue
        offer = pricing.policy.apply(raw)
        price = Decimal(str(offer.price))
        if price != item.price:
            messages.append(
                f"{label}: цена изменилась с {item.price:.2f} ₽ на {price:.2f} ₽ за шт."
            )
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
