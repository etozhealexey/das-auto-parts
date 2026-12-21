"""Проверка PostgreSQL в отдельной временной схеме; поставщик всегда поддельный."""

import asyncio
import importlib.util
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import Base
from app.models import CartItem, Customer, Order, PriceOffer
from app.services import supplier_orders
from app.services.cart import (
    CartError,
    CheckoutForm,
    add_to_cart,
    cart_version,
    checkout,
    get_cart_items,
)
from app.services.pricing.base import BrandMatch, Offer, SupplierOrderResult
from app.services.pricing.policy import PricePolicy
from app.services.pricing.service import PricingService


def check_legacy_cart_migration(connection):
    spec = importlib.util.spec_from_file_location(
        "cart_migration", Path("alembic/versions/20261126_e1a627shop01_cart_and_supplier_safety.py")
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    connection.execute(
        text("""
        CREATE TEMP TABLE cart_items (id integer PRIMARY KEY, customer_id integer, cart_token text,
            provider text, offer_key text, qty integer) ON COMMIT DROP
    """)
    )
    connection.execute(text("CREATE TEMP TABLE order_items (id integer) ON COMMIT DROP"))
    connection.execute(
        text(
            "CREATE TEMP TABLE price_offers (provider text, query_code text, fetched_at timestamptz) ON COMMIT DROP"
        )
    )
    connection.execute(
        text("""
        INSERT INTO cart_items VALUES
        (1, NULL, 'guest', 'demo', 'один', 2), (2, NULL, 'guest', 'demo', 'один', 3),
        (3, 17, NULL, 'demo', 'один', 4), (4, 17, NULL, 'demo', 'один', 5)
    """)
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        active = connection.execute(
            text("SELECT id, qty FROM cart_items WHERE merged_into_id IS NULL ORDER BY id")
        ).all()
        assert active == [(2, 5), (4, 9)]
        assert connection.scalar(text("SELECT count(*) FROM cart_items")) == 4
        connection.execute(text("UPDATE cart_items SET customer_id=18, cart_token=NULL WHERE id=2"))
        try:
            migration.downgrade()
        except RuntimeError:
            pass
        else:
            raise AssertionError("Downgrade would split a guest cart after login")
        connection.execute(
            text("UPDATE cart_items SET customer_id=NULL, cart_token='guest' WHERE id=2")
        )
        connection.execute(text("INSERT INTO order_items(id, delivery_time_max) VALUES (7, now())"))
        try:
            migration.downgrade()
        except RuntimeError as error:
            assert "дату поставки" in str(error)
        else:
            raise AssertionError("Downgrade would erase a confirmed delivery date")
        connection.execute(text("DELETE FROM order_items WHERE id=7"))
        migration.downgrade()
        assert connection.scalars(text("SELECT qty FROM cart_items ORDER BY id")).all() == [
            2,
            3,
            4,
            5,
        ]
        migration.upgrade()


async def concurrent_add_and_search(factory):
    class Provider:
        name = "test"
        searches = 0

        async def search_brands(self, code):
            self.searches += 1
            await asyncio.sleep(0.08)
            return [BrandMatch(brand="TEST", code=code)]

        async def search_items(self, brand, code, with_crosses=True):
            return [Offer(brand=brand, code=code, amount=1, price=100, offer_key="last-unit")]

    provider = Provider()

    async def search():
        # Independent instances model two workers with independent local locks.
        service = PricingService(provider, timedelta(minutes=30), PricePolicy())
        async with factory() as session:
            offers = await service.search_by_code(session, "LAST", force_refresh=True)
            return [o.offer_key for o in offers]

    assert await asyncio.gather(search(), search()) == [["last-unit"], ["last-unit"]]
    assert provider.searches == 1
    async with factory() as session:
        assert await session.scalar(select(func.count(PriceOffer.id))) == 1

    async def add(customer_id, token):
        async with factory() as session:
            owner = await session.get(Customer, customer_id) if customer_id else None
            try:
                await add_to_cart(
                    session,
                    customer=owner,
                    cart_token=token,
                    provider="test",
                    offer_key="last-unit",
                    qty=1,
                    policy=PricePolicy(),
                )
                return True
            except CartError:
                return False

    for owner, token in [(1, None), (None, "guest")]:
        assert sum(await asyncio.gather(add(owner, token), add(owner, token))) == 1
        async with factory() as session:
            customer = await session.get(Customer, owner) if owner else None
            lines = await get_cart_items(session, customer, token)
            assert [line.qty for line in lines] == [1]


async def check_search_pool(factory):
    """Пул 2+13: 14 разных медленных поисков, новый артикул и конкурент другого процесса."""
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Provider:
        name = "slow"

        async def search_brands(self, code):
            calls.append(code)
            if len(calls) == 14:
                started.set()
            await release.wait()
            return [BrandMatch(brand="TEST", code=code)]

        async def search_items(self, brand, code, with_crosses=True):
            return [Offer(brand=brand, code=code, price=100, amount=1, offer_key=code)]

    async def search(worker, code):
        async with factory() as session:
            offers = await worker.search_by_code(session, code)
            return [offer.offer_key for offer in offers]

    worker = PricingService(Provider(), timedelta(minutes=30), PricePolicy(), refresh_slots=14)
    rival = PricingService(Provider(), timedelta(minutes=30), PricePolicy(), refresh_slots=14)
    codes = [f"SLOW{i}" for i in range(15)]
    jobs = [asyncio.create_task(search(worker, code)) for code in codes[:14]]
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        jobs.extend(
            (
                asyncio.create_task(search(worker, codes[14])),
                asyncio.create_task(search(rival, codes[0])),
            )
        )
        await asyncio.sleep(0.25)
        async with asyncio.timeout(2), factory() as health:
            assert await health.scalar(text("select 1")) == 1
        assert len(calls) == 14
    finally:
        release.set()
        results = await asyncio.gather(*jobs)
    assert results == [[code] for code in [*codes, codes[0]]]
    assert sorted(calls) == sorted(codes)
    async with factory() as session:
        count = select(func.count(PriceOffer.id)).where(PriceOffer.provider == "slow")
        assert await session.scalar(count) == len(codes)


async def concurrent_dispatch(factory, order_id):
    class Provider:
        name = "demo"
        purchases = 0

        async def create_order(self, items, comment):
            self.purchases += 1
            await asyncio.sleep(0.08)
            return SupplierOrderResult(accepted=True, order_id="fake-123")

    provider = Provider()

    async def send():
        async with factory() as session:
            order = await supplier_orders.load_order(session, order_id)
            await supplier_orders.send_order(session, order, provider)

    with patch.object(get_settings(), "supplier_orders_enabled", True):
        await asyncio.gather(send(), send())
    async with factory() as session:
        order = await session.get(Order, order_id)
        assert (order.supplier_status, order.supplier_attempts, provider.purchases) == (
            "sent",
            1,
            1,
        )


async def main():
    configured = os.environ.get("CHECKOUT_TEST_DATABASE_URL") or os.environ.get(
        "CRM_TEST_DATABASE_URL"
    )
    if not configured:
        raise SystemExit("Set CHECKOUT_TEST_DATABASE_URL to an isolated local PostgreSQL")
    url = make_url(configured)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("localhost", "127.0.0.1", "::1")
        or {"host", "hostaddr", "service"}.intersection(url.query)
    ):
        raise SystemExit("This check requires isolated local PostgreSQL")
    schema = "dap_check_" + uuid4().hex
    admin = create_async_engine(url)
    test_engine = None
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        test_engine = create_async_engine(
            url,
            pool_size=2,
            max_overflow=13,
            connect_args={"server_settings": {"search_path": schema}},
        )
        async with test_engine.begin() as connection:
            await connection.run_sync(check_legacy_cart_migration)
        async with test_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(test_engine, expire_on_commit=False)
        async with factory() as session:
            for i in range(1, 4):
                session.add(Customer(id=i, name=f"Concurrency {i}", initials="ТТ"))
                session.add(
                    CartItem(
                        customer_id=i,
                        provider="demo",
                        offer_key=f"offer-{i}",
                        brand="TOYOTA",
                        code="TEST",
                        supplier_price=100,
                        price=120,
                        qty=2,
                    )
                )
            await session.commit()

        class Provider:
            name = "demo"

            async def search_items(self, brand, code, with_crosses=False):
                await asyncio.sleep(0.05)
                return [
                    Offer(brand="TOYOTA", code="TEST", price=100, amount=10, offer_key=f"offer-{i}")
                    for i in range(1, 4)
                ]

        pricing = PricingService(Provider(), timedelta(minutes=30), PricePolicy())
        form = CheckoutForm("delivery", "Test", "+79000000000", address="Тестовая улица, 1")

        async def place(customer_id):
            async with factory() as session:
                customer = await session.get(Customer, customer_id)
                try:
                    snapshot = cart_version(await get_cart_items(session, customer, None))
                    return await checkout(
                        session, customer, form, pricing, confirmed_version=snapshot
                    )
                except CartError:
                    return None

        # This service-level checkout only creates the local order. The fake
        # dispatcher below is the sole caller of create_order in this check.
        with patch.object(get_settings(), "supplier_orders_enabled", True):
            results = await asyncio.gather(place(1), place(1))
            assert sum(result is not None for result in results) == 1, (
                "Expected exactly one successful checkout for two concurrent requests"
            )
            results = await asyncio.gather(place(2), place(3))
        assert all(result is not None for result in results)
        async with factory() as session:
            orders = (await session.scalars(select(Order))).all()
            assert len(orders) == 3 and len({order.number for order in orders}) == 3
            assert all(order.total == Decimal("240.00") for order in orders)
            assert await session.scalar(select(func.count(CartItem.id))) == 0
        await concurrent_add_and_search(factory)
        await check_search_pool(factory)
        await concurrent_dispatch(factory, orders[0].id)
        print(
            "PostgreSQL: owner/guest atomic add, cache publication, supplier dispatch verified; duplicate checkout serialized; concurrent customers have unique order numbers; prices verified."
        )
    finally:
        if test_engine is not None:
            await test_engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


if __name__ == "__main__":
    asyncio.run(main())
