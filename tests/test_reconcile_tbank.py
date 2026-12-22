"""Фоновый GetState работает на сохранённой попытке и штатной кассе CRM."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models import LivePaymentAttempt, Order
from app.services import acquiring, tbank_accounting
from app.services.tbank import TBankClient, TBankError
from scripts import reconcile_tbank as job
from tests import test_acquiring_live_core as fixtures
from tests.test_acquiring_live_core import LiveBank, check_ledger, notify, start
from tests.test_tbank_gateway import live_config

db = fixtures.db
regular = fixtures.regular


@pytest_asyncio.fixture
async def pending(regular):
    bank = LiveBank()
    await start(regular, bank)
    async with regular() as session:
        await session.execute(
            update(LivePaymentAttempt).values(created_at=datetime.now(UTC) - timedelta(minutes=6))
        )
        await session.commit()
    return bank


async def test_confirmed_is_booked_once_without_restarting_payment(regular, pending):
    bank = pending
    paid = replace(bank.inits[0], status="CONFIRMED")
    bank.records = [paid]
    assert (await job.reconcile(regular, bank)).checked == 1
    assert (await job.reconcile(regular, bank)).checked == 0
    await notify(regular, paid, bank)
    assert bank.states == [paid.payment_id] and not bank.checks and len(bank.inits) == 1
    await check_ledger(regular, [Decimal("710.02")])


@pytest.mark.parametrize("reply", ["NEW", "CONFIRMED", "REJECTED"])
async def test_notification_during_get_state_wins_without_holding_db_lock(
    regular, pending, monkeypatch, reply
):
    bank = pending
    paid = replace(bank.inits[0], status="CONFIRMED")

    async def delayed(payment_id):
        assert payment_id == paid.payment_id
        await notify(regular, paid, bank)
        return replace(paid, status=reply)

    monkeypatch.setattr(bank, "get_state", delayed)
    assert (await job.reconcile(regular, bank)).checked == 1
    async with regular() as session:
        assert await session.scalar(select(LivePaymentAttempt.status)) == "CONFIRMED"
    await check_ledger(regular, [Decimal("710.02")])


async def test_new_unknown_attempt_does_not_redirect_get_state_to_check_order(regular, pending):
    bank = pending
    old = bank.inits[0]
    await notify(regular, replace(old, status="REJECTED"), bank)
    bank.lose_response = True
    with pytest.raises(TBankError):
        await start(regular, bank)
    async with regular() as session:
        assert not await acquiring.recheck_payment(session, bank, 1, old.order_id, old.payment_id)
        assert await session.scalar(tbank_accounting.pending_attempts()) == 2
    assert not bank.states and not bank.checks and len(bank.inits) == 2
    await check_ledger(regular, [])


@pytest.mark.parametrize(
    "change",
    [
        {"payment_id": "999"},
        {"order_id": "wrong"},
        {"terminal_key": "wrong"},
        {"amount": 1},
        {"success": False},
    ],
)
async def test_mismatched_confirmations_cannot_book_or_release(regular, pending, change):
    bank = pending
    bank.records = [replace(bank.inits[0], status="CONFIRMED", **change)]
    assert (await job.reconcile(regular, bank)).failed == 1
    async with regular() as session:
        assert await session.scalar(tbank_accounting.pending_attempts()) == 1
        assert await session.scalar(select(LivePaymentAttempt.status)) == "NEW"
    await check_ledger(regular, [])


async def test_only_old_open_identified_live_payments_are_checked(regular):
    bank = LiveBank()
    await start(regular, bank)
    assert (await job.reconcile(regular, bank)).checked == 0
    async with regular() as session:
        attempt = await session.scalar(select(LivePaymentAttempt))
        attempt.created_at = datetime.now(UTC) - timedelta(hours=2)
        attempt.payment_id = attempt.status = attempt.payment_url = None
        await session.commit()
    assert (await job.reconcile(regular, bank)).checked == 0
    assert not bank.states and not bank.checks and len(bank.inits) == 1
    async with regular() as session:
        assert await session.scalar(tbank_accounting.pending_attempts()) == 1


async def test_declined_by_bank_ends_polling_without_init(regular, pending):
    bank = pending
    bank.records = [replace(bank.inits[0], status="DEADLINE_EXPIRED")]
    assert (await job.reconcile(regular, bank)).checked == 1
    assert (await job.reconcile(regular, bank)).checked == 0
    async with regular() as session:
        assert await session.scalar(select(LivePaymentAttempt.status)) == "DEADLINE_EXPIRED"
    assert len(bank.inits) == 1 and not bank.checks
    await check_ledger(regular, [])


async def test_live_terminal_must_match(regular, pending):
    bank = pending
    bank.is_live = False
    assert (await job.reconcile(regular, bank)).checked == 0
    bank.is_live, bank.terminal_key = True, "other"
    assert (await job.reconcile(regular, bank)).checked == 0
    assert not bank.states and not bank.checks


async def test_batch_is_bounded_and_timeout_preserves_reservation(regular, pending, monkeypatch):
    bank = pending
    async with regular() as session:
        original = await session.scalar(select(LivePaymentAttempt))
        for i in [2, 3]:
            session.add(Order(id=i, customer_id=1, number=f"B-{i}", total=710.02))
            session.add(
                LivePaymentAttempt(
                    order_id=i,
                    bank_order_id=f"bank-{i}",
                    payment_id=str(i),
                    status="NEW",
                    created_at=original.created_at,
                    amount=original.amount,
                    terminal_digest=original.terminal_digest,
                )
            )
        await session.commit()

    async def unavailable(payment_id):
        bank.states.append(payment_id)
        if len(bank.states) == 1:
            await asyncio.Event().wait()
        raise TBankError("No reply")

    monkeypatch.setattr(bank, "get_state", unavailable)
    monkeypatch.setattr(job, "ATTEMPT_TIMEOUT", 0.2)
    monkeypatch.setattr(job, "BATCH_SIZE", 2)
    assert (await asyncio.wait_for(job.reconcile(regular, bank), 2)).failed == 2
    assert len(set(bank.states)) == 2
    async with regular() as session:
        assert set(await session.scalars(tbank_accounting.pending_attempts())) == {1, 2, 3}
    await check_ledger(regular, [])


@pytest.mark.parametrize("failure", [False, True])
async def test_command_when_new_payments_paused_uses_only_get_state(
    regular, pending, monkeypatch, capsys, caplog, failure
):
    payment = pending.inits[0]
    settings = live_config(tbank_terminal_key=pending.terminal_key, tbank_accept_new_payments=False)
    calls = []

    def respond(request):
        calls.append((request.url.path, json.loads(request.content)["PaymentId"]))
        if failure:
            raise httpx.ReadTimeout("bank-data-must-stay-private")
        return httpx.Response(
            200,
            json={
                "TerminalKey": settings.tbank_terminal_key,
                "OrderId": payment.order_id,
                "PaymentId": payment.payment_id,
                "Status": "CONFIRMED",
                "Amount": payment.amount,
                "Success": True,
                "ErrorCode": "0",
            },
        )

    monkeypatch.setattr(job, "get_settings", lambda: settings)
    monkeypatch.setattr(job, "SessionLocal", regular)
    monkeypatch.setattr(job, "engine", regular.kw["bind"])
    monkeypatch.setattr(
        job, "TBankClient", lambda s: TBankClient(s, transport=httpx.MockTransport(respond))
    )
    assert await job.main() == int(failure)
    assert calls == [("/v2/GetState", payment.payment_id)]
    output = capsys.readouterr().out + caplog.text
    assert f"failed={int(failure)}" in output
    for private in [payment.order_id, settings.tbank_terminal_key, "bank-data-must-stay-private"]:
        assert private not in output
    await check_ledger(regular, [] if failure else [Decimal("710.02")])


async def test_disabled_command_skips_bank_and_database(monkeypatch):
    def unexpected(*args):
        pytest.fail("No database or bank access expected")

    monkeypatch.setattr(job, "TBankClient", unexpected)
    monkeypatch.setattr(job, "SessionLocal", unexpected)
    assert await job.main() == 0


async def test_late_payment_does_not_hide_another_pending_attempt(regular, pending):
    bank = pending
    old = bank.inits[0]
    await notify(regular, replace(old, status="REJECTED"), bank)
    await start(regular, bank)
    await notify(regular, replace(old, status="CONFIRMED"), bank)
    async with regular.begin() as session:
        await session.execute(
            update(LivePaymentAttempt).values(created_at=datetime.now(UTC) - timedelta(minutes=10))
        )
    latest = replace(bank.inits[1], status="CONFIRMED")
    bank.records = [latest]
    assert (await job.reconcile(regular, bank)).checked == 1
    assert (await job.reconcile(regular, bank)).checked == 0
    assert bank.states == [latest.payment_id]
    await check_ledger(regular, [Decimal("710.02"), Decimal("710.02")])
