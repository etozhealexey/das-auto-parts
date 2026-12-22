"""Оплаты Т-Банка. Режим терминала определяет таблицу, заказ и правила учёта."""

import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings, receipt_allows_status
from app.models import (
    AcquiringAttempt,
    Customer,
    LivePaymentAttempt,
    Order,
    OrderItem,
    PaymentAttempt,
)
from app.receipt_consent import (
    CHECKOUT_RECEIPT_VERSION,
    RECEIPT_CONSENT_TEXT,
    offers_single_receipt,
)
from app.services import tbank_accounting as accounting
from app.services.tbank import BankPayment, TBankClient, TBankInitNotSent, validate_payment_url
from app.services.tbank_status import DECLINED, RANK, REFUNDING, RESUMABLE, REVERSING, SETTLED


class AcquiringError(Exception):
    """Попытка недоступна или данные банка расходятся с сохранённым заказом."""


class ReceiptChoiceChanged(AcquiringError):
    """Форма устарела или указанный выбор недоступен для этой попытки."""


@dataclass(frozen=True)
class ReceiptOffer:
    action: str
    needs_confirmation: bool


@dataclass(frozen=True)
class PaymentView:
    label: str
    can_start: bool
    can_refresh: bool
    action_label: str = ""
    needs_refund_review: bool = False
    receipt_offer: ReceiptOffer | None = None
    resume_action: str = ""
    show_status: bool = True
    awaiting_result: bool = False
    form_unavailable: bool = False


def _can_retry(attempt: AcquiringAttempt) -> bool:
    return attempt.init_not_created or attempt.status in DECLINED


def _receipt_offer(order, attempt, settings) -> ReceiptOffer | None:
    if (
        order.tbank_demo
        or not offers_single_receipt(settings)
        or (attempt and not _can_retry(attempt))
    ):
        return None
    consented = (
        order.receipt_consent_version == CHECKOUT_RECEIPT_VERSION
        and order.receipt_consent_text == RECEIPT_CONSENT_TEXT
        and order.receipt_consented_at is not None
    )
    scope = f"{CHECKOUT_RECEIPT_VERSION}/{order.id}/{attempt.id if attempt else 0}"
    return ReceiptOffer(f"{'pay' if consented else 'confirm'}-{scope}", not consented)


def _resume_action(attempt) -> str:
    return f"resume/{attempt.id}"


def _validate_receipt_choice(choice, order, previous, settings) -> ReceiptOffer | None:
    offer = _receipt_offer(order, previous, settings)
    if offer:
        if choice == offer.action:
            return offer
        raise ReceiptChoiceChanged()
    active = isinstance(previous, LivePaymentAttempt) and not _can_retry(previous)
    if active and choice == _resume_action(previous):
        return None
    # Старые страницы без маркера могут открыть уже созданную ссылку предоплаты.
    if choice is None and not (active and previous.receipt_consent_text):
        return None
    raise ReceiptChoiceChanged()


def _view(order: Order, attempt: AcquiringAttempt | None, reason: str | None = None) -> PaymentView:
    live = not order.tbank_demo
    stale_amount = (
        live and attempt is not None and Decimal(str(order.total)) * 100 != attempt.amount
    )
    can_pay = not stale_amount and reason is None and (live or order.status == "new")
    start = "Оплатить" if live else "Перейти к тестовой оплате"
    if attempt is None:
        return PaymentView(
            reason or "Оплата ещё не начата",
            can_pay,
            False,
            start,
            show_status=bool(reason or not live),
        )
    status = attempt.status
    can_start = can_pay and (
        _can_retry(attempt) or (status in RESUMABLE and bool(attempt.payment_url))
    )
    unresolved = not attempt.init_not_created and status is None
    missing_form = status in RESUMABLE and not attempt.payment_url
    if attempt.init_not_created:
        label = "Не удалось создать платёж"
    elif live and status == accounting.LOCAL_RELEASED:
        label = (
            "Банк обнаружил платёж после сверки. Не платите повторно, свяжитесь с менеджером"
            if attempt.payment_id
            else "Онлайн-оплата остановлена после сверки с банком. Способ оплаты уточните у менеджера"
        )
    elif live and missing_form:
        label = "Банк уже создал платёж. Ссылка на форму недоступна."
    elif unresolved or missing_form:
        label = "Результат уточняется. Проверьте статус платежа"
    elif status in DECLINED:
        label = "Платёж не выполнен"
    elif status == "CONFIRMED":
        label = "Оплата подтверждена" if live else "Тестовая оплата подтверждена"
    elif status in REFUNDING:
        label = {
            "REFUNDING": "Банк оформляет возврат",
            "ASYNC_REFUNDING": "Банк оформляет возврат",
            "PARTIAL_REFUNDED": "Частичный возврат",
            "REFUNDED": "Полный возврат",
        }[status]
    elif status in REVERSING:
        label = (
            "Банк отменяет авторизацию"
            if status == "REVERSING"
            else "Авторизация отменена полностью или частично"
        )
    elif status in RESUMABLE:
        label = "Ожидает оплаты"
    else:
        label = "Банк обрабатывает платёж"
    action = "Повторить тестовую оплату" if _can_retry(attempt) else "Продолжить тестовую оплату"
    if live:
        action = "Повторить оплату" if _can_retry(attempt) else "Продолжить оплату"
        if status in accounting.REFUNDED | accounting.REVERSED:
            label += ". Требуется сверка с менеджером"
        elif reason and (_can_retry(attempt) or status in RESUMABLE):
            label = reason
    if stale_amount:
        label += ". Сумма заказа изменилась, требуется сверка с менеджером"
    return PaymentView(
        label,
        can_start,
        not attempt.init_not_created,
        action if can_start else "",
        needs_refund_review=live and status in accounting.REFUNDED,
        resume_action=_resume_action(attempt) if live and not _can_retry(attempt) else "",
        awaiting_result=unresolved or missing_form,
        form_unavailable=live and missing_form,
    )


def _model(client):
    return LivePaymentAttempt if getattr(client, "is_live", False) else PaymentAttempt


async def _current_attempt(session: AsyncSession, order_id: int, model) -> AcquiringAttempt | None:
    # Даже запоздалое подтверждение прежней попытки должно остановить новую оплату.
    return await session.scalar(
        select(model)
        .where(model.order_id == order_id)
        .order_by(case((model.status.in_(SETTLED), 1), else_=0).desc(), model.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def _live_reason(session, order, settings, previous):
    if previous and not _can_retry(previous):
        # Открытая форма уже содержит прежний чек. Согласованный полный расчёт
        # остаётся действительным и после смены режима или передачи товара.
        allowed = previous.receipt_consent_text is not None or receipt_allows_status(
            previous.receipt_method, order.status
        )
    else:
        allowed = settings.tbank_can_issue_receipt(order.status)
    if not allowed:
        return "Для текущего статуса заказа требуется другой способ расчёта. Свяжитесь с менеджером"
    return await accounting.unavailable_reason(session, order)


async def payment_view(session: AsyncSession, order_id: int, *, live: bool = False) -> PaymentView:
    order = await session.get(Order, order_id)
    if not order or order.tbank_demo == live:
        return PaymentView("Оплата недоступна", False, False)
    model = LivePaymentAttempt if live else PaymentAttempt
    attempt = await _current_attempt(session, order_id, model)
    settings = get_settings()
    reason = None
    if live and (not attempt or _can_retry(attempt) or attempt.status in RESUMABLE):
        reason = await _live_reason(session, order, settings, attempt)
    view = _view(order, attempt, reason)
    if live and view.can_start:
        return replace(view, receipt_offer=_receipt_offer(order, attempt, settings))
    return view


def _amount(order: Order) -> int:
    kopecks = Decimal(str(order.total)) * 100
    if kopecks <= 0 or kopecks != kopecks.to_integral_value():
        raise AcquiringError("Недопустимая сумма заказа")
    return int(kopecks)


def _digest(terminal_key: str) -> str:
    return hashlib.sha256(terminal_key.encode()).hexdigest()


def _check_order(
    order: Order, attempt: AcquiringAttempt, terminal_key: str | None, *, at_start=False
) -> None:
    if ((order.tbank_demo or at_start) and _amount(order) != attempt.amount) or (
        terminal_key is not None and attempt.terminal_digest != _digest(terminal_key)
    ):
        raise AcquiringError("Сумма заказа или терминал отличаются от сохранённых")


def _matches_amount(attempt, payment):
    # Для уведомления о возврате банк может передать сумму операции.
    # По ней нельзя вывести суммарный возврат по цепочке частичных операций.
    if isinstance(attempt, LivePaymentAttempt) and payment.status in REFUNDING | REVERSING:
        return 0 <= payment.amount <= attempt.amount
    return payment.amount == attempt.amount


def _check_payment(attempt: AcquiringAttempt, payment: BankPayment) -> None:
    if (
        payment.order_id != attempt.bank_order_id
        or (attempt.payment_id is not None and payment.payment_id != attempt.payment_id)
        or not _matches_amount(attempt, payment)
        or _digest(payment.terminal_key) != attempt.terminal_digest
        or payment.status not in RANK
        or (not payment.success and payment.status not in DECLINED)
    ):
        raise AcquiringError("Данные платежа отличаются от сохранённых")


@asynccontextmanager
async def _locked_order(session: AsyncSession, order_id: int, model):
    try:
        # UPDATE сериализует все записи одного заказа и в PostgreSQL, и в SQLite.
        # Блокировка отпускается до любого обращения к банку.
        live = model is LivePaymentAttempt
        if live:
            await accounting.lock_order_customer(session, order_id)
        order = await session.scalar(
            update(Order)
            .where(Order.id == order_id, Order.tbank_demo.is_(not live))
            .values(tbank_demo=not live)
            .returning(Order)
            .execution_options(populate_existing=True)
        )
        if order is None:
            raise AcquiringError("Заказ не найден")
        yield order
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if model is LivePaymentAttempt:
            raise
        raise AcquiringError("Идентификатор платежа уже связан с другой попыткой") from None
    except BaseException:
        await session.rollback()
        raise


async def _apply_bank_update(session, order, attempt, payment: BankPayment) -> None:
    _check_order(order, attempt, payment.terminal_key)
    _check_payment(attempt, payment)
    attempt.init_not_created = False
    attempt.payment_id = payment.payment_id
    if isinstance(attempt, LivePaymentAttempt) and payment.status == "CONFIRMED":
        await accounting.book_confirmed(session, order, attempt)
    # Поздний Init/NEW после ручной сверки не должен вернуть ссылку покупателю.
    # PaymentId сохраняем для GetState и повторной блокировки ручных расчётов.
    if attempt.status == accounting.LOCAL_RELEASED and payment.status not in SETTLED | DECLINED:
        return
    if RANK[payment.status] >= RANK.get(attempt.status, -1):
        attempt.status = payment.status


async def _record(
    session: AsyncSession,
    order_id: int,
    bank_order_id: str,
    payment: BankPayment,
    model,
    *,
    init_url: str | None = None,
    verified_state: BankPayment | None = None,
) -> str | None:
    async with _locked_order(session, order_id, model) as order:
        attempt = await session.scalar(
            select(model)
            .where(model.order_id == order_id, model.bank_order_id == bank_order_id)
            .execution_options(populate_existing=True)
        )
        if not attempt:
            raise AcquiringError("Попытка не найдена")
        # GetState и опередившее Init уведомление публикуем атомарно. Иначе
        # промежуточный отказ откроет окно для второй оплаты до записи CONFIRMED.
        if verified_state is not None:
            await _apply_bank_update(session, order, attempt, verified_state)
        await _apply_bank_update(session, order, attempt, payment)
        if attempt.status not in RESUMABLE:
            attempt.payment_url = None
        elif init_url:
            attempt.payment_url = validate_payment_url(init_url)
        if init_url and attempt.payment_url and _view(order, attempt).can_start:
            current = await _current_attempt(session, order.id, model)
            if current.id == attempt.id:
                if model is LivePaymentAttempt and (
                    _amount(order) != attempt.amount
                    or await accounting.unavailable_reason(session, order)
                ):
                    return None
                return attempt.payment_url
    return None


async def start_payment(
    session: AsyncSession, order: Order, client: TBankClient, *, receipt_choice: str | None = None
) -> str | None:
    order_id = order.id
    model = _model(client)
    receipt_args = {}
    attempt_args = {}
    async with _locked_order(session, order_id, model) as locked:
        if locked.tbank_demo and locked.status != "new":
            raise AcquiringError("Заказ закрыт для оплаты")
        amount = _amount(locked)
        previous = await _current_attempt(session, order_id, model)
        if model is LivePaymentAttempt and previous and previous.status in SETTLED:
            return None
        settings = getattr(client, "settings", get_settings())
        offer = _validate_receipt_choice(receipt_choice, locked, previous, settings)
        if model is LivePaymentAttempt:
            reason = await _live_reason(session, locked, settings, previous)
            if reason:
                raise AcquiringError(reason)
        if previous:
            # Однозначно не созданный платёж разрешает исправить и ошибочный TerminalKey.
            _check_order(
                locked,
                previous,
                None if previous.init_not_created else client.terminal_key,
                at_start=True,
            )
            if not _can_retry(previous):
                if previous.status in RESUMABLE and previous.payment_url:
                    return validate_payment_url(previous.payment_url)
                return None
        if model is LivePaymentAttempt:
            customer = await session.get(Customer, locked.customer_id)
            items = (
                await session.scalars(
                    select(OrderItem).where(OrderItem.order_id == locked.id).order_by(OrderItem.id)
                )
            ).all()
            receipt = client.prepare_receipt(
                items=items,
                email=customer.email,
                phone=locked.phone or customer.phone,
                amount=amount,
                customer_name=customer.name,
                customer_inn=customer.inn,
                single_receipt=offer is not None,
            )
            receipt_args["receipt"] = receipt
            if receipt:
                attempt_args["receipt_method"] = receipt["Items"][0]["PaymentMethod"]
                if offer:
                    if offer.needs_confirmation:
                        locked.receipt_consent_version = CHECKOUT_RECEIPT_VERSION
                        locked.receipt_consent_text = RECEIPT_CONSENT_TEXT
                        locked.receipt_consented_at = datetime.now(UTC)
                    attempt_args["receipt_consent_text"] = locked.receipt_consent_text
        bank_order_id = uuid4().hex
        session.add(
            model(
                order_id=order_id,
                bank_order_id=bank_order_id,
                amount=amount,
                terminal_digest=_digest(client.terminal_key),
                **attempt_args,
            )
        )
    # При таймауте ранее зафиксированный OrderId остаётся доступен для CheckOrder.
    try:
        payment = await client.init(bank_order_id, amount, shop_order_id=order_id, **receipt_args)
    except TBankInitNotSent:
        # Ошибка до HTTP или однозначный отказ Init. Не затираем уже пришедшее уведомление.
        async with _locked_order(session, order_id, model):
            await session.execute(
                update(model)
                .where(
                    model.bank_order_id == bank_order_id,
                    model.payment_id.is_(None),
                    model.status.is_(None),
                )
                .values(init_not_created=True)
            )
        raise
    return await _record(
        session, order_id, bank_order_id, payment, model, init_url=payment.payment_url
    )


async def unresolved_init(session: AsyncSession, order: Order) -> LivePaymentAttempt | None:
    """Для сверки доступны только попытки без каких-либо сведений о платеже."""
    attempt = await _current_attempt(session, order.id, LivePaymentAttempt)
    if (
        not attempt
        or attempt.init_not_created
        or attempt.payment_id is not None
        or attempt.status is not None
        or attempt.payment_url is not None
        or attempt.booked_payment_id is not None
    ):
        return None
    # Даём закончиться текущему Init. Сам по себе возраст не снимает резерв.
    created = attempt.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return attempt if created <= datetime.now(UTC) - timedelta(minutes=5) else None


async def require_unresolved_init(session, order, client, bank_order_id) -> LivePaymentAttempt:
    """Вызывается под блокировкой клиента и заказа до и после CheckOrder."""
    attempt = await unresolved_init(session, order)
    if (
        not client.is_live
        or order.tbank_demo
        or not attempt
        or attempt.bank_order_id != bank_order_id
    ):
        raise AcquiringError("Попытка недоступна для сверки")
    _check_order(order, attempt, client.terminal_key, at_start=True)
    return attempt


async def check_bank_order(session, order_id, bank_order_id, client) -> bool:
    """False означает только проверенный ответ CheckOrder с пустым списком."""
    payments = await client.check_order(bank_order_id)
    if payments == []:
        return False
    if len(payments) != 1:
        raise AcquiringError("Банк вернул несколько платежей для одной попытки")
    await _record(session, order_id, bank_order_id, payments[0], _model(client))
    return True


async def refresh_payment(session: AsyncSession, order: Order, client: TBankClient) -> None:
    model = _model(client)
    async with _locked_order(session, order.id, model) as locked:
        order_id = locked.id
        attempt = await _current_attempt(session, order_id, model)
        if not attempt or attempt.init_not_created:
            return
        _check_order(locked, attempt, client.terminal_key)
        bank_order_id, payment_id = attempt.bank_order_id, attempt.payment_id
    if not payment_id:
        await check_bank_order(session, order_id, bank_order_id, client)
        return
    payment = await client.get_state(payment_id)
    await _record(session, order_id, bank_order_id, payment, model)


async def payments_to_recheck(
    session: AsyncSession, client: TBankClient, cutoff: datetime, limit: int
):
    """Только открытые платежи рабочего терминала с известным PaymentId."""
    if not client.is_live:
        return []
    a = LivePaymentAttempt
    query = (
        accounting.pending_attempts()
        .with_only_columns(a.order_id, a.bank_order_id, a.payment_id)
        .join(Order, Order.id == a.order_id)
        .where(
            Order.tbank_demo.is_(False),
            a.terminal_digest == _digest(client.terminal_key),
            a.payment_id != "",
            a.created_at <= cutoff,
        )
        # При недоступности банка старые формы не должны постоянно занимать весь лимит.
        .order_by(func.random())
        .limit(limit)
    )
    return (await session.execute(query)).all()


async def recheck_payment(
    session: AsyncSession, client: TBankClient, order_id: int, bank_order_id: str, payment_id: str
) -> bool:
    """Сверяет именно отобранную попытку. Новая попытка не должна вызвать CheckOrder."""
    if not client.is_live or not payment_id:
        return False
    async with _locked_order(session, order_id, LivePaymentAttempt) as order:
        # После позднего подтверждения другой попытки она может стать первой
        # в интерфейсе. Каждую фактическую оплату сверяем независимо от этого.
        a = LivePaymentAttempt
        attempt = await session.scalar(
            accounting.pending_attempts()
            .with_only_columns(a)
            .where(
                a.order_id == order.id,
                a.bank_order_id == bank_order_id,
                a.payment_id == payment_id,
                a.terminal_digest == _digest(client.terminal_key),
            )
            .execution_options(populate_existing=True)
        )
        if not attempt:
            return False
        _check_order(order, attempt, client.terminal_key)
    payment = await client.get_state(payment_id)
    await _record(session, order_id, bank_order_id, payment, LivePaymentAttempt)
    return True


async def apply_notification(
    session: AsyncSession, payment: BankPayment, client: TBankClient
) -> None:
    """Принимает уже проверенное Token-уведомление. Владельца определяем по банковскому OrderId."""
    model = _model(client)
    attempt = await session.scalar(
        select(model)
        .where(model.bank_order_id == payment.order_id)
        .execution_options(populate_existing=True)
    )
    if not attempt:
        raise AcquiringError("Попытка не найдена")
    _check_payment(attempt, payment)
    order_id = attempt.order_id
    state = None
    if attempt.payment_id is None:
        # Уведомление опередило Init. До первой привязки PaymentId проверяем его через API.
        await session.commit()
        state = await client.get_state(payment.payment_id)
        if state.payment_id != payment.payment_id:
            raise AcquiringError("Банк вернул другой идентификатор платежа")
    await _record(session, order_id, payment.order_id, payment, model, verified_state=state)
