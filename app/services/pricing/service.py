"""Сервис цен: ходит к провайдеру, кэширует исходные предложения в price_offers,
при выдаче применяет ценовую политику (наценка, сдвиг сроков)."""

import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from weakref import WeakValueDictionary

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import Settings, get_settings
from app.models import PriceOffer
from app.services.pricing.autoeuro import AutoEuroProvider
from app.services.pricing.base import (
    BrandMatch,
    Offer,
    PriceProvider,
    PriceProviderError,
    normalize_code,
)
from app.services.pricing.demo import DemoProvider
from app.services.pricing.policy import PricePolicy

log = logging.getLogger(__name__)

EMPTY_MARKER = "__empty__"
REFRESH_COOLDOWN = timedelta(seconds=30)
REFRESH_LOCK_TIMEOUT = 90.0


def utc_timestamp(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC) if value else None


def latest_generation():
    newer = aliased(PriceOffer)
    return (
        select(func.max(newer.fetched_at))
        .where(newer.provider == PriceOffer.provider, newer.query_code == PriceOffer.query_code)
        .correlate(PriceOffer)
        .scalar_subquery()
    )


def dedupe_offers(offers: list[Offer]) -> list[Offer]:
    """Одно и то же предложение приходит по нескольким брендам (аналоги). Оставляем первое.

    Ключ — offer_key поставщика; если его нет, совпадение по бренду, артикулу, поставщику,
    цене и сроку. Предложение искомой детали (cross_type None) важнее своей копии-аналога.
    """
    by_key: dict[object, Offer] = {}
    for o in offers:
        key = o.offer_key or (o.brand, o.code, o.supplier, o.price, o.delivery_time, o.amount)
        seen = by_key.get(key)
        if seen is None or (seen.cross_type is not None and o.cross_type is None):
            by_key[key] = o
    return list(by_key.values())


def build_provider(settings: Settings) -> PriceProvider:
    if settings.price_provider == "autoeuro":
        return AutoEuroProvider(
            api_key=settings.autoeuro_api_key,
            delivery_key=settings.autoeuro_delivery_key,
            base_url=settings.autoeuro_base_url,
            payer_key=settings.autoeuro_payer_key,
        )
    return DemoProvider()


def build_policy(settings: Settings) -> PricePolicy:
    return PricePolicy.from_values(settings.price_markup_percent, settings.delivery_extra_days)


def _cache_transaction(session: AsyncSession):
    # Если транзакцию открыл вызывающий код, он же решает, когда её завершить.
    return nullcontext() if session.in_transaction() else session.begin()


@asynccontextmanager
async def _publication_lock(session: AsyncSession, key: int):
    """Межпроцессная блокировка. Между попытками возвращаем соединение в пул."""
    deadline = asyncio.get_running_loop().time() + REFRESH_LOCK_TIMEOUT
    delay = 0.1
    while True:
        async with _cache_transaction(session):
            if await session.scalar(select(func.pg_try_advisory_xact_lock(key))):
                yield
                return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise PriceProviderError("Обновление цен заняло слишком много времени")
        await asyncio.sleep(min(delay, remaining))
        delay = min(delay * 2, 1.0)


class PricingService:
    def __init__(
        self,
        provider: PriceProvider,
        cache_ttl: timedelta,
        policy: PricePolicy,
        *,
        refresh_slots: int = 1,
    ):
        self.provider = provider
        self.cache_ttl = cache_ttl
        self.policy = policy
        self._refresh_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._pg_slots = asyncio.Semaphore(refresh_slots) if refresh_slots else None

    async def search_by_code(
        self, session: AsyncSession, code: str, *, force_refresh: bool = False
    ) -> list[Offer]:
        """Все предложения по артикулу у всех брендов, которые его выпускают (с наценкой)."""
        raw_offers = await self.search_supplier_offers(session, code, force_refresh=force_refresh)
        return [self.policy.apply(o) for o in raw_offers]

    async def search_supplier_offers(
        self, session: AsyncSession, code: str, *, force_refresh: bool = False
    ) -> list[Offer]:
        """Исходные предложения поставщика без наценки (из кэша или от провайдера)."""
        query_code = normalize_code(code)
        if not query_code:
            return []

        ttl = REFRESH_COOLDOWN if force_refresh else self.cache_ttl
        key = int.from_bytes(
            hashlib.sha256(f"pricing:{self.provider.name}:{query_code}".encode()).digest()[:8],
            signed=True,
        )
        # Ожидание того же артикула начинается до первого SQL-запроса.
        async with self._refresh_locks.setdefault(key, asyncio.Lock()):
            async with _cache_transaction(session):
                cached = await self._load_cached(session, query_code, ttl)
            if cached is not None:
                return cached
            if session.get_bind().dialect.name == "postgresql":
                return await self._refresh_postgres(session, key, query_code, ttl)
            offers = await self._fetch(query_code)
            async with _cache_transaction(session):
                await self._store(session, query_code, offers)
            return offers

    async def _refresh_postgres(
        self, session: AsyncSession, key: int, query_code: str, ttl: timedelta
    ) -> list[Offer]:
        # Оставляем соединение для других запросов. При пуле 1+0 берём блокировку
        # только на публикацию: другой процесс мог успеть первым за время HTTP.
        async with self._pg_slots or nullcontext():
            offers = await self._fetch(query_code) if self._pg_slots is None else None
            async with _publication_lock(session, key):
                cached = await self._load_cached(session, query_code, ttl)
                if cached is not None:
                    return cached
                if offers is None:
                    offers = await self._fetch(query_code)
                await self._store(session, query_code, offers)
                return offers

    async def _fetch(self, query_code: str) -> list[Offer]:
        brands: list[BrandMatch] = await self.provider.search_brands(query_code)
        if not brands:
            return []

        results = await asyncio.gather(
            *(self.provider.search_items(b.brand, b.code) for b in brands),
            return_exceptions=True,
        )
        offers: list[Offer] = []
        failures = 0
        for brand, result in zip(brands, results, strict=True):
            if isinstance(result, BaseException):
                failures += 1
                log.warning("Ошибка цен для %s %s: %s", brand.brand, brand.code, result)
                continue
            offers.extend(result)

        if failures and not offers:
            # При сбое даже одного бренда отсутствие предложений не подтверждено.
            first_error = next(r for r in results if isinstance(r, BaseException))
            if isinstance(first_error, PriceProviderError):
                raise first_error
            raise PriceProviderError(f"Источник цен не ответил: {first_error}")

        offers = dedupe_offers(offers)
        offers.sort(key=lambda o: (o.cross_type is not None, not o.is_stock, o.price))
        return offers

    async def _load_cached(self, session: AsyncSession, query_code: str, ttl: timedelta) -> list[Offer] | None:
        fresh_after = datetime.now(UTC) - ttl
        rows = (await session.scalars(
            select(PriceOffer)
            .where(PriceOffer.provider == self.provider.name, PriceOffer.query_code == query_code,
                   PriceOffer.fetched_at >= fresh_after, PriceOffer.fetched_at == latest_generation())
            .order_by(PriceOffer.id)
        )).all()
        if not rows:
            return None
        return dedupe_offers([self._row_to_offer(r) for r in rows if r.offer_key != EMPTY_MARKER])

    async def _store(
        self,
        session: AsyncSession,
        query_code: str,
        offers: list[Offer],
        *,
        fetched_at: datetime | None = None,
    ) -> None:
        await session.execute(
            delete(PriceOffer).where(
                PriceOffer.provider == self.provider.name, PriceOffer.query_code == query_code
            )
        )
        now = fetched_at or datetime.now(UTC)
        if not offers:
            # Запоминаем и пустой результат, чтобы не дёргать API повторно в пределах TTL
            session.add(
                PriceOffer(
                    provider=self.provider.name, query_code=query_code, brand="", code=query_code,
                    price=Decimal(0), amount=0, offer_key=EMPTY_MARKER, fetched_at=now,
                )
            )
        for o in offers:
            session.add(
                PriceOffer(
                    provider=self.provider.name,
                    query_code=query_code,
                    brand=o.brand,
                    code=o.code,
                    name=o.name,
                    price=Decimal(str(o.price)),
                    currency=o.currency,
                    amount=o.amount,
                    is_stock=o.is_stock,
                    is_dealer=o.is_dealer,
                    supplier=o.supplier,
                    warehouse=o.warehouse,
                    cross_type=o.cross_type,
                    delivery_time=utc_timestamp(o.delivery_time),
                    delivery_time_max=utc_timestamp(o.delivery_time_max),
                    order_before=utc_timestamp(o.order_before),
                    rejects=Decimal(str(o.rejects)) if o.rejects is not None else None,
                    packing=o.packing,
                    unit=o.unit,
                    offer_key=o.offer_key,
                    raw=o.raw,
                    fetched_at=now,
                )
            )

    @staticmethod
    def _row_to_offer(row: PriceOffer) -> Offer:
        return Offer(
            brand=row.brand,
            code=row.code,
            name=row.name,
            price=float(row.price),
            currency=row.currency,
            amount=row.amount,
            is_stock=row.is_stock,
            is_dealer=row.is_dealer,
            supplier=row.supplier,
            warehouse=row.warehouse,
            cross_type=row.cross_type,
            delivery_time=utc_timestamp(row.delivery_time),
            delivery_time_max=utc_timestamp(row.delivery_time_max),
            order_before=utc_timestamp(row.order_before),
            rejects=float(row.rejects) if row.rejects is not None else None,
            packing=row.packing,
            unit=row.unit,
            offer_key=row.offer_key,
            raw=row.raw,
        )


_service: PricingService | None = None


def get_pricing_service() -> PricingService:
    global _service
    if _service is None:
        settings = get_settings()
        _service = PricingService(
            provider=build_provider(settings),
            cache_ttl=timedelta(minutes=settings.price_cache_ttl_minutes),
            policy=build_policy(settings),
            refresh_slots=settings.db_pool_size + settings.db_max_overflow - 1,
        )
    return _service


__all__ = ["PriceProviderError", "PricingService", "build_policy", "build_provider", "get_pricing_service"]
