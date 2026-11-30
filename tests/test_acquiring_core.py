"""Состояние тестового платежа с отдельными сессиями БД и поддельным банком."""

import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models import Customer, Order, PaymentAttempt
from app.services import acquiring
from app.services.tbank import BankPayment, TBankError


class Bank:
    terminal_key = "TESTDEMO"

    def __init__(self):
        self.inits = []
        self.states = []
        self.checks = []
        self.records = []
        self.lose_response = False

    async def init(self, order_id, amount, *, shop_order_id):
        payment = BankPayment(
            order_id,
            str(100 + len(self.inits)),
            amount,
            "NEW",
            True,
            "https://pay.tbank.ru/test/path",
            terminal_key=self.terminal_key,
        )
        self.inits.append(payment)
        self.records = [payment]
        if self.lose_response:
            raise TBankError("Нет ответа")
        return payment

    async def get_state(self, payment_id):
        self.states.append(payment_id)
        return self.records[0]

    async def check_order(self, order_id):
        self.checks.append(order_id)
        return self.records


@pytest_asyncio.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/orders.sqlite")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        customer = Customer(name="Тест", initials="Т")
        session.add(customer)
        await session.flush()
        session.add(
            Order(
                customer_id=customer.id, number="TEST-1", total=Decimal("710.02"), tbank_demo=True
            )
        )
        await session.commit()
    yield factory
    await engine.dispose()


async def start(db, bank):
    async with db() as session:
        return await acquiring.start_payment(session, await session.get(Order, 1), bank)


async def sync(db, bank):
    async with db() as session:
        await acquiring.refresh_payment(session, await session.get(Order, 1), bank)


async def notify(db, payment, bank):
    async with db() as session:
        await acquiring.apply_notification(session, payment, bank)


async def view(db):
    async with db() as session:
        return await acquiring.payment_view(session, 1)


async def test_parallel_start_resumes_one_attempt_even_after_refresh(db):
    bank = Bank()
    first, second = await asyncio.gather(start(db, bank), start(db, bank))
    assert first or second
    assert len(bank.inits) == 1
    payment = bank.inits[0]
    assert payment.amount == 71002
    assert await start(db, bank) == payment.payment_url
    await sync(db, bank)
    assert bank.states == [payment.payment_id]
    assert len(bank.inits) == 1


async def test_lost_init_does_not_open_another_attempt(db):
    bank = Bank()
    bank.lose_response = True
    with pytest.raises(TBankError):
        await start(db, bank)
    payment = bank.inits[0]
    bank.records = []
    await sync(db, bank)
    assert not (await view(db)).can_start
    assert await start(db, bank) is None
    bank.records = [payment, replace(payment, payment_id="98765")]
    with pytest.raises(acquiring.AcquiringError):
        await sync(db, bank)
    bank.records = [replace(payment, status="AUTHORIZED", payment_url=None)]
    await sync(db, bank)
    assert bank.checks == [payment.order_id] * 3
    assert not (await view(db)).can_start
    bank.records = [replace(payment, status="CONFIRMED", payment_url=None)]
    await sync(db, bank)
    assert "подтвержд" in (await view(db)).label.lower()
    assert len(bank.inits) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": 71001},
        {"order_id": "no-match"},
        {"payment_id": "77777"},
        {"terminal_key": "OTHERDEMO"},
        {"status": "CONFIRMED", "success": False},
    ],
)
async def test_mismatched_notification_never_changes_state(db, changes):
    bank = Bank()
    url = await start(db, bank)
    with pytest.raises(acquiring.AcquiringError):
        await notify(db, replace(bank.inits[0], **changes), bank)
    assert (await view(db)).can_start
    assert await start(db, bank) == url


async def test_signed_notification_can_arrive_before_init_returns(db):
    class EarlyBank(Bank):
        async def init(self, *args, **kwargs):
            payment = await super().init(*args, **kwargs)
            captured = replace(payment, status="CONFIRMED", payment_url=None)
            self.records = [captured]
            await notify(db, captured, self)
            return payment

    bank = EarlyBank()
    assert await start(db, bank) is None
    assert bank.states == [bank.inits[0].payment_id]
    payment = bank.inits[0]
    for status in ("CONFIRMED", "AUTHORIZED", "REJECTED", "NEW"):
        await notify(db, replace(payment, status=status), bank)
    assert "подтвержд" in (await view(db)).label.lower()
    assert not (await view(db)).can_start
    assert len(bank.states) == 1


@pytest.mark.parametrize("status", ["REJECTED", "AUTH_FAIL"])
async def test_terminal_decline_allows_new_order_id_and_no_repeat_payment_after_refund(db, status):
    bank = Bank()
    await start(db, bank)
    failed = replace(bank.inits[0], status=status, success=False)
    await notify(db, failed, bank)
    assert (await view(db)).can_start
    await start(db, bank)
    assert len(bank.inits) == 2 and failed.order_id != bank.inits[1].order_id
    await notify(db, failed, bank)
    await notify(db, replace(bank.inits[1], status="REFUNDED"), bank)
    await notify(db, replace(bank.inits[1], status="CONFIRMED"), bank)
    assert "возврат" in (await view(db)).label.lower()
    assert await start(db, bank) is None
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentAttempt)) == 2
        assert (await session.get(Order, 1)).status == "new"


async def test_unbound_notification_checks_payment_with_bank(db):
    bank = Bank()
    bank.lose_response = True
    with pytest.raises(TBankError):
        await start(db, bank)
    payment = bank.inits[0]
    bank.records = [replace(payment, amount=1)]
    with pytest.raises(acquiring.AcquiringError):
        await notify(db, replace(payment, status="CONFIRMED"), bank)
    assert bank.states == [payment.payment_id]
    assert not (await view(db)).can_start and "подтвержд" not in (await view(db)).label.lower()


async def test_changes_to_order_total_and_non_demo_or_closed_order_block_start(db):
    bank = Bank()
    await start(db, bank)
    async with db() as session:
        order = await session.get(Order, 1)
        order.total = Decimal("710.01")
        await session.commit()
    with pytest.raises(acquiring.AcquiringError):
        await notify(db, replace(bank.inits[0], status="CONFIRMED"), bank)
    with pytest.raises(acquiring.AcquiringError):
        await start(db, bank)
    for demo, status in ((True, "cancelled"), (False, "new")):
        async with db() as session:
            order = await session.get(Order, 1)
            order.tbank_demo, order.status, order.total = demo, status, Decimal("710.02")
            await session.commit()
        with pytest.raises(acquiring.AcquiringError):
            await start(db, bank)
        assert not (await view(db)).can_start
    assert len(bank.inits) == 1


async def test_certain_init_failure_allows_explicit_retry_and_preserves_attempt(db):
    from app.services.tbank import TBankInitNotSent

    class DisconnectedBank(Bank):
        terminal_key = "TYPODEMO"

        async def init(self, *args, **kwargs):
            raise TBankInitNotSent("Нет соединения")

    with pytest.raises(TBankInitNotSent):
        await start(db, DisconnectedBank())
    state = await view(db)
    assert state.can_start and state.action_label == "Повторить тестовую оплату"
    bank = Bank()
    assert await start(db, bank) == bank.inits[0].payment_url
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentAttempt)) == 2


@pytest.mark.parametrize("status", ["PREAUTHORIZING", "PAY_CHECKING", "CONFIRM_CHECKING"])
async def test_pending_bank_authorization_allows_status_checks_only(db, status):
    bank = Bank()
    await start(db, bank)
    bank.records = [replace(bank.inits[0], status=status)]
    await sync(db, bank)
    state = await view(db)
    assert state.can_refresh and not state.can_start
    assert await start(db, bank) is None
    assert len(bank.inits) == 1
