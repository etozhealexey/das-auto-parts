"""Поиск деталей и цен М-Партс. https://new.v01.ru/api/devinsight/documentation/"""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from math import isfinite

import httpx

from app.services.pricing.base import (
    BrandMatch,
    Offer,
    OrderNotSubmitted,
    PriceProviderError,
    SupplierOrderItem,
    SupplierOrderResult,
    normalize_code,
)


def _text(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip().replace("\x00", "")


def _number(value: object) -> float | None:
    try:
        number = float(str(value).replace(",", "."))
    except ValueError:
        return None
    return number if isfinite(number) else None


def _quantity(value: object) -> int | None:
    number = _number(value)
    if number is None or not number.is_integer() or not 0 <= number <= 2_147_483_647:
        return None
    return int(number)


def _delivery(now: datetime, hours: object) -> datetime | None:
    period = _number(hours)
    if period is None or period < 0:
        return None
    try:
        return now + timedelta(hours=period)
    except OverflowError:
        return None


def _identifier(value: object) -> str:
    text = _text(value)
    return text.lstrip("0") if text.isascii() and text.isdecimal() else ""


def _offer_key(row: dict, brand: str, code: str) -> str | None:
    # V01 идентифицирует позицию по code или по тройке бренд + артикул + поставщик.
    part = _identifier(row.get("code"))
    supplier = _identifier(row.get("supplierCode")) or _identifier(row.get("distributorId"))
    if not part and not supplier:
        return None
    identity = json.dumps([brand.upper(), normalize_code(code), supplier, part])
    return "v01:" + hashlib.sha256(identity.encode()).hexdigest()


def _parse_offer(row: dict, brand: str, code: str, now: datetime) -> Offer | None:
    make = _text(row.get("brand"))
    number = _text(row.get("number")) or _text(row.get("numberFix"))
    if not make or len(make) > 150 or not normalize_code(number) or len(number) > 100:
        return None
    price = _number(row.get("price"))
    amount = _quantity(row.get("availability"))
    packing = _quantity(row.get("packing") or 0)
    key = _offer_key(row, make, number)
    if (
        not amount
        or packing is None
        or not key
        or price is None
        or not 0.01 <= price <= 9_999_999_999.99
    ):
        return None

    exact = make.upper() == brand.strip().upper() and normalize_code(number) == normalize_code(code)
    probability = _number(row.get("deliveryProbability"))
    delivery = _delivery(now, row.get("deliveryPeriod"))
    latest = _delivery(now, row.get("deliveryPeriodMax"))
    warehouse = _text(row.get("supplierDescription")) or _text(row.get("distributorCode"))
    # При ручной закупке менеджер должен отличать одинаковые детали на разных складах.
    supplier_id = _identifier(row.get("supplierCode")) or _identifier(row.get("distributorId"))
    item_id = _identifier(row.get("code"))
    label = " · ".join(filter(None, ("М-Партс", supplier_id, item_id, warehouse)))
    return Offer(
        brand=make,
        code=number,
        name=_text(row.get("description"))[:300] or None,
        price=price,
        amount=amount,
        packing=packing,
        supplier=label[:150],
        warehouse=warehouse[:150] or None,
        cross_type=None if exact else 0,
        delivery_time=delivery or latest,
        delivery_time_max=latest if not delivery or (latest and latest >= delivery) else None,
        rejects=round(100 - probability, 2)
        if probability is not None and 0 <= probability <= 100
        else None,
        offer_key=key,
    )


class V01Provider:
    name = "v01"

    def __init__(
        self,
        login: str,
        password_md5: str,
        timeout: float = 6.0,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not login.strip() or not password_md5.strip():
            raise PriceProviderError("Не заданы реквизиты V01")
        self._credentials = {"userlogin": login, "userpsw": password_md5}
        self._timeout = httpx.Timeout(timeout)
        self._slots = asyncio.Semaphore(5)
        self._transport = transport or httpx.AsyncHTTPTransport()

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def _search(self, action: str, **params: str) -> list[dict]:
        async with self._slots:
            try:
                return await self._request(action, params)
            except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, OSError, ValueError):
                # Вне except исходная ошибка с полным URL не попадёт даже в __context__.
                pass
        raise PriceProviderError(f"V01: ошибка запроса {action}")

    async def _request(self, action: str, params: dict[str, str]) -> list[dict]:
        # API требует реквизиты в строке запроса. AsyncClient логирует URL на INFO.
        # Прямой вызов транспорта исключает этот лог и переходы по редиректам.
        request = httpx.Request(
            "GET",
            f"https://v01.ru/api/devinsight/search/{action}/",
            params={**self._credentials, "useOnlineStocks": "1", **params},
            headers={"Accept": "application/json"},
            extensions={"timeout": self._timeout.as_dict()},
        )
        response = await self._transport.handle_async_request(request)
        try:
            if not response.is_success:
                raise PriceProviderError(f"V01: HTTP {response.status_code}")
            await response.aread()
            payload = response.json()
        finally:
            await response.aclose()

        # search/brands также возвращает объект с записями брендов под составными ключами.
        if (
            action == "brands"
            and isinstance(payload, dict)
            and payload
            and not any(key.lower().startswith("error") for key in payload)
        ):
            payload = list(payload.values())
            if any(isinstance(row, dict) and row.get("errorMessage") for row in payload):
                raise PriceProviderError("V01: ошибка поиска брендов")
        if not isinstance(payload, list):
            raise PriceProviderError(f"V01: некорректный ответ {action}")
        rows = [r for r in payload if isinstance(r, dict) and _text(r.get("brand"))]
        if payload and not rows:
            raise PriceProviderError(f"V01: некорректные данные {action}")
        return rows

    async def search_brands(self, code: str) -> list[BrandMatch]:
        matches = {}
        for row in await self._search("brands", number=code):
            brand = _text(row["brand"])
            number = _text(row.get("number")) or _text(row.get("numberFix")) or code
            if row.get("availability") is False or len(brand) > 150 or len(number) > 100:
                continue
            key = (brand.upper(), normalize_code(number))
            if key not in matches:
                matches[key] = BrandMatch(
                    brand=brand, code=number, name=_text(row.get("description"))[:300] or None
                )
        return list(matches.values())

    async def search_items(self, brand: str, code: str, with_crosses: bool = True) -> list[Offer]:
        rows = await self._search(
            "articles", number=code, brand=brand, withOutAnalogs="0" if with_crosses else "1"
        )
        now = datetime.now(UTC)
        offers = []
        for row in rows:
            offer = _parse_offer(row, brand, code, now)
            if offer and (with_crosses or offer.is_original_request):
                offers.append(offer)
        return offers

    async def create_order(
        self, items: list[SupplierOrderItem], comment: str = "", wait_all: bool = True
    ) -> SupplierOrderResult:
        raise OrderNotSubmitted("Автоматическая закупка у М-Партс отключена")
