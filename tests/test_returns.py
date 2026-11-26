"""Заявки на возврат без банковских операций и обращений к поставщику."""

import asyncio
import re
import secrets

import pytest
from sqlalchemy import func, select

from app.models import Customer, Order, OrderItem, Payment, ReturnRequest
from tests import test_cart_flow as fixtures
from tests.helpers import shop_post
from tests.test_account import promote, token

checkout_provider = fixtures.checkout_provider
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker


@pytest.fixture
def ordered(client, db_sessionmaker):
    fixtures.prepare_checkout(client, qty=3)
    assert shop_post(client, "/checkout", data=fixtures.CHECKOUT_FORM).status_code == 200
    return client


def values(client):
    response = client.get("/orders/1/return?fragment=1")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    html = response.text
    return {
        "csrf": re.search(r'name="csrf" value="([^"]+)"', html)[1],
        "request_key": re.search(r'name="request_key" value="([^"]+)"', html)[1],
        "qty_1": "1",
        "reason": "Не подошла деталь",
        "comment": "Упаковка сохранена",
    }


def send(client, data):
    return client.post("/orders/1/return", data=data, headers={"Accept": "application/json"})


def count(factory):
    async def read():
        async with factory() as session:
            return await session.scalar(select(func.count(ReturnRequest.id)))

    return asyncio.run(read())


def test_return_form_and_idempotent_submit_preserve_order_and_payments(ordered, db_sessionmaker):
    c = ordered
    html = c.get("/orders").text
    assert "data-return-open" in html and "Оформить возврат" in html
    assert "<dialog" not in html.split("</title>")[0]
    data = values(c)
    first = send(c, data)
    assert first.status_code == 200 and first.json()["url"] == "/returns/1?created=1"
    assert send(c, data).json() == first.json()
    assert count(db_sessionmaker) == 1
    html = c.get("/returns/1").text
    assert (
        "Не подошла деталь" in html and "Упаковка сохранена" in html and "Заявка отправлена" in html
    )
    assert "Возврат №1" in c.get("/returns").text
    from decimal import Decimal

    async def totals():
        async with db_sessionmaker() as session:
            order = await session.get(Order, 1)
            assert order.status == "new" and order.total == Decimal("7028.97")
            assert await session.scalar(select(func.count(Payment.id))) == 0

    asyncio.run(totals())


@pytest.mark.parametrize(
    "changes",
    [
        {"qty_1": "0"},
        {"qty_1": "-1"},
        {"qty_1": "1.5"},
        {"qty_1": "NaN"},
        {"qty_1": "4"},
        {"reason": ""},
        {"reason": "x" * 1001},
        {"comment": "x" * 2001},
        {"request_key": "wrong"},
    ],
)
def test_return_rejects_invalid_fields_without_saving(ordered, db_sessionmaker, changes):
    response = send(ordered, {**values(ordered), **changes})
    assert response.status_code in (409, 422)
    assert count(db_sessionmaker) == 0


def test_cumulative_quantity_and_manager_rejection_release_allowance(ordered, db_sessionmaker):
    c = ordered
    assert send(c, {**values(c), "qty_1": "2"}).status_code == 200
    assert send(c, {**values(c), "qty_1": "2"}).status_code == 409
    assert send(c, values(c)).status_code == 200
    assert count(db_sessionmaker) == 2
    assert "Все товары уже указаны" in c.get("/orders/1/return").text
    promote(db_sessionmaker)
    csrf = token(c, "/manager/returns/1")
    assert "/crm/returns" in c.get("/manager").text
    assert "DAP-10001" in c.get("/manager/returns").text
    invalid = c.post(
        "/manager/returns/1",
        data={"csrf": csrf, "request_key": secrets.token_hex(16), "status": "rejected"},
    )
    assert invalid.status_code == 422 and "Для отклонения укажите причину" in invalid.text
    assert "<form" in invalid.text and '<option value="rejected" selected>' in invalid.text
    assert (
        c.post(
            "/manager/returns/1",
            data={
                "csrf": csrf,
                "request_key": secrets.token_hex(16),
                "status": "rejected",
                "manager_comment": "Нужна другая причина",
            },
        ).status_code
        == 200
    )
    assert "Заявка отклонена" in c.get("/returns/1").text
    assert send(c, {**values(c), "qty_1": "2"}).status_code == 200
    assert (
        c.post(
            "/manager/returns/1",
            data={"csrf": csrf, "request_key": secrets.token_hex(16), "status": "approved"},
        ).status_code
        == 409
    )
    assert "В работе" in c.get("/orders/1").text


def test_approved_return_does_not_allow_the_same_quantity_again(ordered, db_sessionmaker):
    c = ordered
    assert send(c, {**values(c), "qty_1": "3"}).status_code == 200
    promote(db_sessionmaker)
    csrf = token(c, "/manager/returns/1")
    assert (
        c.post(
            "/manager/returns/1",
            data={"csrf": csrf, "request_key": secrets.token_hex(16), "status": "in_review"},
        ).status_code
        == 200
    )
    assert (
        c.post(
            "/manager/returns/1",
            data={"csrf": csrf, "request_key": secrets.token_hex(16), "status": "approved"},
        ).status_code
        == 200
    )
    assert "Возврат согласован" in c.get("/returns/1").text
    assert send(c, values(c)).status_code == 409


def test_returns_are_private_and_manager_permissions_required(ordered, db_sessionmaker):
    c = ordered
    data = values(c)
    assert send(c, data).status_code == 200

    async def other_order():
        async with db_sessionmaker() as session:
            other = Customer(name="Чужой", initials="ЧЖ", email="other@example.test")
            session.add(other)
            await session.flush()
            order = Order(customer_id=other.id, number="PRIVATE-ORDER", total=1)
            order.items.append(
                OrderItem(
                    provider="demo", brand="PRIVATE", code="P1", price=1, supplier_price=1, qty=5
                )
            )
            session.add(order)
            await session.flush()
            session.add(
                ReturnRequest(
                    customer_id=other.id,
                    order_id=order.id,
                    request_key=secrets.token_hex(16),
                    reason="PRIVATE-REASON",
                )
            )
            await session.commit()

    asyncio.run(other_order())
    for path in ("/orders/2/return", "/returns/2"):
        assert c.get(path).status_code == 404
    assert c.post("/orders/2/return", data=data).status_code == 404
    assert send(c, {**values(c), "qty_1": "0", "qty_2": "1"}).status_code == 404
    assert "PRIVATE-REASON" not in c.get("/returns").text
    for path in ("/manager/returns", "/manager/returns/1"):
        assert c.get(path).status_code == 403
    assert (
        c.post("/manager/returns/1", data={"csrf": data["csrf"], "status": "approved"}).status_code
        == 403
    )
    assert send(c, {**values(c), "csrf": "wrong"}).status_code == 403
    shop_post(c, "/logout")
    assert c.get("/orders/1/return", follow_redirects=False).status_code == 303
    assert c.get("/returns/1", follow_redirects=False).status_code == 303


def test_plain_form_errors_preserve_values_and_escape_customer_text(ordered):
    c = ordered
    data = {
        **values(c),
        "qty_1": "9",
        "reason": "<script>bad()</script>",
        "comment": "Сохранить текст",
    }
    response = c.post("/orders/1/return", data=data)
    assert response.status_code == 409 and "Сохранить текст" in response.text
    assert "<script>bad()</script>" not in response.text and "&lt;script&gt;" in response.text
    response = c.post("/orders/1/return", data={**data, "qty_1": "1"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/returns/1?created=1"


def test_cancelled_order_cannot_create_return(ordered, db_sessionmaker):
    c = ordered
    data = values(c)

    async def cancel():
        async with db_sessionmaker() as session:
            order = await session.get(Order, 1)
            order.status = "cancelled"
            await session.commit()

    asyncio.run(cancel())
    assert send(c, data).status_code == 409
    assert count(db_sessionmaker) == 0
    assert "Заказ отменён" in c.get("/orders/1/return").text


@pytest.mark.parametrize("changes", [{"qty_1": "2"}, {"reason": "Другая причина"}, {"comment": ""}])
def test_changed_return_request_needs_new_key(ordered, db_sessionmaker, changes):
    data = values(ordered)
    assert send(ordered, data).status_code == 200
    assert send(ordered, {**data, **changes}).status_code == 409
    assert send(ordered, data).status_code == 200
    assert count(db_sessionmaker) == 1
