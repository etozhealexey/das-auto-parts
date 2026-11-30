"""Тестовое оформление видно в CRM отдельно от реальных денег и закупок."""

from decimal import Decimal

from sqlalchemy import select

from app.models import Order
from app.services.settlements import statement
from app.services.supplier_orders import awaiting_dispatch
from tests import test_crm as fixtures
from tests.test_crm import line, make_order, pay, post, query, save

crm = fixtures.crm
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def test_demo_order_is_visible_but_never_dispatched_or_booked(crm, db_sessionmaker):
    order_id = make_order(crm)
    assert line(crm, order_id).status_code == 200
    assert save(crm, order_id).status_code == 200

    async def mark_demo(session):
        order = await session.get(Order, order_id)
        order.tbank_demo = True
        # Даже ошибочно выставленный статус очереди не разрешает тестовую закупку.
        order.supplier_status = "queued"
        await session.commit()

    query(db_sessionmaker, mark_demo)

    async def state(session):
        statement_data = await statement(session, 1)
        queued = await session.scalar(select(Order.id).where(awaiting_dispatch()))
        return statement_data["balance"], statement_data["account_orders"], queued

    assert query(db_sessionmaker, state) == (Decimal(0), [], None)
    path = f"/crm/orders/{order_id}"
    assert "Тестовая оплата" in crm.get("/crm/orders").text
    for suffix in ("", "?dialog=1"):
        page = crm.get(path + suffix)
        assert page.status_code == 200
        assert "Тестовая оплата" in page.text and "TEST-1" in page.text
        assert "Принять оплату" not in page.text
    assert post(crm, path + "/documents", {"kind": "invoice", "version": "0"}).status_code == 409
    assert pay(crm, order_id=str(order_id)).status_code == 422
    assert crm.get(f"/orders/{order_id}/return").status_code == 404
    assert post(
        crm, f"/orders/{order_id}/return", {"reason": "Возврат", "qty_1": "1"}
    ).status_code in (404, 409)
