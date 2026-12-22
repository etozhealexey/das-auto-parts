"""Журнал виден менеджеру. Произвольные поля аудита остаются в БД."""

from sqlalchemy import select

from app.models import OrderItem
from crm.models import Audit
from tests import test_crm as support
from tests.helpers import shop_post

client = support.client
crm = support.crm
db_sessionmaker = support.db_sessionmaker
checkout_provider = support.checkout_provider


def test_audit_manager_only(client):
    assert client.get("/crm/audit", follow_redirects=False).status_code == 303
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert client.get("/crm/audit").status_code == 403


def test_changes_stay_in_history_after_item_deletion(crm, db_sessionmaker):
    order = support.make_order(crm)
    assert support.line(crm, order).status_code == 200
    item = support.query(
        db_sessionmaker, lambda s: s.scalar(select(OrderItem.id).where(OrderItem.order_id == order))
    )
    for action in ("save", "delete"):
        response = support.post(
            crm,
            f"/crm/orders/{order}/lines/{item}",
            {
                "version": support.version(crm, order),
                "line_action": action,
                "price": "120.35",
                "cost": "50.00",
                "qty": "5",
            },
        )
        assert response.status_code == 200
    response = crm.get(f"/crm/audit?entity={order}&action=order.line.edit&actor=1")
    assert response.status_code == 200
    body = response.text
    for value in (
        "TEST-1",
        "2 → 5",
        "100.01 → 120.35",
        "40.00 → 50.00",
        "Удаление позиции",
        f'href="/crm/orders/{order}"',
    ):
        assert value in body
    assert "TEST-1" not in crm.get("/crm/audit?actor=2").text
    assert "TEST-1" not in crm.get("/crm/audit?action=order.create").text
    assert "TEST-1" not in crm.get("/crm/audit?entity=9999").text


def test_no_free_text_from_audit_and_filters_paginate(crm, db_sessionmaker):
    async def insert(session):
        for num in range(52):
            session.add(
                Audit(
                    actor_id=1,
                    action="tbank.release",
                    entity=str(num + 1),
                    details={
                        "bank_reference": "sensitive",
                        "reason": "token-value",
                        "amount": 12345,
                    },
                )
            )
        await session.commit()

    support.query(db_sessionmaker, insert)
    response = crm.get("/crm/audit?action=tbank.release")
    assert response.status_code == 200
    assert "sensitive" not in response.text and "token-value" not in response.text
    assert "123.45" in response.text
    assert 'href="/crm/orders/52"' in response.text
    assert 'href="/crm/orders/1"' not in response.text
    assert 'href="/crm/orders/1"' in crm.get("/crm/audit?action=tbank.release&page=2").text
    assert crm.get("/crm/audit?page=0").status_code == 422


def test_unknown_and_malformed_audit_fields_do_not_leak():
    from crm.web_audit import describe

    for action, data in (
        ("legacy", {"qty": "hidden", "code": "hidden"}),
        ("cash.create", {"kind": {}, "amount": {"comment": "hidden"}, "code": "hidden"}),
        ("order.line.edit", {"action_name": [], "qty": {"comment": "hidden"}}),
        ("tbank.release", ["hidden"]),
    ):
        result = describe(Audit(action=action, entity="1", details=data))
        assert not result[-1]
