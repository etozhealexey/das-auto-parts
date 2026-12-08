"""Checkout и личный кабинет с тестовой оплатой Т-Банка через HTTP."""

import pytest

from tests import test_cart_flow as fixtures
from tests.helpers import shop_post

checkout_provider = fixtures.checkout_provider
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker


@pytest.mark.parametrize("value", ["tbank_demo", "unsupported"])
def test_unavailable_payment_method_keeps_cart(client, db_sessionmaker, value):
    fixtures.prepare_checkout(client)
    page = client.get("/checkout")
    assert 'value="cash_on_delivery" checked' in page.text
    assert 'value="tbank_demo"' not in page.text
    assert 'value="online_card"' not in page.text
    response = shop_post(
        client,
        "/checkout",
        data={**fixtures.CHECKOUT_FORM, "payment_method": value},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "Выберите доступный способ" in response.text
    assert fixtures.order_count(db_sessionmaker) == 0
    assert client.get("/api/v1/cart/count").json()["count"] == 2


@pytest.fixture
def demo_bank(monkeypatch):
    from pydantic import SecretStr

    from app.config import get_settings
    from app.services.tbank import BankPayment, TBankClient, TBankError

    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_demo_enabled", True)
    monkeypatch.setattr(settings, "tbank_terminal_key", "TESTDEMO")
    monkeypatch.setattr(settings, "tbank_password", SecretStr("unit-fixture"))
    state = {"init": [], "get_state": [], "status": "NEW", "unavailable": False}

    def payment(form_url=None):
        order_id, amount, _ = state["init"][-1]
        return BankPayment(
            order_id=order_id,
            payment_id=str(123456788 + len(state["init"])),
            amount=amount,
            status=state["status"],
            success=True,
            payment_url=form_url,
            terminal_key="TESTDEMO",
        )

    async def init(self, order_id, amount, *, shop_order_id):
        state["init"].append((order_id, amount, shop_order_id))
        if state["unavailable"]:
            raise TBankError("private provider error")
        return payment("https://pay.tbank.ru/new/test-only")

    async def get_state(self, payment_id):
        state["get_state"].append(payment_id)
        return payment()

    async def check_order(self, order_id):
        return [payment()]

    monkeypatch.setattr(TBankClient, "init", init)
    monkeypatch.setattr(TBankClient, "get_state", get_state)
    monkeypatch.setattr(TBankClient, "check_order", check_order)
    return state


def demo_checkout(client):
    return shop_post(
        client,
        "/checkout",
        data={**fixtures.CHECKOUT_FORM, "payment_method": "tbank_demo"},
        follow_redirects=False,
    )


def test_demo_price_review_and_confirmed_bank_state(client, checkout_provider, demo_bank):
    fixtures.prepare_checkout(client)
    checkout_provider.offers[0].price = 2100.01
    review = demo_checkout(client)
    assert review.status_code == 409
    assert 'value="tbank_demo" checked' in review.text
    assert demo_bank["init"] == []
    response = demo_checkout(client)
    assert response.status_code == 303
    assert response.headers["location"] == "https://pay.tbank.ru/new/test-only"
    assert len(demo_bank["init"]) == 1
    assert demo_bank["init"][0][1:] == (483002, 1)
    assert "/orders/1/return" not in client.get("/orders").text
    detail = client.get("/orders/1?Success=true&Status=CONFIRMED")
    assert detail.status_code == 200
    assert "Тестовый заказ" in detail.text
    assert "/orders/1/return" not in detail.text
    assert "/orders/1/payments/tbank/start" in detail.text
    assert "Продолжить тестовую оплату" in detail.text
    assert demo_bank["get_state"] == []
    demo_bank["status"] = "CONFIRMED"
    assert client.post("/orders/1/payments/tbank/refresh").status_code == 403
    assert demo_bank["get_state"] == []
    checked = shop_post(client, "/orders/1/payments/tbank/refresh")
    assert checked.status_code == 200
    assert "Тестовая оплата подтверждена" in checked.text
    assert "/orders/1/payments/tbank/start" not in checked.text
    assert demo_bank["get_state"] == ["123456789"]
    replay = shop_post(client, "/orders/1/payments/tbank/start", follow_redirects=False)
    assert replay.headers["location"] == "/orders/1"
    assert len(demo_bank["init"]) == 1


def test_ordinary_and_foreign_orders_cannot_start_demo_payment(client, demo_bank):
    fixtures.prepare_checkout(client)
    ordinary = shop_post(client, "/checkout", data=fixtures.CHECKOUT_FORM, follow_redirects=False)
    assert ordinary.headers["location"] == "/orders/1?created=1"
    assert (
        shop_post(client, "/orders/1/payments/tbank/start", follow_redirects=False).status_code
        == 404
    )
    fixtures.add(client)
    assert demo_checkout(client).status_code == 303
    shop_post(client, "/logout")
    shop_post(
        client,
        "/register",
        data={
            "company": "Чужая компания",
            "inn": "7800000001",
            "contact_name": "Анна",
            "email": "other@test.ru",
            "phone": "+79000000001",
            "password": "password1",
            "password2": "password1",
        },
    )
    assert client.get("/orders/2").status_code == 404
    for action in ("start", "refresh"):
        assert (
            shop_post(
                client, f"/orders/2/payments/tbank/{action}", follow_redirects=False
            ).status_code
            == 404
        )
    assert len(demo_bank["init"]) == 1
    assert not demo_bank["get_state"]


def signed_notification(order_id, **changes):
    from hashlib import sha256

    fields = {
        "TerminalKey": "TESTDEMO",
        "OrderId": order_id,
        "PaymentId": 123456789,
        "Amount": 468598,
        "Success": True,
        "Status": "CONFIRMED",
        "ErrorCode": "0",
        **changes,
    }
    signing = {**fields, "Password": "unit-fixture"}
    values = (
        str(signing[k]).lower() if isinstance(signing[k], bool) else str(signing[k])
        for k in sorted(signing)
    )
    return {**fields, "Token": sha256("".join(values).encode()).hexdigest()}


def test_signed_webhook_without_session_and_failure_paths(client, demo_bank):
    fixtures.prepare_checkout(client)
    assert demo_checkout(client).headers["location"].startswith("https://pay.tbank.ru/")
    merchant_id = demo_bank["init"][0][0]
    client.cookies.clear()
    path = "/payments/tbank/notification"
    valid = signed_notification(merchant_id)
    assert client.post(path, content=b"{broken").status_code == 400
    assert client.post(path, json={**valid, "Token": "wrong"}).status_code == 400
    for changes in ({"Amount": 468599}, {"PaymentId": 123456788}, {"OrderId": "foreign"}):
        bad = client.post(path, json=signed_notification(merchant_id, **changes))
        assert bad.status_code == 400 and bad.text != "OK"
    for _ in range(2):
        accepted = client.post(path, json=valid)
        assert accepted.status_code == 200 and accepted.text == "OK"
        assert accepted.headers["content-type"].startswith("text/plain")
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert "/orders/1/payments/tbank/start" not in client.get("/orders/1").text


def test_checkout_init_failure_keeps_order_and_allows_reconciliation(client, demo_bank):
    fixtures.prepare_checkout(client)
    demo_bank["unavailable"] = True
    response = demo_checkout(client)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/orders/1")
    page = client.get(location)
    assert page.status_code == 200
    assert "Заказ сохранён" in page.text
    assert "private provider error" not in page.text
    assert "/orders/1/payments/tbank/refresh" in page.text
    assert client.get("/api/v1/cart/count").json() == {"count": 0}
    demo_bank["status"] = "CONFIRMED"
    reconciled = shop_post(client, "/orders/1/payments/tbank/refresh")
    assert "/orders/1/payments/tbank/start" not in reconciled.text
    assert len(demo_bank["init"]) == 1


def test_created_demo_order_is_never_queued(client, db_sessionmaker, demo_bank, monkeypatch):
    import asyncio

    from app.config import get_settings
    from app.models import Order

    fixtures.prepare_checkout(client)
    monkeypatch.setattr(get_settings(), "supplier_orders_enabled", True)

    def unexpected_dispatch(*args):
        pytest.fail("Тестовый заказ попал в фоновую очередь")

    monkeypatch.setattr("app.routers.cart.send_order_by_id", unexpected_dispatch)
    assert demo_checkout(client).headers["location"].startswith("https://pay.tbank.ru/")

    async def verify_order():
        async with db_sessionmaker() as session:
            order = await session.get(Order, 1)
            assert order.tbank_demo and order.supplier_status == "disabled"
            assert order.supplier_attempts == 0

    asyncio.run(verify_order())
    assert client.post("/orders/1/payments/tbank/start").status_code == 403
    again = shop_post(client, "/orders/1/payments/tbank/start", follow_redirects=False)
    assert again.headers["location"] == "https://pay.tbank.ru/new/test-only"
    assert len(demo_bank["init"]) == 1
    monkeypatch.setattr(get_settings(), "tbank_demo_enabled", False)
    detail = client.get("/orders/1")
    assert detail.status_code == 200 and "Тестовая оплата отключена" in detail.text
    assert "/orders/1/payments/tbank/start" not in detail.text
    for action in ("start", "refresh"):
        assert (
            shop_post(
                client, f"/orders/1/payments/tbank/{action}", follow_redirects=False
            ).status_code
            == 404
        )
    assert client.post("/payments/tbank/notification", json={}).status_code == 404


def test_webhook_returns_temporary_failure_if_event_cannot_be_recorded(
    client, demo_bank, monkeypatch
):
    from sqlalchemy.exc import OperationalError

    from app.services import acquiring

    async def unavailable(*args):
        raise OperationalError(None, {}, RuntimeError("private storage error"))

    monkeypatch.setattr(acquiring, "apply_notification", unavailable)
    response = client.post("/payments/tbank/notification", json=signed_notification("TEST-1"))
    assert response.status_code == 503
    assert "OK" not in response.text and "private" not in response.text


def test_customer_retries_only_after_bank_decline(client, demo_bank):
    fixtures.prepare_checkout(client)
    assert demo_checkout(client).status_code == 303
    first_id = demo_bank["init"][0][0]
    declined = signed_notification(first_id, Status="REJECTED", Success=False, ErrorCode="1051")
    assert client.post("/payments/tbank/notification", json=declined).text == "OK"
    page = client.get("/orders/1")
    assert "Платёж не выполнен" in page.text and "Повторить тестовую оплату" in page.text
    retry = shop_post(client, "/orders/1/payments/tbank/start", follow_redirects=False)
    assert retry.headers["location"] == "https://pay.tbank.ru/new/test-only"
    assert len(demo_bank["init"]) == 2
    assert first_id != demo_bank["init"][1][0]
