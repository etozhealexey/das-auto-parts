"""Два поставщика с одинаковым ключом, маркой и артикулом. HTTP, SQLite и поддельные ответы."""

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import CartItem, Order, OrderItem, PriceOffer
from app.routers import cart as router
from app.services import cart
from app.services.pricing import PricePolicy, PricingService
from tests import test_cart_flow as flow
from tests import test_checkout_replace as replace
from tests.helpers import shop_post

client = flow.client
db_sessionmaker = flow.db_sessionmaker
checkout_provider = flow.checkout_provider


@pytest.fixture
def v01(client, checkout_provider, db_sessionmaker, monkeypatch):
    secondary = type(checkout_provider)()
    secondary.name = "v01"
    offer = secondary.offers[0]
    offer.price = 1000
    offer.amount = 2
    offer.supplier = "М-Партс"
    pricing = PricingService(
        checkout_provider, timedelta(minutes=30), PricePolicy(), additional_providers=(secondary,)
    )
    monkeypatch.setattr(router, "get_pricing_service", lambda: pricing)

    async def cache():
        async with db_sessionmaker.begin() as session:
            await pricing.for_provider("v01")._store(
                session, offer.code, [offer, offer.model_copy(update={"offer_key": "old"})]
            )

    asyncio.run(cache())
    return secondary


@pytest.mark.parametrize("mixed", [False, True])
def test_v01_order_never_dispatches_even_with_supplier_orders_enabled(
    client, checkout_provider, v01, db_sessionmaker, monkeypatch, mixed
):
    settings = cart.get_settings().model_copy(update={"supplier_orders_enabled": True})
    monkeypatch.setattr(cart, "get_settings", lambda: settings)

    dispatched = []

    async def track_dispatch(order_id):
        dispatched.append(order_id)

    monkeypatch.setattr(router, "send_order_by_id", track_dispatch)
    if mixed:
        flow.prepare_checkout(client)
    else:
        shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert flow.add(client, provider="v01", qty=2).status_code == 200
    response = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM, follow_redirects=False)
    assert response.status_code == 303
    assert dispatched == []
    call = ("TOYOTA", "0446533471", False)
    assert checkout_provider.calls == ([call] if mixed else [])
    assert v01.calls == [call]

    async def verify():
        async with db_sessionmaker() as session:
            order = await session.scalar(select(Order))
            assert order.supplier_status == "disabled"
            assert order.supplier_message == "Закупка вручную: заказ содержит позиции М-Партс"
            assert order.total == Decimal("7289.72" if mixed else "2400.00")
            items = (await session.scalars(select(OrderItem))).all()
            expected = {"v01": (flow.OFFER_KEY, 2, Decimal("1000.00"), Decimal("1200.00"))}
            if mixed:
                expected["demo"] = (flow.OFFER_KEY, 2, flow.SUPPLIER_PRICE, Decimal("2444.86"))
            assert {
                i.provider: (i.offer_key, i.qty, i.supplier_price, i.price) for i in items
            } == expected

    asyncio.run(verify())


def test_second_provider_failure_keeps_both_prices(client, checkout_provider, v01, db_sessionmaker):
    flow.prepare_checkout(client)
    assert flow.add(client, provider="v01", qty=2).status_code == 200
    checkout_provider.offers[0].price = 5000
    v01.error = True
    response = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM)
    assert response.status_code == 503
    assert "private supplier error" not in response.text and "М-Партс" not in response.text
    assert "7289.72 ₽" in response.text and flow.order_count(db_sessionmaker) == 0

    async def verify():
        async with db_sessionmaker() as session:
            items = (await session.scalars(select(CartItem))).all()
            assert len(items) == 2 and all(i.limits_checked_at is None for i in items)

    asyncio.run(verify())


def test_v01_replacement_cannot_merge_with_primary_or_overwrite_its_cache(
    client, checkout_provider, v01, db_sessionmaker
):
    flow.prepare_checkout(client)
    assert flow.add(client, key="old", qty=2, provider="v01").status_code == 200
    page = shop_post(client, "/checkout", data=replace.FORM)
    assert page.status_code == 409 and "М-Партс" not in page.text
    fields = replace.choose(page)
    result = shop_post(client, replace.REPLACE, data=fields)
    assert result.status_code == 200
    assert "7289.72 ₽" in result.text and flow.order_count(db_sessionmaker) == 0
    assert len(checkout_provider.calls) == 1 and len(v01.calls) == 2
    items = client.get("/api/v1/cart").json()["items"]
    assert [(i["provider"], i["offer_key"], i["qty"]) for i in items] == [
        ("demo", flow.OFFER_KEY, 2),
        ("v01", flow.OFFER_KEY, 2),
    ]

    async def verify():
        async with db_sessionmaker() as session:
            snapshots = (
                await session.scalars(
                    select(PriceOffer).where(PriceOffer.query_code.like(":checkout:%"))
                )
            ).all()
            assert [(s.provider, s.price) for s in snapshots] == [("v01", Decimal("1000.00"))]

    asyncio.run(verify())
    assert shop_post(client, replace.REPLACE, data=fields).status_code == 409
    assert (
        shop_post(client, "/checkout", data=replace.FORM, follow_redirects=False).status_code == 303
    )


def test_disabled_provider_cannot_use_another_sources_matching_key(
    client, v01, checkout_provider, db_sessionmaker, monkeypatch
):
    flow.prepare_checkout(client)
    assert flow.add(client, provider="v01", qty=2).status_code == 200
    primary = PricingService(checkout_provider, timedelta(minutes=30), PricePolicy())
    monkeypatch.setattr(router, "get_pricing_service", lambda: primary)
    page = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM)
    assert page.status_code == 409 and "источник предложения изменился" in page.text
    assert not replace.choices(page) and flow.order_count(db_sessionmaker) == 0
    assert not v01.calls and len(checkout_provider.calls) == 1
    assert flow.add(client, provider="v01", key="old").status_code == 409


def test_foreign_provider_offers_are_neither_purchasable_nor_replacements(
    client, v01, db_sessionmaker
):
    flow.prepare_checkout(client)
    assert flow.add(client, provider="v01", qty=2).status_code == 200
    v01.offers = [
        v01.offers[0].model_copy(update={"provider": "demo", "offer_key": key})
        for key in (flow.OFFER_KEY, "new")
    ]
    page = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM, follow_redirects=False)
    assert page.status_code == 409 and "предложение больше недоступно" in page.text
    assert not replace.choices(page) and flow.order_count(db_sessionmaker) == 0


def test_changed_v01_price_requires_confirmation_and_rechecks_its_stock(
    client, v01, db_sessionmaker
):
    flow.prepare_checkout(client)
    assert flow.add(client, provider="v01", qty=2).status_code == 200
    v01.offers[0].price = 1200
    review = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM)
    assert review.status_code == 409 and "1200.00 ₽ на 1440.00 ₽" in review.text
    assert "7769.72 ₽" in review.text and flow.order_count(db_sessionmaker) == 0
    v01.offers[0].amount = 1
    blocked = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM)
    assert blocked.status_code == 409 and "доступно 1 шт., в корзине 2 шт." in blocked.text
    assert not replace.choices(blocked) and flow.order_count(db_sessionmaker) == 0
    v01.offers[0].amount = 2
    approved = shop_post(client, "/checkout", data=flow.CHECKOUT_FORM, follow_redirects=False)
    assert approved.status_code == 303 and flow.order_count(db_sessionmaker) == 1


def test_replacement_is_rejected_if_its_provider_was_disabled(
    client, checkout_provider, v01, db_sessionmaker, monkeypatch
):
    flow.prepare_checkout(client)
    assert flow.add(client, key="old", qty=2, provider="v01").status_code == 200
    review = shop_post(client, "/checkout", data=replace.FORM)
    fields = replace.choose(review)
    primary = PricingService(checkout_provider, timedelta(minutes=30), PricePolicy())
    monkeypatch.setattr(router, "get_pricing_service", lambda: primary)
    result = shop_post(client, replace.REPLACE, data=fields)
    assert result.status_code == 409 and "Источник предложения изменился" in result.text
    assert len(v01.calls) == len(checkout_provider.calls) == 1
    assert flow.order_count(db_sessionmaker) == 0
    assert client.get("/api/v1/cart").json()["items"][1]["offer_key"] == "old"


def test_v01_overflow_after_markup_cannot_enter_cart(client, v01, db_sessionmaker):
    async def raise_price():
        async with db_sessionmaker.begin() as session:
            for offer in await session.scalars(select(PriceOffer).where(PriceOffer.provider == "v01")):
                offer.price = Decimal(9_000_000_000)

    asyncio.run(raise_price())
    assert flow.add(client, provider="v01").status_code == 409
    assert client.get("/api/v1/cart").json()["count"] == 0
