"""Публичная карточка обычного заказа и оплата картой через форму банка."""

import asyncio
import re

import pytest
from sqlalchemy import select

from app.models import LivePaymentAttempt, Order, Payment
from tests import test_cart_flow as cart
from tests.helpers import shop_post
from tests.test_acquiring_flow import signed_notification

client = cart.client
checkout_provider = cart.checkout_provider
db_sessionmaker = cart.db_sessionmaker


@pytest.fixture
def live_bank(monkeypatch):
    from pydantic import SecretStr

    from app.config import get_settings
    from app.services.tbank import TBankClient

    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_live_enabled", True)
    monkeypatch.setattr(settings, "tbank_terminal_key", "UNITLIVE")
    monkeypatch.setattr(settings, "tbank_password", SecretStr("unit-fixture"))
    monkeypatch.setattr(settings, "tbank_receipt_mode", "external")
    sent = []

    async def bank_response(self, method, fields):
        assert method == "Init"
        sent.append(fields)
        return {
            "OrderId": fields["OrderId"],
            "PaymentId": str(123456788 + len(sent)),
            "Amount": fields["Amount"],
            "Status": "NEW",
            "Success": True,
            "ErrorCode": "0",
            "PaymentURL": "https://pay.tbank.ru/new/unit-test",
            "TerminalKey": "UNITLIVE",
        }

    monkeypatch.setattr(TBankClient, "_post", bank_response)
    return sent


def ordinary_order(client):
    cart.prepare_checkout(client)
    placed = shop_post(client, "/checkout", data=cart.CHECKOUT_FORM, follow_redirects=False)
    assert placed.headers["location"] == "/orders/1?created=1"


def test_existing_order_becomes_payable_and_signed_confirmation_closes_button(
    client,
    live_bank,
    monkeypatch,
):
    from app.config import get_settings

    start = "/orders/1/payments/tbank/start"
    monkeypatch.setattr(get_settings(), "tbank_live_enabled", False)
    ordinary_order(client)
    assert start not in client.get("/orders/1").text
    assert shop_post(client, start, follow_redirects=False).status_code == 404
    monkeypatch.setattr(get_settings(), "tbank_live_enabled", True)
    page = client.get("/orders/1?Success=true&Status=CONFIRMED")
    assert start in page.text and ">Оплатить<" in page.text
    assert "/orders/1/return" in page.text
    assert client.post(start).status_code == 403
    for _ in range(2):
        response = shop_post(client, start, follow_redirects=False)
        assert response.headers["location"] == "https://pay.tbank.ru/new/unit-test"
    assert len(live_bank) == 1
    order_id, amount = live_bank[0]["OrderId"], live_bank[0]["Amount"]
    monkeypatch.setattr(get_settings(), "tbank_accept_new_payments", False)
    assert start not in client.get("/orders/1").text
    assert (
        shop_post(client, start, follow_redirects=False)
        .headers["location"]
        .startswith("/orders/1?")
    )
    signed = signed_notification(order_id, TerminalKey="UNITLIVE", Amount=amount)
    webhook = "/payments/tbank/notification"
    bad = client.post(webhook, json={**signed, "Token": "invalid"})
    assert bad.status_code == 400
    for _ in range(2):
        reply = client.post(webhook, json=signed)
        assert reply.status_code == 200 and reply.text == "OK"
    detail = client.get("/orders/1")
    assert "Оплата подтверждена" in detail.text
    assert start not in detail.text
    assert "/orders/1/return" in detail.text


def test_customer_cannot_pay_another_customers_order(client, live_bank):
    ordinary_order(client)
    shop_post(client, "/logout")
    shop_post(
        client,
        "/register",
        data={
            "company": "Тест",
            "inn": "7800000001",
            "contact_name": "Анна",
            "email": "other@test.ru",
            "phone": "+79000000001",
            "password": "password1",
            "password2": "password1",
        },
    )
    for action in ("start", "refresh"):
        route = f"/orders/1/payments/tbank/{action}"
        assert shop_post(client, route, follow_redirects=False).status_code == 404
    assert live_bank == []


def test_receipt_from_order_reaches_bank_init(client, live_bank, monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    for name, value in {
        "tbank_receipt_mode": "tbank",
        "tbank_receipt_payment_method": "full_prepayment",
        "tbank_receipt_ffd": "1.2",
        "tbank_receipt_taxation": "usn_income",
        "tbank_receipt_tax": "none",
    }.items():
        monkeypatch.setattr(settings, name, value)
    ordinary_order(client)
    response = shop_post(client, "/orders/1/payments/tbank/start", follow_redirects=False)
    assert response.headers["location"] == "https://pay.tbank.ru/new/unit-test"
    (payment,) = live_bank
    receipt = payment["Receipt"]
    assert receipt["Email"] == "demo@test.ru"
    assert receipt["FfdVersion"] == "1.2"
    (line,) = receipt["Items"]
    assert line["MeasurementUnit"] == "шт"
    assert line["Quantity"] == 2 and line["Amount"] == line["Price"] * 2 == payment["Amount"]
    assert line["PaymentMethod"] == "full_prepayment" and line["Tax"] == "none"


@pytest.fixture
def receipt_choice(live_bank, monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    for name, value in {
        "tbank_receipt_mode": "tbank",
        "tbank_receipt_payment_method": "full_payment_on_consent",
        "tbank_receipt_ffd": "1.2",
        "tbank_receipt_taxation": "usn_income",
        "tbank_receipt_tax": "none",
    }.items():
        monkeypatch.setattr(settings, name, value)
    return live_bank


START = "/orders/1/payments/tbank/start"
FORM = "https://pay.tbank.ru/new/unit-test"
SINGLE = "Оплатить с одним чеком"
STANDARD = "Оплатить с чеком предоплаты"


def choice_on_page(client, label):
    page = client.get("/orders/1").text
    choice = re.search(
        rf'<button[^>]+name="receipt_choice" value="([^"]+)"[^>]*>{label}</button>', page
    )
    assert choice, f"Действие «{label}» недоступно"
    return choice[1]


def begin(client, choice=None):
    data = {"receipt_choice": choice} if choice is not None else {}
    return shop_post(client, START, data=data, follow_redirects=False).headers["location"]


def notify_bank(client, inputs, status="CONFIRMED"):
    event = signed_notification(
        inputs["OrderId"], TerminalKey="UNITLIVE", Amount=inputs["Amount"], Status=status
    )
    assert client.post("/payments/tbank/notification", json=event).text == "OK"


@pytest.mark.parametrize(
    ("action", "method"),
    [(SINGLE, "full_payment"), (STANDARD, "full_prepayment"), (None, "full_prepayment")],
)
def test_receipt_choice_before_bank_and_confirmed_receipt_in_crm(
    client, receipt_choice, db_sessionmaker, action, method
):
    from tests.test_account import promote

    ordinary_order(client)
    page = client.get("/orders/1").text
    choice = choice_on_page(client, action) if action else None
    assert SINGLE in page and STANDARD in page
    assert begin(client, choice) == FORM
    (fields,) = receipt_choice
    assert {line["PaymentMethod"] for line in fields["Receipt"]["Items"]} == {method}
    assert fields["Receipt"]["FfdVersion"] == "1.2"
    assert fields["Receipt"]["Taxation"] == "usn_income"
    assert fields["Receipt"]["Items"][0]["Tax"] == "none"
    notify_bank(client, fields)
    notify_bank(client, fields)
    assert START not in client.get("/orders/1").text

    async def verify():
        async with db_sessionmaker() as session:
            attempt = (await session.scalars(select(LivePaymentAttempt))).one()
            assert attempt.order_id == 1 and attempt.created_at and attempt.receipt_method == method
            if action == SINGLE:
                assert attempt.receipt_consent_text in page
                assert "соглашаюсь" in attempt.receipt_consent_text
            else:
                assert attempt.receipt_consent_text is None
            assert attempt.booked_payment_id == (await session.scalars(select(Payment.id))).one()
            assert (await session.get(Order, 1)).status == "new"

    asyncio.run(verify())
    promote(db_sessionmaker)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    crm_page = client.get("/crm/orders/1").text
    closing = "При передаче товара оформите чек зачёта предоплаты."
    assert (closing in crm_page) == (method == "full_prepayment")
    assert ("Закрывающий чек при передаче товара не требуется." in crm_page) == (
        method == "full_payment"
    )


def test_old_link_and_confirmation_keep_their_receipt_after_switch(
    client, receipt_choice, monkeypatch, db_sessionmaker
):
    from app.config import get_settings

    ordinary_order(client)
    settings = get_settings()
    stale_choice = choice_on_page(client, SINGLE)
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_prepayment")
    assert begin(client, stale_choice) != FORM and not receipt_choice
    assert begin(client) == FORM
    (old,) = receipt_choice
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_payment_on_consent")
    assert SINGLE not in client.get("/orders/1").text
    assert begin(client, stale_choice) != FORM
    assert begin(client, choice_on_page(client, "Продолжить оплату")) == FORM
    notify_bank(client, old)
    assert begin(client, stale_choice) != FORM and len(receipt_choice) == 1

    async def verify():
        async with db_sessionmaker() as session:
            attempt = (await session.scalars(select(LivePaymentAttempt))).one()
            assert (
                attempt.receipt_method == "full_prepayment" and attempt.receipt_consent_text is None
            )

    asyncio.run(verify())


def test_retry_after_rejection_requires_new_choice_and_survives_policy_rollback(
    client, receipt_choice, monkeypatch
):
    from app.config import get_settings

    ordinary_order(client)
    assert begin(client, "full_payment") != FORM and not receipt_choice
    single = choice_on_page(client, SINGLE)
    both = [single, choice_on_page(client, STANDARD)]
    assert begin(client, both) != FORM and not receipt_choice
    assert begin(client, single) == FORM
    resume = choice_on_page(client, "Продолжить оплату")
    for choice in (None, choice_on_page(client, "Продолжить оплату")):
        result = begin(client, choice)
        assert (result == FORM) == (choice is not None)
    notify_bank(client, receipt_choice[0], status="REJECTED")
    for stale in (single, resume):
        assert begin(client, stale) != FORM and len(receipt_choice) == 1
    assert begin(client, choice_on_page(client, SINGLE)) == FORM
    monkeypatch.setattr(get_settings(), "tbank_receipt_payment_method", "full_payment")
    assert begin(client, choice_on_page(client, "Продолжить оплату")) == FORM
    assert len(receipt_choice) == 2


@pytest.mark.parametrize("status", ["PARTIAL_REFUNDED", "REFUNDED", "REVERSED"])
def test_crm_preserves_original_receipt_after_refund_without_instruction_to_close(
    client, receipt_choice, db_sessionmaker, monkeypatch, status
):
    from app.config import get_settings
    from tests.test_account import promote

    ordinary_order(client)
    assert begin(client, choice_on_page(client, STANDARD)) == FORM
    (fields,) = receipt_choice
    notify_bank(client, fields)
    notify_bank(client, fields, status=status)
    monkeypatch.setattr(get_settings(), "tbank_live_enabled", False)
    promote(db_sessionmaker)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    page = client.get("/crm/orders/1").text
    assert "Платёж Т-Банка №123456789" in page and "Чек предоплаты." in page
    assert "При передаче товара оформите чек зачёта предоплаты." not in page
    assert "Сверьте возврат или отмену по этому платежу с данными кассы." in page
