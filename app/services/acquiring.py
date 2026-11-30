"""Тестовый эквайринг. Единственные денежные величины здесь — копейки DEMO-попытки."""

import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Order, PaymentAttempt
from app.services.tbank import BankPayment, TBankClient, TBankInitNotSent, validate_payment_url


class AcquiringError(Exception):
    """Попытка недоступна или данные банка расходятся с сохранённым заказом."""


# Уведомления приходят повторно и в произвольном порядке. Завершённая оплата
# имеет приоритет перед сообщениями о 3DS, отказе и ранее открытой форме.
_RESUMABLE = {"NEW", "FORM_SHOWED"}
_DECLINED = {"AUTH_FAIL", "REJECTED", "CANCELED", "ATTEMPTS_EXPIRED", "DEADLINE_EXPIRED"}
_PROCESSING = {"PREAUTHORIZING", "AUTHORIZING", "3DS_CHECKING", "3DS_CHECKED", "PAY_CHECKING"}
_REVERSING = {"REVERSING", "PARTIAL_REVERSED", "REVERSED"}
_REFUNDING = {"ASYNC_REFUNDING", "REFUNDING", "PARTIAL_REFUNDED", "REFUNDED"}
_SETTLED = {"CONFIRMED"} | _REVERSING | _REFUNDING
_STAGES = (
    {"NEW"},
    {"FORM_SHOWED"},
    _PROCESSING,
    {"AUTHORIZED"},
    {"CONFIRMING", "CONFIRM_CHECKING"},
    _DECLINED,
    {"CONFIRMED"},
    {"REVERSING"},
    {"PARTIAL_REVERSED"},
    {"REVERSED"},
    {"REFUNDING", "ASYNC_REFUNDING"},
    {"PARTIAL_REFUNDED"},
    {"REFUNDED"},
)
_RANK = {status: index for index, stage in enumerate(_STAGES) for status in stage}


@dataclass(frozen=True)
class PaymentView:
    label: str
    can_start: bool
    can_refresh: bool
    action_label: str = ""


def _can_retry(attempt: PaymentAttempt) -> bool:
    return attempt.init_not_created or attempt.status in _DECLINED


def _view(order: Order, attempt: PaymentAttempt | None) -> PaymentView:
    can_pay = order.tbank_demo and order.status == "new"
    if attempt is None:
        return PaymentView("Оплата ещё не начата", can_pay, False, "Перейти к тестовой оплате")
    status = attempt.status
    can_start = can_pay and (
        _can_retry(attempt) or (status in _RESUMABLE and bool(attempt.payment_url))
    )
    if attempt.init_not_created:
        label = "Не удалось создать платёж"
    elif status is None or (status in _RESUMABLE and not attempt.payment_url):
        label = "Результат уточняется. Проверьте статус платежа"
    elif status in _DECLINED:
        label = "Платёж не выполнен"
    elif status == "CONFIRMED":
        label = "Тестовая оплата подтверждена"
    elif status in _REFUNDING:
        label = {
            "REFUNDING": "Банк оформляет возврат",
            "ASYNC_REFUNDING": "Банк оформляет возврат",
            "PARTIAL_REFUNDED": "Частичный возврат",
            "REFUNDED": "Полный возврат",
        }[status]
    elif status in _REVERSING:
        label = (
            "Банк отменяет авторизацию"
            if status == "REVERSING"
            else "Авторизация отменена полностью или частично"
        )
    elif status in _RESUMABLE:
        label = "Ожидает оплаты"
    else:
        label = "Банк обрабатывает платёж"
    action = "Повторить тестовую оплату" if _can_retry(attempt) else "Продолжить тестовую оплату"
    return PaymentView(label, can_start, not attempt.init_not_created, action if can_start else "")


async def _current_attempt(session: AsyncSession, order_id: int) -> PaymentAttempt | None:
    # Даже запоздалое подтверждение прежней попытки должно остановить новую оплату.
    return await session.scalar(
        select(PaymentAttempt)
        .where(PaymentAttempt.order_id == order_id)
        .order_by(
            case((PaymentAttempt.status.in_(_SETTLED), 1), else_=0).desc(), PaymentAttempt.id.desc()
        )
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def payment_view(session: AsyncSession, order_id: int) -> PaymentView:
    order = await session.get(Order, order_id)
    if not order or not order.tbank_demo:
        return PaymentView("Тестовая оплата недоступна", False, False)
    return _view(order, await _current_attempt(session, order.id))


def _amount(order: Order) -> int:
    kopecks = Decimal(str(order.total)) * 100
    if kopecks <= 0 or kopecks != kopecks.to_integral_value():
        raise AcquiringError("Недопустимая сумма заказа")
    return int(kopecks)


def _digest(terminal_key: str) -> str:
    return hashlib.sha256(terminal_key.encode()).hexdigest()


def _check_order(order: Order, attempt: PaymentAttempt, terminal_key: str | None) -> None:
    if _amount(order) != attempt.amount or (
        terminal_key is not None and attempt.terminal_digest != _digest(terminal_key)
    ):
        raise AcquiringError("Сумма заказа или терминал отличаются от сохранённых")


def _check_payment(attempt: PaymentAttempt, payment: BankPayment) -> None:
    if (
        payment.order_id != attempt.bank_order_id
        or (attempt.payment_id is not None and payment.payment_id != attempt.payment_id)
        or payment.amount != attempt.amount
        or _digest(payment.terminal_key) != attempt.terminal_digest
        or payment.status not in _RANK
        or (not payment.success and payment.status not in _DECLINED)
    ):
        raise AcquiringError("Данные платежа отличаются от сохранённых")


@asynccontextmanager
async def _locked_order(session: AsyncSession, order_id: int):
    try:
        # UPDATE сериализует все записи одного заказа и в PostgreSQL, и в SQLite.
        # Блокировка отпускается до любого обращения к банку.
        order = await session.scalar(
            update(Order)
            .where(Order.id == order_id, Order.tbank_demo.is_(True))
            .values(tbank_demo=True)
            .returning(Order)
            .execution_options(populate_existing=True)
        )
        if order is None:
            raise AcquiringError("Тестовый заказ не найден")
        yield order
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise AcquiringError("Идентификатор платежа уже связан с другой попыткой") from None
    except BaseException:
        await session.rollback()
        raise


async def _record(
    session: AsyncSession,
    order_id: int,
    bank_order_id: str,
    payment: BankPayment,
    *,
    init_url: str | None = None,
) -> str | None:
    async with _locked_order(session, order_id) as order:
        attempt = await session.scalar(
            select(PaymentAttempt)
            .where(
                PaymentAttempt.order_id == order_id, PaymentAttempt.bank_order_id == bank_order_id
            )
            .execution_options(populate_existing=True)
        )
        if not attempt:
            raise AcquiringError("Попытка не найдена")
        _check_order(order, attempt, payment.terminal_key)
        _check_payment(attempt, payment)
        attempt.init_not_created = False
        attempt.payment_id = payment.payment_id
        if _RANK[payment.status] >= _RANK.get(attempt.status, -1):
            attempt.status = payment.status
        if attempt.status not in _RESUMABLE:
            attempt.payment_url = None
        elif init_url:
            attempt.payment_url = validate_payment_url(init_url)
        if init_url and attempt.payment_url and _view(order, attempt).can_start:
            current = await _current_attempt(session, order.id)
            if current.id == attempt.id:
                return attempt.payment_url
    return None


async def start_payment(session: AsyncSession, order: Order, client: TBankClient) -> str | None:
    order_id = order.id
    async with _locked_order(session, order_id) as locked:
        if locked.status != "new":
            raise AcquiringError("Заказ закрыт для оплаты")
        amount = _amount(locked)
        previous = await _current_attempt(session, order_id)
        if previous:
            # Однозначно не созданный платёж разрешает исправить и ошибочный TerminalKey.
            _check_order(
                locked, previous, None if previous.init_not_created else client.terminal_key
            )
            if not _can_retry(previous):
                if previous.status in _RESUMABLE and previous.payment_url:
                    return validate_payment_url(previous.payment_url)
                return None
        bank_order_id = uuid4().hex
        session.add(
            PaymentAttempt(
                order_id=order_id,
                bank_order_id=bank_order_id,
                amount=amount,
                terminal_digest=_digest(client.terminal_key),
            )
        )
    # При таймауте ранее зафиксированный OrderId остаётся доступен для CheckOrder.
    try:
        payment = await client.init(bank_order_id, amount, shop_order_id=order_id)
    except TBankInitNotSent:
        # Ошибка до HTTP или однозначный отказ Init. Не затираем уже пришедшее уведомление.
        async with _locked_order(session, order_id):
            await session.execute(
                update(PaymentAttempt)
                .where(
                    PaymentAttempt.bank_order_id == bank_order_id,
                    PaymentAttempt.payment_id.is_(None),
                )
                .values(init_not_created=True)
            )
        raise
    return await _record(session, order_id, bank_order_id, payment, init_url=payment.payment_url)


async def refresh_payment(session: AsyncSession, order: Order, client: TBankClient) -> None:
    async with _locked_order(session, order.id) as locked:
        order_id = locked.id
        attempt = await _current_attempt(session, order_id)
        if not attempt or attempt.init_not_created:
            return
        _check_order(locked, attempt, client.terminal_key)
        bank_order_id, payment_id = attempt.bank_order_id, attempt.payment_id
    if payment_id:
        payment = await client.get_state(payment_id)
    else:
        payments = await client.check_order(bank_order_id)
        if not payments:
            return
        if len(payments) != 1:
            raise AcquiringError("Банк вернул несколько платежей для одной попытки")
        payment = payments[0]
    await _record(session, order_id, bank_order_id, payment)


async def apply_notification(
    session: AsyncSession, payment: BankPayment, client: TBankClient
) -> None:
    """Принимает уже проверенное Token-уведомление. Владельца определяем по банковскому OrderId."""
    attempt = await session.scalar(
        select(PaymentAttempt)
        .where(PaymentAttempt.bank_order_id == payment.order_id)
        .execution_options(populate_existing=True)
    )
    if not attempt:
        raise AcquiringError("Попытка не найдена")
    _check_payment(attempt, payment)
    order_id = attempt.order_id
    if attempt.payment_id is None:
        # Уведомление опередило Init. До первой привязки PaymentId проверяем его через API.
        await session.commit()
        state = await client.get_state(payment.payment_id)
        if state.payment_id != payment.payment_id:
            raise AcquiringError("Банк вернул другой идентификатор платежа")
        await _record(session, order_id, payment.order_id, state)
    await _record(session, order_id, payment.order_id, payment)
