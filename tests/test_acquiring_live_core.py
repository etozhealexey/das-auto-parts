"""Проверяем проводки и конфликтующие операции на сохранённом заказе с сайта."""

import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.models import Customer, Order, OrderItem, Payment
from app.services import acquiring
from crm import finance
from crm.models import CashAccount, CashEntry
from tests import test_acquiring_core as fixtures
from tests.test_acquiring_core import Bank, notify, start, sync

db = fixtures.db


class LiveBank(Bank):
    terminal_key = "LIVE123"
    is_live = True

    def prepare_receipt(
        self, *, items, email, phone, amount, customer_name, customer_inn, single_receipt
    ):
        assert not single_receipt
        assert sum(i.total for i in items) * 100 == amount
        return {"email": email, "Items": [{"PaymentMethod": "full_prepayment"}]}

    async def init(self, *args, receipt, **kwargs):
        assert receipt["email"] == "customer@example.test"
        return await super().init(*args, **kwargs)


@pytest_asyncio.fixture
async def regular(db):
    async with db() as session:
        order = await session.get(Order, 1)
        order.tbank_demo = False
        order.status = "confirmed"
        customer = await session.get(Customer, 1)
        customer.email = "customer@example.test"
        session.add_all(
            [
                CashAccount(id=2, name="Карта", balance=0),
                CashAccount(id=3, name="Банк", balance=0),
                OrderItem(
                    order_id=1,
                    provider="site",
                    brand="Brand",
                    code="1",
                    name="Деталь",
                    price=Decimal("355.01"),
                    supplier_price=300,
                    qty=2,
                ),
            ]
        )
        await session.commit()
    return db


async def check_ledger(db, amounts):
    async with db() as session:
        payments = (await session.scalars(select(Payment).order_by(Payment.id))).all()
        entries = (await session.scalars(select(CashEntry).order_by(CashEntry.id))).all()
        assert [p.amount for p in payments] == amounts
        assert [e.payment_id for e in entries] == [p.id for p in payments]
        assert all(e.order_id == 1 and e.actor_id is None for e in entries)
        assert all(p.manager_id is None and p.customer_id == 1 for p in payments)
        assert all(e.account_id == 3 and e.kind == "income" for e in entries)
        assert [e.amount for e in entries] == amounts
        assert (await session.get(CashAccount, 3)).balance == sum(amounts)
        assert (await session.get(CashAccount, 2)).balance == 0


async def test_only_confirmed_books_once_including_parallel_callbacks(regular):
    bank = LiveBank()
    await asyncio.gather(start(regular, bank), start(regular, bank))
    assert len(bank.inits) == 1
    payment = bank.inits[0]
    await notify(regular, replace(payment, status="AUTHORIZED"), bank)
    await check_ledger(regular, [])
    paid = replace(payment, status="CONFIRMED")
    bank.records = [paid]
    await asyncio.gather(notify(regular, paid, bank), sync(regular, bank))
    await notify(regular, payment, bank)
    await check_ledger(regular, [Decimal("710.02")])
    assert await start(regular, bank) is None


async def manual(db, *, linked, amount="100"):
    async with db() as session:
        data = {"amount": amount, "account_id": 2, "reference": "ПКО", "article": "Оплата"}
        if linked:
            data["order_id"] = "1"
        await finance.record(session, await session.get(Customer, 1), data, 1)
        await session.commit()


@pytest.mark.parametrize("linked", [True, False])
async def test_existing_manual_settlement_excludes_live_charge(regular, linked):
    await manual(regular, linked=linked)
    bank = LiveBank()
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)
    assert not bank.inits


@pytest.mark.parametrize("linked", [True, False])
async def test_pending_bank_payment_conflicts_with_manual_settlement(regular, linked):
    bank = LiveBank()
    await start(regular, bank)
    with pytest.raises(HTTPException) as error:
        await manual(regular, linked=linked)
    assert error.value.status_code == 409
    await check_ledger(regular, [])


async def test_ledger_preserves_confirmed_charge_across_refund_events_and_manual_correction(
    regular,
):
    bank = LiveBank()
    await start(regular, bank)
    payment = bank.inits[0]
    refund = replace(payment, status="PARTIAL_REFUNDED", amount=1000)
    # Запоздавшее подтверждение прихода после возврата всё равно отражает поступление.
    await notify(regular, refund, bank)
    await notify(regular, replace(payment, status="CONFIRMED"), bank)
    await notify(regular, refund, bank)
    await check_ledger(regular, [Decimal("710.02")])
    async with regular() as session:
        view = await acquiring.payment_view(session, 1, live=True)
        assert "сверка" in view.label and not view.can_start and view.needs_refund_review
        manager = await session.get(Customer, 1)
        posted = await session.scalar(select(CashEntry))
        with pytest.raises(HTTPException) as exc:
            await finance.reverse(session, manager, posted.id, "Сторно")
        assert exc.value.status_code == 409
        await finance.record(
            session,
            manager,
            {
                "kind": "expense",
                "order_id": 1,
                "amount": "10",
                "account_id": 3,
                "reference": "Выписка-1",
                "article": "Возврат через банк",
            },
            customer_id=1,
        )
        await session.commit()
    await notify(regular, refund, bank)
    async with regular() as session:
        assert (await session.get(CashAccount, 3)).balance == Decimal("700.02")
        assert sorted(await session.scalars(select(Payment.amount))) == [
            Decimal(-10),
            Decimal("710.02"),
        ]
    assert await start(regular, bank) is None


async def test_explicitly_reversed_manual_payment_does_not_block_order(regular):
    await manual(regular, linked=True)
    async with regular() as session:
        cash = await session.scalar(select(CashEntry))
        await finance.reverse(session, await session.get(Customer, 1), cash.id, "Исправление")
        await session.commit()
    assert await start(regular, LiveBank())


async def test_prior_debt_for_other_order_does_not_increase_amount(regular):
    async with regular() as session:
        session.add(Order(customer_id=1, number="OLD", total=2000, supplier="crm"))
        await session.commit()
    bank = LiveBank()
    await start(regular, bank)
    assert bank.inits[0].amount == 71002


async def test_lost_init_and_signed_early_confirmation_are_idempotent(regular):
    from app.services.tbank import TBankError

    bank = LiveBank()
    bank.lose_response = True
    with pytest.raises(TBankError):
        await start(regular, bank)
    assert await start(regular, bank) is None
    paid = replace(bank.inits[0], status="CONFIRMED")
    bank.records = [paid]
    await asyncio.gather(notify(regular, paid, bank), sync(regular, bank))
    await check_ledger(regular, [Decimal("710.02")])


async def test_changed_live_total_never_resumes_stale_form_but_books_actual_money(regular):
    bank = LiveBank()
    await start(regular, bank)
    async with regular() as session:
        (await session.get(Order, 1)).total = Decimal("710.01")
        await session.commit()
    async with regular() as session:
        view = await acquiring.payment_view(session, 1, live=True)
        assert not view.can_start and "Сумма заказа изменилась" in view.label
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)
    paid = replace(bank.inits[0], status="CONFIRMED")
    with pytest.raises(acquiring.AcquiringError):
        await notify(regular, replace(paid, amount=71001), bank)
    await check_ledger(regular, [])
    await notify(regular, paid, bank)
    await check_ledger(regular, [Decimal("710.02")])


async def test_active_attempt_and_returns_share_order_lock(regular):
    from app.models import ReturnRequest
    from app.services.returns import create_request
    from crm import orders, return_credits

    bank = LiveBank()
    await start(regular, bank)
    async with regular() as session:
        order, meta = await orders.get_order(session, 1, lock=True)
        with pytest.raises(HTTPException) as denied:
            await orders.save_order(
                session,
                await session.get(Customer, 1),
                order,
                meta,
                {"version": "0", "status": "cancelled"},
            )
        assert denied.value.status_code == 409 and "Т-Банк" in denied.value.detail
        await session.rollback()
        order = await session.get(Order, 1)
        order.status = "shipped"
        await session.commit()
        request = await create_request(session, 1, 1, "0" * 32, "Проверка", "", {1: 1})
        request.status = "approved"
        await session.commit()
        with pytest.raises(HTTPException) as denied:
            await return_credits.receive(session, await session.get(Customer, 1), request.id, {})
        assert denied.value.status_code == 409 and "Т-Банк" in denied.value.detail
        assert await session.scalar(select(ReturnRequest.id)) == request.id
    await notify(regular, replace(bank.inits[0], status="REJECTED"), bank)
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)


async def test_mode_manual_orders_and_unposted_money(regular):
    bank = LiveBank()
    async with regular() as session:
        order = await session.get(Order, 1)
        order.supplier = "crm"
        await session.commit()
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)
    async with regular() as session:
        order = await session.get(Order, 1)
        order.supplier = "site"
        await session.commit()
        await finance.record(
            session,
            await session.get(Customer, 1),
            {
                "amount": 100,
                "customer_id": 1,
                "order_id": 1,
                "account_id": 2,
                "reference": "Касса",
                "article": "До сверки",
            },
        )
        await session.commit()
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, Bank())
    assert not bank.inits


async def test_manual_expense_correction_is_allowed_after_online_receipt(regular):
    bank = LiveBank()
    await start(regular, bank)
    await notify(regular, replace(bank.inits[0], status="CONFIRMED"), bank)
    async with regular() as session:
        manager = await session.get(Customer, 1)
        expense = await finance.record(
            session,
            manager,
            {
                "kind": "expense",
                "order_id": 1,
                "amount": "10",
                "account_id": 3,
                "reference": "Ошибка",
                "article": "Возврат",
            },
            customer_id=1,
        )
        await session.commit()
        await finance.reverse(session, manager, expense.id, "Неверный расход")
        await session.commit()
        assert (await session.get(CashAccount, 3)).balance == Decimal("710.02")


async def test_cannot_consume_reserved_amount_with_manual_payment_on_another_order(regular):
    async with regular() as session:
        session.add(Order(customer_id=1, number="B", total=100))
        await session.commit()
    await start(regular, LiveBank())
    async with regular() as session:
        manager = await session.get(Customer, 1)
        data = {
            "order_id": 2,
            "amount": "810.02",
            "account_id": 2,
            "reference": "ПКО",
            "article": "Оплата",
        }
        with pytest.raises(HTTPException) as rejected:
            await finance.record(session, manager, data, customer_id=1)
        assert rejected.value.status_code == 409
        await finance.record(session, manager, {**data, "amount": "100"}, customer_id=1)
        await session.commit()
        assert (await session.get(CashAccount, 2)).balance == Decimal(100)


async def test_prepayment_form_blocks_handover_until_bank_finishes(regular):
    from crm import orders

    bank = LiveBank()
    await start(regular, bank)
    async with regular() as session:
        order, meta = await orders.get_order(session, 1, lock=True)
        data = {"version": "0", "status": "shipped", "start": "2026-11-30T12:00"}
        manager = await session.get(Customer, 1)
        with pytest.raises(HTTPException) as denied:
            await orders.save_order(session, manager, order, meta, data)
        assert denied.value.status_code == 409 and "Т-Банк" in denied.value.detail
        await session.rollback()
    await notify(regular, replace(bank.inits[0], status="CONFIRMED"), bank)
    async with regular() as session:
        order, meta = await orders.get_order(session, 1, lock=True)
        await orders.save_order(session, await session.get(Customer, 1), order, meta, data)
        await session.commit()
        assert order.status == "shipped"


async def test_card_payment_blocks_if_other_orders_charge_would_become_reserved_credit(regular):
    from crm import orders

    async with regular() as session:
        other = Order(customer_id=1, number="B", total=100)
        session.add(other)
        await session.flush()
        manager = await session.get(Customer, 1)
        await finance.record(
            session,
            manager,
            {
                "order_id": other.id,
                "amount": "100",
                "account_id": 2,
                "reference": "Иной заказ",
                "article": "Оплата",
            },
            customer_id=1,
        )
        await session.commit()
    await start(regular, LiveBank())
    async with regular() as session:
        order, meta = await orders.get_order(session, 2, lock=True)
        with pytest.raises(HTTPException) as denied:
            await orders.save_order(
                session,
                await session.get(Customer, 1),
                order,
                meta,
                {"version": "0", "status": "cancelled", "start": "2026-11-30T12:00"},
            )
        assert denied.value.status_code == 409 and "резерв" in denied.value.detail


async def test_unknown_single_receipt_init_preserves_choice_and_never_opens_second_form(
    regular, monkeypatch
):
    from app.models import LivePaymentAttempt
    from app.services.tbank import BankPayment, TBankClient, TBankError
    from tests.test_tbank_gateway import live_config

    settings = live_config(tbank_receipt_payment_method="full_payment_on_consent")
    monkeypatch.setattr(acquiring, "get_settings", lambda: settings)
    bank = TBankClient(settings)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def lost_init(order_id, amount, *, shop_order_id, receipt):
        assert {line["PaymentMethod"] for line in receipt["Items"]} == {"full_payment"}
        calls.append(
            BankPayment(order_id, "123", amount, "CONFIRMED", True, terminal_key=bank.terminal_key)
        )
        started.set()
        await release.wait()
        raise TBankError("Ответ Init потерян")

    async def check_order(order_id):
        assert order_id == calls[0].order_id
        return calls

    monkeypatch.setattr(bank, "init", lost_init)
    monkeypatch.setattr(bank, "check_order", check_order)
    async with regular() as session:
        offer = (await acquiring.payment_view(session, 1, live=True)).receipt_offer

    async def choose(choice):
        async with regular() as session:
            return await acquiring.start_payment(
                session, await session.get(Order, 1), bank, receipt_choice=choice
            )

    assert offer.needs_confirmation
    first = asyncio.create_task(choose(offer.action))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with regular() as session:
            attempt = (await session.scalars(select(LivePaymentAttempt))).one()
            assert (
                attempt.receipt_consent_text
                == "При оплате картой я соглашаюсь получить один чек полного расчёта."
            )
            assert attempt.created_at
            assert attempt.payment_id is None and attempt.receipt_method == "full_payment"
        for duplicate in (offer.action, "prepayment/1/0", None):
            with pytest.raises(acquiring.ReceiptChoiceChanged):
                await choose(duplicate)
    finally:
        release.set()
        with pytest.raises(TBankError):
            await first
    async with regular() as session:
        view = await acquiring.payment_view(session, 1, live=True)
        assert not view.can_start and view.can_refresh
    await sync(regular, bank)
    await notify(regular, calls[0], bank)
    assert len(calls) == 1
    await check_ledger(regular, [Decimal("710.02")])


async def test_cash_on_delivery_blocks_new_or_resumed_charge_and_preserves_bank_confirmation(regular):
    bank = LiveBank()
    async with regular() as session:
        order = await session.get(Order, 1)
        order.payment_method = "cash_on_delivery"
        await session.commit()
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)
    assert not bank.inits
    async with regular() as session:
        order = await session.get(Order, 1)
        order.payment_method = "online_card"
        await session.commit()
    assert await start(regular, bank)
    async with regular() as session:
        order = await session.get(Order, 1)
        order.payment_method = "cash_on_delivery"
        await session.commit()
        view = await acquiring.payment_view(session, order.id, live=True)
        assert not view.can_start and view.can_refresh
    with pytest.raises(acquiring.AcquiringError):
        await start(regular, bank)
    (payment,) = bank.inits
    paid = replace(payment, status="CONFIRMED")
    bank.records = [paid]
    await sync(regular, bank)
    await notify(regular, paid, bank)
    await check_ledger(regular, [Decimal("710.02")])
