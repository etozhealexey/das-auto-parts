"""Кэш предложений и корзина через реальные маршруты магазина."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.config import get_settings
from app.models import PriceOffer
from app.services.pricing.service import EMPTY_MARKER
from tests import test_cart_flow as flow
from tests.helpers import shop_post

client = flow.client
db_sessionmaker = flow.db_sessionmaker
checkout_provider = flow.checkout_provider


def offer(query, key, *, days, provider="demo", amount=8):
    return PriceOffer(
        provider=provider,
        query_code=query,
        brand="TOYOTA",
        code="0446533471",
        offer_key=key,
        price=flow.SUPPLIER_PRICE,
        amount=amount,
        fetched_at=datetime.now(UTC) - timedelta(days=days),
    )


async def cleanup(factory, **options):
    from scripts.cleanup_price_offers import cleanup as run

    return await run(factory.kw["bind"], pause=0, **options)


async def inventory(factory):
    async with factory() as session:
        return (
            await session.execute(
                select(PriceOffer.provider, PriceOffer.query_code, PriceOffer.offer_key).order_by(
                    PriceOffer.id
                )
            )
        ).all()


@pytest.mark.parametrize("signed_in", [False, True])
def test_cleanup_preserves_cart_quantity_and_checkout(client, db_sessionmaker, signed_in):
    if signed_in:
        shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    item = flow.add(client, qty=2).json()["items"][0]

    async def exercise():
        async with db_sessionmaker.begin() as s:
            await s.execute(
                update(PriceOffer).values(fetched_at=datetime.now(UTC) - timedelta(days=60))
            )
            s.add_all(
                [
                    offer("DISCARD", flow.OFFER_KEY, days=30, provider="other"),
                    offer("EMPTY", EMPTY_MARKER, days=10),
                    offer("OTHER", None, days=12),
                    offer("FRESH", "current", days=2),
                ]
            )
        assert await cleanup(db_sessionmaker, batch_size=1) == 3
        assert await cleanup(db_sessionmaker, batch_size=1) == 0
        assert await inventory(db_sessionmaker) == [
            ("demo", "0446533471", flow.OFFER_KEY),
            ("demo", "FRESH", "current"),
        ]

    asyncio.run(exercise())
    result = shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 3})
    assert result.status_code == 200 and result.json()["count"] == 3
    if not signed_in:
        shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert client.get("/api/v1/cart").json()["count"] == 3
    response = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM, follow_redirects=False)
    assert response.status_code == 303
    assert flow.order_count(db_sessionmaker) == 1
    assert asyncio.run(cleanup(db_sessionmaker, batch_size=1)) == 1


def test_empty_generation_does_not_resurrect_stale_offer(client, db_sessionmaker):
    item = flow.add(client, qty=2).json()["items"][0]

    async def exercise():
        async with db_sessionmaker.begin() as s:
            await s.execute(
                update(PriceOffer).values(fetched_at=datetime.now(UTC) - timedelta(days=40))
            )
            s.add(offer("0446533471", EMPTY_MARKER, days=30))
        assert await cleanup(db_sessionmaker, batch_size=1) == 0
        assert len(await inventory(db_sessionmaker)) == 2

    asyncio.run(exercise())
    assert (
        shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 3}).status_code == 409
    )
    assert (
        shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 0}).status_code == 200
    )
    assert asyncio.run(cleanup(db_sessionmaker, batch_size=1)) == 2


def test_ttl_and_run_limit(db_sessionmaker, monkeypatch):
    monkeypatch.setattr(get_settings(), "price_cache_ttl_minutes", 10 * 24 * 60)

    async def exercise():
        async with db_sessionmaker.begin() as s:
            s.add_all(
                [offer("LIVE", "cached", days=8)]
                + [offer(str(n), "old", days=20) for n in range(5)]
            )
        assert await cleanup(db_sessionmaker, batch_size=2, max_rows=3) == 3
        assert await cleanup(db_sessionmaker, batch_size=2) == 2
        assert ("demo", "LIVE", "cached") in await inventory(db_sessionmaker)

    asyncio.run(exercise())


def test_last_slot_skips_protected_row_in_same_batch(client, db_sessionmaker):
    flow.add(client, qty=2)

    async def exercise():
        async with db_sessionmaker.begin() as s:
            await s.execute(
                update(PriceOffer).values(fetched_at=datetime.now(UTC) - timedelta(days=40))
            )
            s.add(offer("DISCARD", "unused", days=30))
        assert await cleanup(db_sessionmaker, batch_size=2, max_rows=1) == 1
        assert await inventory(db_sessionmaker) == [("demo", "0446533471", flow.OFFER_KEY)]

    asyncio.run(exercise())


def test_merged_history_does_not_pin_offers(client, db_sessionmaker):
    from app.models import CartItem

    flow.add(client, qty=2)

    async def exercise():
        async with db_sessionmaker.begin() as s:
            await s.execute(
                update(PriceOffer).values(fetched_at=datetime.now(UTC) - timedelta(days=40))
            )
            await s.execute(update(CartItem).values(merged_into_id=1234))
        assert await cleanup(db_sessionmaker) == 1
        assert await inventory(db_sessionmaker) == []

    asyncio.run(exercise())
