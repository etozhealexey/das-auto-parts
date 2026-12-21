"""Проверки очереди поиска на настоящем пуле с задержкой поставщика."""

import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base, get_session
from app.deps import get_current_customer
from app.main import create_app
from app.models import Customer, PriceOffer
from app.routers import api, pages
from app.services.pricing.base import BrandMatch, Offer, PriceProviderError
from app.services.pricing.policy import PricePolicy
from app.services.pricing.service import PricingService


class SlowProvider:
    name = "test"

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.queries = []

    async def search_brands(self, code):
        self.queries.append(code)
        self.started.set()
        await self.release.wait()
        return [BrandMatch(brand="TEST", code=code)]

    async def search_items(self, brand, code, with_crosses=True):
        return [Offer(brand=brand, code=code, price=100, amount=1, offer_key=code)]


@pytest.fixture
async def search_db(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'search.db'}",
        pool_size=2,
        max_overflow=13,
        pool_timeout=0.5,
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            session.add(Customer(id=1, name="Покупатель", initials="ПК"))
        yield factory, engine.pool
    finally:
        await engine.dispose()


@pytest.mark.parametrize("html", [False, True], ids=["api", "signed-in-html"])
async def test_slow_supplier_does_not_exhaust_pool(search_db, monkeypatch, html):
    factory, pool = search_db
    provider = SlowProvider()
    service = PricingService(provider, timedelta(minutes=30), PricePolicy())
    monkeypatch.setattr(pages, "get_pricing_service", lambda: service)
    monkeypatch.setattr(api, "get_pricing_service", lambda: service)
    app = create_app()
    started = 0
    all_started = asyncio.Event()

    async def db():
        nonlocal started
        async with factory() as session:
            started += 1
            if started == 15:
                all_started.set()
            yield session

    async def signed_in(session=Depends(get_session)):
        return await session.get(Customer, 1)

    app.dependency_overrides[get_session] = db
    app.dependency_overrides[get_current_customer] = signed_in
    url = "/search?q=AB-12" if html else "/api/v1/search?code=AB12"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        jobs = [asyncio.create_task(client.get(url)) for _ in range(15)]
        try:
            async with asyncio.timeout(5):
                await all_started.wait()
                await provider.started.wait()
            # Дать всем запросам пройти авторизацию и чтение кэша, если они не в очереди.
            await asyncio.sleep(0.15)
            health = await client.get("/api/v1/health")
            assert health.status_code == 200 and health.json()["status"] == "ok"
            assert pool.checkedout() <= 1
        finally:
            provider.release.set()
            responses = await asyncio.gather(*jobs)
    assert provider.queries == ["AB12"]
    assert all(response.status_code == 200 for response in responses)
    if html:
        assert all("Покупатель" in r.text and "Искомая деталь" in r.text for r in responses)
    else:
        assert all(r.json()[0]["offer_key"] == "AB12" for r in responses)
    assert pool.checkedout() == 0


@pytest.mark.parametrize("failure", [False, True])
async def test_search_does_not_end_callers_transaction(search_db, failure):
    factory, _ = search_db
    provider = SlowProvider()
    provider.release.set()

    async def fail(code):
        raise PriceProviderError("Сбой поставщика")

    if failure:
        provider.search_brands = fail
    service = PricingService(provider, timedelta(minutes=30), PricePolicy())
    async with factory() as session:
        customer = await session.get(Customer, 1)
        customer.name = "Незавершённое изменение"
        await session.flush()
        if failure:
            with pytest.raises(PriceProviderError):
                await service.search_by_code(session, "AB12")
        else:
            assert (await service.search_by_code(session, "AB12"))[0].offer_key == "AB12"
        assert session.in_transaction()
        assert customer.name == "Незавершённое изменение"
        await session.rollback()
    async with factory() as check:
        assert await check.scalar(select(Customer.name)) == "Покупатель"


async def test_partial_failure_with_no_offers_keeps_previous_cache(search_db):
    factory, _ = search_db
    provider = SlowProvider()
    provider.release.set()
    service = PricingService(provider, timedelta(minutes=30), PricePolicy())
    async with factory() as session:
        assert (await service.search_by_code(session, "AB12"))[0].offer_key == "AB12"

    async def two_brands(code):
        return [BrandMatch(brand=brand, code=code) for brand in ("OK", "BROKEN")]

    async def empty_or_failed(brand, code):
        if brand == "BROKEN":
            raise PriceProviderError("Лимит", code=429)
        return []

    provider.search_brands = two_brands
    provider.search_items = empty_or_failed
    service.cache_ttl = timedelta(0)
    async with factory() as session:
        with pytest.raises(PriceProviderError, match="Лимит") as info:
            await service.search_by_code(session, "AB12")
        assert info.value.code == 429
    async with factory() as session:
        assert (await session.scalars(select(PriceOffer.offer_key))).all() == ["AB12"]
