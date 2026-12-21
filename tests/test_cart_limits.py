"""Количество в корзине и ограничение чека до создания заказа."""

import asyncio

import pytest
from sqlalchemy import select, update

from app.config import get_settings
from app.models import CartItem, PriceOffer
from tests import test_cart_flow as flow
from tests.helpers import shop_post

client = flow.client
db_sessionmaker = flow.db_sessionmaker
checkout_provider = flow.checkout_provider


def test_update_enforces_stock_and_pack_without_losing_item(client, db_sessionmaker):
    item = flow.add(client, qty=2).json()["items"][0]

    async def pack():
        async with db_sessionmaker.begin() as session:
            await session.execute(update(PriceOffer).values(packing=2))

    asyncio.run(pack())
    for qty, text in [(10, "доступно 8"), (3, "кратно 2")]:
        values = {"item_id": item["id"], "qty": qty}
        response = shop_post(client, "/cart/update", json=values)
        assert response.status_code == 409
        assert text in response.json()["detail"].lower()
        form = shop_post(client, "/cart/update", data=values)
        assert form.status_code == 409 and text in form.text.lower()
        assert 'action="/cart/update"' in form.text
        assert client.get("/api/v1/cart").json()["count"] == 2

    values = {"item_id": item["id"], "qty": 8}
    assert shop_post(client, "/cart/update", json=values).json()["count"] == 8
    assert shop_post(client, "/cart/update", json={**values, "qty": 0}).json()["count"] == 0


def test_removed_offer_cannot_increase_but_can_be_removed(client, db_sessionmaker):
    item = flow.add(client, qty=2).json()["items"][0]

    async def expire():
        async with db_sessionmaker.begin() as session:
            await session.execute(update(PriceOffer).values(offer_key="another"))

    asyncio.run(expire())
    values = {"item_id": item["id"], "qty": 3}
    assert shop_post(client, "/cart/update", json=values).status_code == 409
    assert shop_post(client, "/cart/update", json={**values, "qty": 0}).json()["count"] == 0


@pytest.mark.parametrize("size, mode", [(100, "tbank"), (101, "tbank"), (101, "external")])
def test_receipt_limit_preserves_cart_and_allows_cash(
    client, db_sessionmaker, checkout_provider, monkeypatch, size, mode
):
    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_live_enabled", True)
    monkeypatch.setattr(settings, "tbank_receipt_mode", mode)
    flow.prepare_checkout(client, qty=1)

    async def fill():
        async with db_sessionmaker.begin() as session:
            first = await session.scalar(select(CartItem))
            for n in range(1, size):
                offer = checkout_provider.offers[0].model_copy(update={"offer_key": f"test-{n}"})
                checkout_provider.offers.append(offer)
                session.add(
                    CartItem(
                        customer_id=first.customer_id,
                        provider=first.provider,
                        offer_key=offer.offer_key,
                        brand=first.brand,
                        code=first.code,
                        name=first.name,
                        price=first.price,
                        qty=1,
                        supplier_price=first.supplier_price,
                        delivery_time=first.delivery_time,
                    )
                )

    asyncio.run(fill())
    fields = {**flow.CHECKOUT_FORM, "payment_method": "online_card"}
    result = shop_post(client, "/checkout", data=fields, follow_redirects=False)
    if mode == "tbank" and size > 100:
        assert result.status_code == 409
        assert "100" in result.text and "наличн" in result.text
        assert not checkout_provider.calls
        assert flow.order_count(db_sessionmaker) == 0
        assert client.get("/api/v1/cart").json()["count"] == size
        fields["payment_method"] = "cash_on_delivery"
        result = shop_post(client, "/checkout", data=fields, follow_redirects=False)
    assert result.status_code == 303
    assert flow.order_count(db_sessionmaker) == 1


def test_checkout_limits_override_older_search_until_next_refresh(
    client, db_sessionmaker, checkout_provider
):
    from datetime import UTC, datetime, timedelta

    async def cache_offer(packing, seconds=0):
        async with db_sessionmaker.begin() as session:
            await session.execute(
                update(PriceOffer).values(
                    packing=packing,
                    fetched_at=datetime.now(UTC) + timedelta(seconds=seconds),
                )
            )

    asyncio.run(cache_offer(4))
    flow.prepare_checkout(client, qty=8)
    item = client.get("/api/v1/cart").json()["items"][0]
    checkout_provider.offers[0].packing = 3
    checkout_provider.offers[0].amount = 3
    result = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM)
    assert result.status_code == 409 and "доступно 3" in result.text
    values = {"item_id": item["id"], "qty": 3}
    assert shop_post(client, "/cart/update", json=values).status_code == 200
    assert shop_post(client, "/cart/update", json={**values, "qty": 4}).status_code == 409
    assert flow.add(client, qty=1).status_code == 409
    asyncio.run(cache_offer(4, seconds=60))
    assert shop_post(client, "/cart/update", json={**values, "qty": 4}).status_code == 200
