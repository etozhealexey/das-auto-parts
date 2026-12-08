"""Публичная карточка обычного заказа и оплата картой через форму банка."""

import asyncio
import re
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import LivePaymentAttempt, Order, Payment
from crm.models import CashAccount, CashEntry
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


def ordinary_order(client, *, accept_at_checkout=False):
    cart.prepare_checkout(client)
    form = dict(cart.CHECKOUT_FORM)
    if accept_at_checkout:
        checkout = client.get("/checkout").text
        assert CONSENT_TEXT in checkout
        form["receipt_consent_version"] = re.search(
            r'name="receipt_consent_version" value="([^"]+)"', checkout
        )[1]
    placed = shop_post(client, "/checkout", data=form, follow_redirects=False)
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


async def test_missing_bank_account_rolls_back_confirmation_and_allows_retry(
    client, live_bank, db_sessionmaker
):
    ordinary_order(client)
    assert begin(client) == FORM
    (fields,) = live_bank
    event = signed_notification(fields["OrderId"], TerminalKey="UNITLIVE", Amount=fields["Amount"])
    webhook = "/payments/tbank/notification"
    async with db_sessionmaker() as session:
        await session.delete(await session.get(CashAccount, 3))
        await session.commit()

    assert client.post(webhook, json=event).status_code == 503
    async with db_sessionmaker() as session:
        attempt = (await session.scalars(select(LivePaymentAttempt))).one()
        assert attempt.status == "NEW" and attempt.booked_payment_id is None
        assert await session.scalar(select(Payment.id)) is None
        assert await session.scalar(select(CashEntry.id)) is None
        assert (await session.get(CashAccount, 2)).balance == 0
        session.add(CashAccount(id=3, name="Банк", balance=0))
        await session.commit()

    for _ in range(2):
        assert client.post(webhook, json=event).text == "OK"
    async with db_sessionmaker() as session:
        entry = (await session.scalars(select(CashEntry))).one()
        assert entry.account_id == 3
        assert entry.payment_id == (await session.scalars(select(Payment.id))).one()
        assert (await session.get(CashAccount, 3)).balance == Decimal(fields["Amount"]) / 100
        assert (await session.get(CashAccount, 2)).balance == 0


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
    assert client.get("/orders/1/payments/tbank/consent").status_code == 404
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
CONSENT = "/orders/1/payments/tbank/consent"
CONSENT_TEXT = "При оплате картой я соглашаюсь получить один чек полного расчёта."
CONFIRM = "Согласен, перейти к оплате"


def choice_on_page(client, label, path="/orders/1"):
    page = client.get(path).text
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


@pytest.mark.parametrize("stale", [None, "single-v1/1/0", "prepayment/1/0", "pay-single-v2/1/0"])
def test_obsolete_start_never_opens_bank_or_assumes_checkout_consent(client, receipt_choice, stale):
    ordinary_order(client)
    location = begin(client, stale)
    assert location == "/orders/1?payment_issue=choice"
    assert "Обновите карточку заказа" in client.get(location).text
    assert not receipt_choice


@pytest.mark.parametrize("accept_at_checkout", [True, False])
def test_one_button_sends_full_receipt_only_after_customer_consent(
    client, receipt_choice, db_sessionmaker, accept_at_checkout
):
    from tests.test_account import promote

    ordinary_order(client, accept_at_checkout=accept_at_checkout)
    page = client.get("/orders/1").text
    assert page.count(">Оплатить</button>") == 1
    assert "Оплата ещё не начата" not in page and "чек" not in page.lower()
    if accept_at_checkout:
        assert CONSENT not in page
        assert client.get(CONSENT, follow_redirects=False).headers["location"] == "/orders/1"
        choice = choice_on_page(client, "Оплатить")
    else:
        assert f'<form method="get" action="{CONSENT}">' in page and START not in page
        confirmation = client.get(CONSENT)
        assert confirmation.status_code == 200 and CONSENT_TEXT in confirmation.text
        assert f'action="{START}"' in confirmation.text
        choice = choice_on_page(client, CONFIRM, CONSENT)
        assert client.post(START, data={"receipt_choice": choice}).status_code == 403
    assert not receipt_choice
    assert begin(client, choice) == FORM
    (fields,) = receipt_choice
    assert {line["PaymentMethod"] for line in fields["Receipt"]["Items"]} == {"full_payment"}
    assert fields["Receipt"]["FfdVersion"] == "1.2"
    assert fields["Receipt"]["Taxation"] == "usn_income"
    assert fields["Receipt"]["Items"][0]["Tax"] == "none"
    notify_bank(client, fields)
    notify_bank(client, fields)
    assert START not in client.get("/orders/1").text

    async def verify():
        async with db_sessionmaker() as session:
            attempt = (await session.scalars(select(LivePaymentAttempt))).one()
            order = await session.get(Order, 1)
            assert order.status == "new" and order.receipt_consented_at
            assert order.receipt_consent_version == "single-v2"
            assert attempt.order_id == 1 and attempt.created_at
            assert attempt.receipt_method == "full_payment"
            assert attempt.receipt_consent_text == order.receipt_consent_text == CONSENT_TEXT
            assert attempt.booked_payment_id == (await session.scalars(select(Payment.id))).one()

    asyncio.run(verify())
    promote(db_sessionmaker)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    crm_page = client.get("/crm/orders/1").text
    assert "При передаче товара оформите чек зачёта предоплаты." not in crm_page
    assert "Закрывающий чек при передаче товара не требуется." in crm_page


def test_changed_terms_version_requires_confirmation_even_when_text_is_identical(
    client, receipt_choice, monkeypatch
):
    from app.services import acquiring

    ordinary_order(client, accept_at_checkout=True)
    old_choice = choice_on_page(client, "Оплатить")
    monkeypatch.setattr(acquiring, "CHECKOUT_RECEIPT_VERSION", "single-v3")
    assert begin(client, old_choice) == "/orders/1?payment_issue=choice" and not receipt_choice
    assert begin(client, "pay-single-v3/1/0") == "/orders/1?payment_issue=choice"
    assert CONSENT in client.get("/orders/1").text and not receipt_choice
    assert begin(client, choice_on_page(client, CONFIRM, CONSENT)) == FORM


def test_old_link_and_confirmation_keep_their_receipt_after_switch(
    client, receipt_choice, monkeypatch, db_sessionmaker
):
    from app.config import get_settings
    from tests.test_account import promote

    ordinary_order(client)
    settings = get_settings()
    stale_choice = choice_on_page(client, CONFIRM, CONSENT)
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_prepayment")
    assert begin(client, stale_choice) != FORM and not receipt_choice
    assert begin(client) == FORM
    (old,) = receipt_choice
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_payment_on_consent")
    assert CONSENT not in client.get("/orders/1").text
    assert begin(client, stale_choice) != FORM
    assert begin(client, choice_on_page(client, "Продолжить оплату")) == FORM
    assert begin(client) == FORM
    assert {line["PaymentMethod"] for line in old["Receipt"]["Items"]} == {"full_prepayment"}
    notify_bank(client, old)
    assert begin(client, stale_choice) != FORM and len(receipt_choice) == 1

    async def verify():
        async with db_sessionmaker() as session:
            attempt = (await session.scalars(select(LivePaymentAttempt))).one()
            assert (
                attempt.receipt_method == "full_prepayment" and attempt.receipt_consent_text is None
            )

    asyncio.run(verify())
    promote(db_sessionmaker)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert "При передаче товара оформите чек зачёта предоплаты." in client.get("/crm/orders/1").text


def test_retry_after_rejection_requires_new_choice_and_survives_policy_rollback(
    client, receipt_choice, monkeypatch
):
    from app.config import get_settings

    ordinary_order(client)
    assert begin(client, "full_payment") != FORM and not receipt_choice
    single = choice_on_page(client, CONFIRM, CONSENT)
    both = [single, "prepayment/1/0"]
    assert begin(client, both) != FORM and not receipt_choice
    assert begin(client, single) == FORM
    resume = choice_on_page(client, "Продолжить оплату")
    for choice in (None, choice_on_page(client, "Продолжить оплату")):
        result = begin(client, choice)
        assert (result == FORM) == (choice is not None)
    notify_bank(client, receipt_choice[0], status="REJECTED")
    for stale in (single, resume):
        assert begin(client, stale) != FORM and len(receipt_choice) == 1
    assert begin(client, choice_on_page(client, "Оплатить")) == FORM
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
    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_prepayment")
    assert begin(client) == FORM
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_payment_on_consent")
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


def test_legacy_attempt_recovers_after_bank_deadline_without_duplicate_charge(
    client, receipt_choice, monkeypatch, db_sessionmaker
):
    from app.services.tbank import TBankClient, TBankError

    ordinary_order(client, accept_at_checkout=True)
    inits = []
    calls = []
    expired = False
    form_url = "https://pay.tbank-online.com/new/unit-test"

    async def bank_response(self, method, fields):
        calls.append(method)
        if method == "Init":
            inits.append(fields)
            if len(inits) == 1:
                # The older gateway discarded the successful Init response before saving its ID.
                raise TBankError("Не удалось сохранить ответ Init")
            assert fields["OrderId"] != inits[0]["OrderId"]
            return {
                "TerminalKey": self.terminal_key,
                "OrderId": fields["OrderId"],
                "PaymentId": "200",
                "Status": "NEW",
                "Amount": fields["Amount"],
                "Success": True,
                "ErrorCode": "0",
                "PaymentURL": form_url,
            }
        original = inits[0]
        if method == "CheckOrder":
            assert fields["OrderId"] == original["OrderId"]
            return {
                "TerminalKey": self.terminal_key,
                "OrderId": fields["OrderId"],
                "Success": True,
                "ErrorCode": "0",
                "Payments": [{"PaymentId": "100", "Status": "NEW", "Success": "true"}],
            }
        assert method == "GetState" and fields["PaymentId"] == "100"
        return {
            "TerminalKey": self.terminal_key,
            "OrderId": original["OrderId"],
            "PaymentId": "100",
            "Status": "DEADLINE_EXPIRED" if expired else "NEW",
            "Success": True,
            "ErrorCode": "0",
            "Amount": original["Amount"],
        }

    monkeypatch.setattr(TBankClient, "_post", bank_response)
    choice = choice_on_page(client, "Оплатить")
    assert begin(client, choice) == "/orders/1?payment_issue=start"
    refresh = "/orders/1/payments/tbank/refresh"
    page = shop_post(client, refresh).text
    assert "Ссылка на форму недоступна" in page and START not in page
    assert begin(client, choice) != form_url and len(inits) == 1
    expired = True
    assert shop_post(client, refresh, follow_redirects=False).headers["location"] == "/orders/1"
    assert begin(client, choice_on_page(client, "Оплатить")) == form_url
    assert begin(client, choice_on_page(client, "Продолжить оплату")) == form_url
    assert calls == ["Init", "CheckOrder", "GetState", "GetState", "Init"]
    assert inits[0]["Receipt"] == inits[1]["Receipt"]

    async def verify():
        async with db_sessionmaker() as session:
            attempts = (
                await session.scalars(select(LivePaymentAttempt).order_by(LivePaymentAttempt.id))
            ).all()
            assert [(a.status, a.payment_id, a.payment_url) for a in attempts] == [
                ("DEADLINE_EXPIRED", "100", None),
                ("NEW", "200", form_url),
            ]
            assert list(await session.scalars(select(Payment.id))) == []

    asyncio.run(verify())


async def test_cash_order_has_no_receipt_confirmation_or_direct_bank_start(
    client, receipt_choice, db_sessionmaker
):
    ordinary_order(client)
    stale_choice = choice_on_page(client, CONFIRM, CONSENT)
    async with db_sessionmaker() as session:
        order = await session.get(Order, 1)
        order.payment_method = "cash_on_delivery"
        await session.commit()

    consent = client.get(CONSENT, follow_redirects=False)
    assert consent.status_code == 303 and consent.headers["location"] == "/orders/1"
    for choice in (None, stale_choice):
        assert begin(client, choice).startswith("/orders/1")
    assert not receipt_choice
    async with db_sessionmaker() as session:
        assert await session.scalar(select(LivePaymentAttempt.id)) is None
        order = await session.get(Order, 1)
        assert not order.receipt_consented_at
