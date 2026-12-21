"""Сверка потерянного Init в CRM с имитацией банка и уведомлений магазина."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import Customer, LivePaymentAttempt, Payment
from app.services import acquiring, tbank_accounting
from app.services.tbank import BankPayment, TBankClient, TBankError
from crm.models import Audit, CashEntry
from tests import test_live_payment_flow as shop
from tests.helpers import shop_post
from tests.test_account import promote
from tests.test_crm import form, pay, query, save
from tests.test_tbank_gateway import live_config

client = shop.client
db_sessionmaker = shop.db_sessionmaker
checkout_provider = shop.checkout_provider
live_bank = shop.live_bank

DETAIL = "/crm/orders/1"
RELEASE = DETAIL + "/payments/tbank/reconcile"
REFRESH = "/orders/1/payments/tbank/refresh"


@pytest.fixture
def lost(client, live_bank, db_sessionmaker, monkeypatch):
    state = {"calls": [], "payments": []}

    async def respond(self, method, fields):
        state["calls"].append(method)
        if method == "Init":
            assert "init" not in state, "Открыта вторая оплата"
            state["init"] = fields
            raise TBankError("Ответ потерян")
        original = state["init"]
        result = {
            "TerminalKey": self.terminal_key,
            "OrderId": original["OrderId"],
            "Success": True,
            "ErrorCode": "0",
        }
        if method == "GetState":
            assert fields["PaymentId"] == "123456789"
            return {
                **result,
                "PaymentId": fields["PaymentId"],
                "Amount": original["Amount"],
                "Status": state.get("status", "CONFIRMED"),
            }
        assert method == "CheckOrder" and fields["OrderId"] == original["OrderId"]
        if state.get("timeout"):
            raise TBankError("Внутренние данные Т-Банка")
        return {**result, "Payments": state["payments"]}

    monkeypatch.setattr(TBankClient, "_post", respond)
    shop.ordinary_order(client)
    assert shop.begin(client) == "/orders/1?payment_issue=start"
    promote(db_sessionmaker)
    return state


def age_attempt(factory):
    async def age(session):
        attempt = await session.get(LivePaymentAttempt, 1)
        attempt.created_at = datetime.now(UTC) - timedelta(hours=2)
        await session.commit()

    query(factory, age)


def release_form(client, lost):
    return {
        **form(client, DETAIL),
        "bank_order_id": lost["init"]["OrderId"],
        "bank_reference": "Обращение 12345",
        "confirmed_absent": "yes",
    }


def pending(factory):
    return query(factory, lambda s: s.scalar(tbank_accounting.pending_attempts()))


def test_empty_checks_do_not_release_without_manager_and_bank_evidence(
    client, lost, db_sessionmaker
):
    age_attempt(db_sessionmaker)
    for _ in range(2):
        assert shop.START not in shop_post(client, REFRESH).text
    assert pending(db_sessionmaker) == 1
    assert pay(client, order_id=1).status_code == 409
    assert save(client, 1, status="cancelled").status_code == 409
    page = client.get(DETAIL).text
    assert RELEASE in page and lost["init"]["OrderId"] in page
    data = release_form(client, lost)
    for _ in range(2):
        response = client.post(RELEASE, data=data, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == DETAIL
    assert lost["calls"] == ["Init", "CheckOrder", "CheckOrder", "CheckOrder"]
    assert pending(db_sessionmaker) is None
    assert RELEASE not in client.get(DETAIL).text
    detail = client.get("/orders/1").text
    assert "Онлайн-оплата остановлена" in detail and shop.START not in detail
    assert shop.begin(client) == "/orders/1"
    assert save(client, 1, status="cancelled").status_code == 200

    async def verify(session):
        row = (await session.scalars(select(Audit).where(Audit.action == "tbank.release"))).one()
        assert row.actor_id == 1 and row.entity == "1"
        assert row.details["bank_order_id"] == data["bank_order_id"]
        assert row.details["bank_reference"] == data["bank_reference"]
        assert row.details["amount"] == lost["init"]["Amount"]
        assert await session.scalar(select(Payment.id)) is None

    query(db_sessionmaker, verify)


def test_late_notification_after_release_never_reopens_checkout_and_books_once(
    client, lost, db_sessionmaker
):
    age_attempt(db_sessionmaker)
    assert client.post(RELEASE, data=release_form(client, lost)).status_code == 200
    assert pay(client, order_id=1).status_code == 200
    lost["status"] = "NEW"
    shop.notify_bank(client, lost["init"], "NEW")
    assert pending(db_sessionmaker) == 1
    assert shop.START not in client.get("/orders/1").text
    assert shop.begin(client).startswith("/orders/1")
    for _ in range(2):
        shop.notify_bank(client, lost["init"])
    assert "Оплата подтверждена" in client.get("/orders/1").text
    assert "Банк подтвердил платёж после снятия резерва" in client.get(DETAIL).text
    assert pay(client, order_id=1).status_code == 409
    assert pending(db_sessionmaker) is None

    async def verify(session):
        entries = (await session.scalars(select(CashEntry).where(CashEntry.account_id == 3))).all()
        assert len(entries) == 1 and entries[0].amount * 100 == lost["init"]["Amount"]
        assert len((await session.scalars(select(Payment))).all()) == 2

    query(db_sessionmaker, verify)


def test_release_requires_manager_csrf_exact_attempt_evidence_and_age(
    client, lost, db_sessionmaker, monkeypatch
):
    data = release_form(client, lost)
    assert RELEASE not in client.get(DETAIL).text
    assert client.post(RELEASE, data=data).status_code == 409
    age_attempt(db_sessionmaker)
    for field, value, code in [
        ("csrf", "", 403),
        ("confirmed_absent", "no", 422),
        ("bank_reference", "  ", 422),
        ("bank_order_id", "foreign", 409),
    ]:
        assert client.post(RELEASE, data={**data, field: value}).status_code == code
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "tbank_terminal_key", "different")
        assert client.post(RELEASE, data=data).status_code == 409
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "tbank_live_enabled", False)
        patch.setattr(get_settings(), "tbank_demo_enabled", True)
        assert client.post(RELEASE, data=data).status_code == 409

    async def revoke(session):
        (await session.get(Customer, 1)).is_manager = False
        await session.commit()

    query(db_sessionmaker, revoke)
    assert client.post(RELEASE, data=data).status_code == 403
    assert lost["calls"] == ["Init"] and pending(db_sessionmaker) == 1


def test_recheck_timeout_conflicts_and_real_payment_cannot_remove_reserve(
    client, lost, db_sessionmaker
):
    age_attempt(db_sessionmaker)
    data = release_form(client, lost)
    lost["timeout"] = True
    failed = client.post(RELEASE, data=data)
    assert failed.status_code == 503 and "Внутренние данные" not in failed.text
    lost["timeout"] = False
    state = {
        "PaymentId": "123456789",
        "Status": "NEW",
        "Amount": lost["init"]["Amount"],
        "Success": True,
    }
    for payments in [[state, state], [{**state, "Amount": 1}], [state]]:
        lost["payments"] = payments
        assert client.post(RELEASE, data=data).status_code == 409
        assert pending(db_sessionmaker) == 1
    assert RELEASE not in client.get(DETAIL).text
    assert shop.START not in client.get("/orders/1").text
    assert client.post(RELEASE, data=data).status_code == 409
    assert lost["calls"] == ["Init"] + ["CheckOrder"] * 4


@pytest.mark.parametrize("event", ["CONFIRMED", "revoked"])
def test_callback_or_revoked_role_during_check_cannot_be_overwritten(
    client, lost, db_sessionmaker, monkeypatch, event
):
    age_attempt(db_sessionmaker)

    async def check(self, order_id):
        async with db_sessionmaker() as session:
            if event == "revoked":
                (await session.get(Customer, 1)).is_manager = False
                await session.commit()
            else:
                payment = BankPayment(
                    order_id,
                    "123456789",
                    lost["init"]["Amount"],
                    event,
                    True,
                    terminal_key=self.terminal_key,
                )
                await acquiring.apply_notification(session, payment, self)
        return []

    monkeypatch.setattr(TBankClient, "check_order", check)
    reply = client.post(RELEASE, data=release_form(client, lost))
    assert reply.status_code == (403 if event == "revoked" else 409)
    assert (
        query(
            db_sessionmaker,
            lambda s: s.scalar(select(Audit.id).where(Audit.action == "tbank.release")),
        )
        is None
    )
    if event == "CONFIRMED":
        assert "Оплата подтверждена" in client.get("/orders/1").text
        assert query(db_sessionmaker, lambda s: s.scalar(select(Payment.id)))
    else:
        assert pending(db_sessionmaker) == 1


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"OrderId": "foreign"},
        {"TerminalKey": "different"},
        {"OrderId": None},
        {"ErrorCode": "500"},
        {"PaymentId": "123"},
        {"Payments": [{"PaymentId": "123"}]},
    ],
)
async def test_only_correlated_live_check_order_335_can_confirm_absence(change):
    settings = live_config()
    result = {
        "OrderId": "attempt",
        "TerminalKey": settings.tbank_terminal_key,
        "Success": False,
        "ErrorCode": "335",
        **change,
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=result))
    bank = TBankClient(settings, transport=transport)
    if not change:
        assert await bank.check_order("attempt") == []
    else:
        with pytest.raises(TBankError):
            await bank.check_order("attempt")


def test_late_init_url_is_discarded_even_when_response_arrives_after_release(
    client, live_bank, db_sessionmaker, monkeypatch
):
    shop.ordinary_order(client)
    promote(db_sessionmaker)
    attempt = {}

    async def delayed_init(self, order_id, amount, **kwargs):
        attempt["init"] = {"OrderId": order_id}
        await asyncio.to_thread(age_attempt, db_sessionmaker)
        data = await asyncio.to_thread(release_form, client, attempt)
        result = await asyncio.to_thread(client.post, RELEASE, data=data)
        assert result.status_code == 200 and "Онлайн-оплата остановлена" in result.text
        return BankPayment(
            order_id, "123456789", amount, "NEW", True, shop.FORM, terminal_key=self.terminal_key
        )

    async def empty(self, order_id):
        assert order_id == attempt["init"]["OrderId"]
        return []

    monkeypatch.setattr(TBankClient, "init", delayed_init)
    monkeypatch.setattr(TBankClient, "check_order", empty)
    assert shop.begin(client) == "/orders/1"
    assert pending(db_sessionmaker) == 1
    assert shop.begin(client) == "/orders/1"
    assert "Не платите повторно" in client.get("/orders/1").text
    assert pay(client, order_id=1).status_code == 409


@pytest.mark.parametrize("with_amount", [True, False])
@pytest.mark.parametrize("field", ["OrderId", "TerminalKey"])
def test_check_order_rejects_mismatched_nested_identity(
    client, lost, db_sessionmaker, with_amount, field
):
    age_attempt(db_sessionmaker)
    entry = {
        "PaymentId": "123456789",
        "Status": "REJECTED",
        "Success": False,
        field: "foreign",
    }
    if with_amount:
        entry["Amount"] = lost["init"]["Amount"]
    lost["payments"] = [entry]
    reply = client.post(RELEASE, data=release_form(client, lost))
    assert reply.status_code == 503
    assert "GetState" not in lost["calls"]
    assert pending(db_sessionmaker) == 1
    assert pay(client, order_id=1).status_code == 409


@pytest.mark.parametrize("bank_status", ["REJECTED", "REFUNDED"])
def test_unbound_notification_and_bank_state_commit_together(
    client, lost, db_sessionmaker, bank_status
):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    age_attempt(db_sessionmaker)
    assert client.post(RELEASE, data=release_form(client, lost)).status_code == 200
    lost["status"] = bank_status
    snapshots = []

    def committed(session):
        for row in session.identity_map.values():
            if isinstance(row, LivePaymentAttempt) and row.payment_id is not None:
                snapshots.append((row.status, row.booked_payment_id is not None))

    event.listen(Session, "after_commit", committed)
    try:
        shop.notify_bank(client, lost["init"])
    finally:
        event.remove(Session, "after_commit", committed)
    expected = "REFUNDED" if bank_status == "REFUNDED" else "CONFIRMED"
    assert snapshots == [(expected, True)]
    assert shop.START not in client.get("/orders/1").text
    assert shop.begin(client).startswith("/orders/1")


@pytest.mark.parametrize("initial", ["CONFIRMED", "REFUNDED", "PARTIAL_REFUNDED", "NEW"])
def test_check_order_without_amount_must_not_lose_settlement(
    client, lost, db_sessionmaker, initial
):
    age_attempt(db_sessionmaker)
    lost["payments"] = [{"PaymentId": "123456789", "Status": initial, "Success": True}]
    lost["status"] = "REJECTED"
    response = client.post(RELEASE, data=release_form(client, lost))
    if initial == "NEW":
        assert response.status_code == 409
        assert pending(db_sessionmaker) is None
    else:
        assert response.status_code == 503
        assert pending(db_sessionmaker) == 1
        assert shop.START not in client.get("/orders/1").text
        assert pay(client, order_id=1).status_code == 409
