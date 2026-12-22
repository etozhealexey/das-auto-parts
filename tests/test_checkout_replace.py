"""Замена недоступной позиции на оформлении. Только поддельный поставщик и SQLite."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import CartItem, Order, OrderItem, PriceOffer
from tests import test_cart_flow as flow
from tests.helpers import shop_post

client = flow.client
db_sessionmaker = flow.db_sessionmaker
checkout_provider = flow.checkout_provider

FORM = {
    **flow.CHECKOUT_FORM,
    "contact_name": "Ирина",
    "comment": "Позвонить перед доставкой",
    "payment_method": "cash_on_delivery",
}
NEW_KEY = "internal-replacement-key"
REPLACE = "/checkout/replace"


def alternative(provider, **changes):
    return provider.offers[0].model_copy(
        update={
            "offer_key": NEW_KEY,
            "brand": "Toyota",
            "code": "04465-33471",
            "price": 1837.52,
            "delivery_time": datetime(2026, 11, 4, 9, tzinfo=UTC),
            "delivery_time_max": datetime(2026, 11, 6, 9, tzinfo=UTC),
            "supplier": "Закрытое название",
            "is_stock": True,
            "packing": 2,
            **changes,
        }
    )


def choices(response):
    return re.findall(r'name="replacement" value="([^"]+)"', response.text)


def version(response):
    return re.search(r'name="cart_version" value="([^"]+)"', response.text)[1]


def choose(response):
    (token,) = choices(response)
    return {**FORM, "cart_version": version(response), "replacement": token}


def review(client, provider):
    flow.prepare_checkout(client)
    provider.offers = [alternative(provider)]
    response = shop_post(client, "/checkout", data=FORM)
    assert response.status_code == 409
    return response


def check_fields(response):
    assert all(
        FORM[key] in response.text for key in ("contact_name", "phone", "address", "comment")
    )
    assert 'value="cash_on_delivery" checked' in response.text
    for private in (
        NEW_KEY,
        flow.OFFER_KEY,
        "Закрытое название",
        "1837.52",
        "private supplier error",
    ):
        assert private not in response.text
    assert response.headers["cache-control"] == "private, no-store"


def test_replacement_shows_new_terms_and_requires_separate_confirmation(
    client, checkout_provider, db_sessionmaker
):
    page = review(client, checkout_provider)
    assert 'formaction="/checkout/replace"' in page.text
    assert page.text.index("Подтвердить заказ") < page.text.index('formaction="/checkout/replace"')
    assert "2205.02 ₽" in page.text and "05.11.2026 – 07.11.2026" in page.text
    assert "4889.72 ₽" in page.text
    check_fields(page)
    assert client.get("/api/v1/cart").json()["items"][0]["offer_key"] == flow.OFFER_KEY
    fields = choose(page)
    result = shop_post(client, REPLACE, data=fields, follow_redirects=False)
    assert result.status_code == 200 and "Заказ пока не оформлен" in result.text
    assert version(result) != version(page)
    assert "4410.04 ₽" in result.text and "05.11.2026 – 07.11.2026" in result.text
    assert "4889.72 ₽" not in result.text and not choices(result)
    check_fields(result)
    assert len(checkout_provider.calls) == 2 and all(
        not call[2] for call in checkout_provider.calls
    )
    assert flow.order_count(db_sessionmaker) == 0
    assert shop_post(client, REPLACE, data=fields).status_code == 409
    assert (
        shop_post(client, "/checkout", data={**FORM, "cart_version": version(page)}).status_code
        == 409
    )
    assert flow.order_count(db_sessionmaker) == 0
    approved = shop_post(
        client, "/checkout", data={**FORM, "cart_version": version(result)}, follow_redirects=False
    )
    assert approved.status_code == 303 and approved.headers["location"].startswith("/orders/")

    async def verify():
        async with db_sessionmaker() as session:
            order = await session.scalar(select(Order))
            item = await session.scalar(select(OrderItem))
            assert order.total == Decimal("4410.04") and order.payment_method == "cash_on_delivery"
            assert order.contact_name == FORM["contact_name"] and order.comment == FORM["comment"]
            assert item.offer_key == NEW_KEY and item.qty == 2
            assert (
                item.supplier_price == Decimal("1837.52") and item.supplier == "Закрытое название"
            )

    asyncio.run(verify())


@pytest.mark.parametrize("reason", ["missing", "packing", "stock", "currency", "price"])
def test_only_unique_matching_fulfillable_alternatives(client, checkout_provider, reason):
    flow.prepare_checkout(client)
    old = checkout_provider.offers[0]
    valid = alternative(checkout_provider)
    duplicate = valid.model_copy(update={"offer_key": "ambiguous"})
    variants = [
        {"brand": "OTHER"},
        {"code": "OTHER"},
        {"offer_key": None},
        {"amount": 1},
        {"packing": 3},
        {"currency": "USD"},
        {"price": 0},
        {"price": float("inf")},
        {"price": float("nan")},
        {"cross_type": 1},
        {"price": 0.001},
        {"price": 0.0045},
    ]
    checkout_provider.offers = [
        valid,
        duplicate,
        duplicate,
        *[
            valid.model_copy(update={"offer_key": f"bad{i}", **fields})
            for i, fields in enumerate(variants)
        ],
    ]
    if reason != "missing":
        change = {
            "packing": {"packing": 3},
            "stock": {"amount": 1},
            "currency": {"currency": "USD"},
            "price": {"price": 0},
        }[reason]
        checkout_provider.offers.append(old.model_copy(update=change))
    page = shop_post(client, "/checkout", data=FORM)
    assert page.status_code == 409 and len(choices(page)) == 1
    assert shop_post(client, REPLACE, data=choose(page)).status_code == 200
    assert client.get("/api/v1/cart").json()["items"][0]["offer_key"] == NEW_KEY


@pytest.mark.parametrize(
    "change", ["stock", "packing", "price", "date", "key", "original", "error", "tamper"]
)
def test_replacement_rechecks_choice_and_keeps_original_on_failure(
    client, checkout_provider, db_sessionmaker, change
):
    old = checkout_provider.offers[0]
    fields = choose(review(client, checkout_provider))
    selected = checkout_provider.offers[0]
    if change == "price":
        selected.price += 1
    elif change == "date":
        selected.delivery_time += timedelta(days=1)
    elif change == "stock":
        selected.amount = 1
    elif change == "packing":
        selected.packing = 3
    elif change == "key":
        selected.offer_key = "substitute"
    elif change == "original":
        checkout_provider.offers.append(old)
    elif change == "error":
        checkout_provider.error = True
    else:
        fields["replacement"] += "а"
    result = shop_post(client, REPLACE, data=fields, follow_redirects=False)
    assert result.status_code == (503 if change == "error" else 409)
    check_fields(result)
    (item,) = client.get("/api/v1/cart").json()["items"]
    assert item["qty"] == 2 and item["offer_key"] == flow.OFFER_KEY
    assert flow.order_count(db_sessionmaker) == 0


def test_replacement_is_bound_to_session_version_and_csrf(
    client, checkout_provider, db_sessionmaker
):
    fields = choose(review(client, checkout_provider))
    assert client.post(REPLACE, data=fields).status_code == 403
    (item,) = client.get("/api/v1/cart").json()["items"]
    assert shop_post(client, "/cart/remove", data={"item_id": item["id"]}).status_code == 200
    assert flow.add(client, qty=4).status_code == 200
    assert shop_post(client, REPLACE, data=fields).status_code == 409
    fields["cart_version"] = version(client.get("/checkout"))
    assert shop_post(client, REPLACE, data=fields).status_code == 409
    assert client.get("/api/v1/cart").json()["count"] == 4
    shop_post(client, "/logout")
    guest = shop_post(client, REPLACE, data=fields, follow_redirects=False)
    assert guest.status_code == 303 and guest.headers["location"] == "/login?next=%2Fcheckout"
    assert flow.order_count(db_sessionmaker) == 0


def test_new_offer_allows_quantity_change_without_replacing_search_cache(
    client, checkout_provider, db_sessionmaker
):
    page = review(client, checkout_provider)
    assert shop_post(client, REPLACE, data=choose(page)).status_code == 200
    (item,) = client.get("/api/v1/cart").json()["items"]
    for qty, status in [(3, 409), (10, 409), (4, 200)]:
        result = shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": qty})
        assert result.status_code == status

    async def check():
        async with db_sessionmaker() as session:
            original = await session.scalar(
                select(PriceOffer).where(PriceOffer.offer_key == flow.OFFER_KEY)
            )
            assert original is not None
            cart = await session.scalar(select(CartItem))
            assert cart.is_stock and cart.qty == 4 and cart.checked_packing == 2

    asyncio.run(check())


def add_second(client, factory, key=NEW_KEY, qty=2):
    async def cache_offer():
        async with factory.begin() as session:
            original = await session.scalar(
                select(PriceOffer).where(PriceOffer.offer_key == flow.OFFER_KEY)
            )
            session.add(
                PriceOffer(
                    provider="demo",
                    query_code=original.query_code,
                    fetched_at=original.fetched_at,
                    brand=original.brand,
                    code=original.code,
                    price=1800,
                    amount=999,
                    offer_key=key,
                )
            )

    asyncio.run(cache_offer())
    assert flow.add(client, key=key, qty=qty).status_code == 200


@pytest.mark.parametrize(
    "stock,packing,qty,allowed",
    [
        (4, 2, 2, True),
        (3, 2, 2, False),
        (6, 2, 3, False),
        (2000, 1, 998, False),
    ],
)
def test_existing_offer_counts_combined_quantity(
    client, checkout_provider, db_sessionmaker, stock, packing, qty, allowed
):
    flow.prepare_checkout(client)
    add_second(client, db_sessionmaker, qty=qty)
    checkout_provider.offers = [alternative(checkout_provider, amount=stock, packing=packing)]
    page = shop_post(client, "/checkout", data=FORM)
    assert page.status_code == 409 and bool(choices(page)) == allowed
    before = client.get("/api/v1/cart").json()["items"]
    assert len(before) == 2 and flow.order_count(db_sessionmaker) == 0
    if allowed:
        result = shop_post(client, REPLACE, data=choose(page))
        assert result.status_code == 200 and "8820.08 ₽" in result.text
        assert client.get("/api/v1/cart").json()["items"] == [{**before[1], "qty": 4}]
        assert flow.order_count(db_sessionmaker) == 0


def test_replacement_is_bound_to_specific_row(client, checkout_provider, db_sessionmaker):
    flow.prepare_checkout(client)
    add_second(client, db_sessionmaker, key="also-unavailable")
    checkout_provider.offers = [alternative(checkout_provider)]
    page = shop_post(client, "/checkout", data=FORM)
    first, second = choices(page)
    assert first != second
    fields = {**FORM, "cart_version": version(page)}
    assert (
        shop_post(client, REPLACE, data={**fields, "replacement": [first, second]}).status_code
        == 409
    )
    wrong = first.split(".")[0] + "." + second.split(".")[1]
    assert shop_post(client, REPLACE, data={**fields, "replacement": wrong}).status_code == 409
    assert shop_post(client, REPLACE, data={**fields, "replacement": second}).status_code == 200
    items = client.get("/api/v1/cart").json()["items"]
    assert [(i["offer_key"], i["qty"]) for i in items] == [(flow.OFFER_KEY, 2), (NEW_KEY, 2)]
    assert flow.order_count(db_sessionmaker) == 0


def test_concurrent_edit_during_refresh_wins(
    client, checkout_provider, db_sessionmaker, monkeypatch
):
    fields = choose(review(client, checkout_provider))

    async def refresh(*args, **kwargs):
        async with db_sessionmaker.begin() as session:
            item = await session.scalar(select(CartItem))
            item.qty = 4
        return checkout_provider.offers

    monkeypatch.setattr(checkout_provider, "search_items", refresh)
    response = shop_post(client, REPLACE, data=fields)
    assert response.status_code == 409 and "Корзина изменилась" in response.text
    (item,) = client.get("/api/v1/cart").json()["items"]
    assert item["qty"] == 4 and item["offer_key"] == flow.OFFER_KEY
    assert flow.order_count(db_sessionmaker) == 0


def test_newer_search_can_withdraw_replacement(client, checkout_provider, db_sessionmaker):
    fields = choose(review(client, checkout_provider))
    assert shop_post(client, REPLACE, data=fields).status_code == 200
    (item,) = client.get("/api/v1/cart").json()["items"]
    assert flow.add(client, key=NEW_KEY, qty=2).status_code == 409

    async def withdraw():
        async with db_sessionmaker.begin() as session:
            session.add(
                PriceOffer(
                    provider="demo",
                    query_code="0446533471",
                    brand="",
                    code="0446533471",
                    fetched_at=datetime.now(UTC),
                    offer_key="__empty__",
                    price=0,
                    amount=0,
                )
            )

    asyncio.run(withdraw())
    result = shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 4})
    assert result.status_code == 409
    assert client.get("/api/v1/cart").json()["count"] == 2


def test_replacement_is_never_an_order_confirmation(client, checkout_provider, db_sessionmaker):
    original = checkout_provider.offers[0]
    fields = choose(review(client, checkout_provider))
    checkout_provider.offers.append(original)
    result = shop_post(client, "/checkout", data=fields, follow_redirects=False)
    assert result.status_code == 409 and flow.order_count(db_sessionmaker) == 0


@pytest.mark.parametrize("price", [0.001, 0.0045, 9_900_000_000, 4_500_000_000])
def test_bad_price_after_replacement_never_produces_an_order(
    client, checkout_provider, db_sessionmaker, price
):
    fields = choose(review(client, checkout_provider))
    assert shop_post(client, REPLACE, data=fields).status_code == 200
    checkout_provider.offers[0].price = price
    for _ in range(2):
        result = shop_post(client, "/checkout", data=FORM, follow_redirects=False)
        assert result.status_code == 409 and "4410.04 ₽" in result.text
    assert flow.order_count(db_sessionmaker) == 0


def test_total_of_individually_valid_rows_must_fit_the_order(
    client, checkout_provider, db_sessionmaker
):
    flow.prepare_checkout(client)
    add_second(client, db_sessionmaker)
    checkout_provider.offers[0].price = 2_500_000_000
    checkout_provider.offers.append(alternative(checkout_provider, price=2_500_000_000))
    for _ in range(2):
        result = shop_post(client, "/checkout", data=FORM, follow_redirects=False)
        assert result.status_code == 409 and "9209.72 ₽" in result.text
    assert flow.order_count(db_sessionmaker) == 0


def test_replacement_must_fit_new_total(client, checkout_provider, db_sessionmaker):
    flow.prepare_checkout(client)
    add_second(client, db_sessionmaker, key="other", qty=2)
    checkout_provider.offers = [
        alternative(checkout_provider, offer_key="other", price=1800, amount=2),
        alternative(checkout_provider, price=4_166_666_000),
    ]
    page = shop_post(client, "/checkout", data=FORM)
    assert page.status_code == 409 and not choices(page)


def test_refresh_between_supplier_reply_and_cart_lock_cancels_replacement(
    client, checkout_provider, db_sessionmaker, monkeypatch
):
    from app.services import cart

    fields = choose(review(client, checkout_provider))
    lock = cart._locked_checkout_items

    async def publish_then_lock(*args):
        async with db_sessionmaker.begin() as writer:
            writer.add(
                PriceOffer(
                    provider="demo",
                    query_code="0446533471",
                    brand="",
                    code="0446533471",
                    fetched_at=datetime.now(UTC),
                    offer_key="__empty__",
                    price=0,
                    amount=0,
                )
            )
        return await lock(*args)

    monkeypatch.setattr(cart, "_locked_checkout_items", publish_then_lock)
    response = shop_post(client, REPLACE, data=fields)
    assert response.status_code == 409
    check_fields(response)
    (item,) = client.get("/api/v1/cart").json()["items"]
    assert item["qty"] == 2 and item["offer_key"] == flow.OFFER_KEY
    assert flow.order_count(db_sessionmaker) == 0


@pytest.mark.parametrize("old_price,currency", [(0, "RUB"), (1500, "EUR")])
def test_fresh_replacement_supersedes_invalid_search_price(
    client, checkout_provider, db_sessionmaker, old_price, currency
):
    fields = choose(review(client, checkout_provider))

    async def cache_offer():
        async with db_sessionmaker.begin() as session:
            session.add(
                PriceOffer(
                    provider="demo",
                    query_code="0446533471",
                    brand="TOYOTA",
                    code="0446533471",
                    fetched_at=datetime.now(UTC),
                    offer_key=NEW_KEY,
                    price=old_price,
                    currency=currency,
                    amount=1,
                )
            )

    asyncio.run(cache_offer())
    assert shop_post(client, REPLACE, data=fields).status_code == 200
    (item,) = client.get("/api/v1/cart").json()["items"]
    assert (
        shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 4}).status_code == 200
    )

    async def verify_snapshot():
        async with db_sessionmaker() as session:
            fresh = await session.scalar(
                select(PriceOffer).where(
                    PriceOffer.offer_key == NEW_KEY, PriceOffer.price == Decimal("1837.52")
                )
            )
            cart = await session.scalar(select(CartItem))
            assert fresh is not None and fresh.fetched_at == cart.limits_checked_at
            assert fresh.currency == "RUB" and fresh.amount == 8 and fresh.packing == 2

    asyncio.run(verify_snapshot())
