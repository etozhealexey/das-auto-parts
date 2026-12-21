"""Связь реального платежа с заказом, взаиморасчётами клиента и кассой CRM."""

from decimal import Decimal

from sqlalchemy import case, func, select, update

from app.models import Customer, LivePaymentAttempt, Order, Payment, PaymentMethod, ReturnRequest
from app.services.settlements import customer_totals
from app.services.tbank_status import DECLINED
from crm.models import CashAccount, CashEntry, OrderMeta

# Касса «Банк» создана штатной миграцией CRM.
BANK_ACCOUNT_ID = 3
LIVE_PAYABLE = {"new", "confirmed", "shipped", "done"}
REFUNDED = {"PARTIAL_REFUNDED", "REFUNDED"}
REVERSED = {"REVERSED", "PARTIAL_REVERSED"}
RECONCILE = "Сумма к оплате требует сверки с менеджером"
# Локальная отметка сверки. Не является ответом банка и не разрешает повтор Init.
LOCAL_RELEASED = "LOCAL_RELEASED"


def pending_attempts():
    a = LivePaymentAttempt
    return select(a.id).where(
        a.init_not_created.is_(False),
        a.booked_payment_id.is_(None),
        a.status.is_(None) | a.status.notin_(DECLINED | REFUNDED | REVERSED),
        # Если банк позднее нашёл платёж, вновь резервируем сумму до его завершения.
        a.status.is_distinct_from(LOCAL_RELEASED) | a.payment_id.is_not(None),
    )


async def lock_customer(session, customer_id):
    # Отдельная блокировка расчётов совместима с удерживаемой CRM блокировкой
    # профиля менеджера, в том числе когда два менеджера обслуживают друг друга.
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(select(func.pg_advisory_xact_lock(0x444150, customer_id)))
        return
    # SQLite сериализует пишущие транзакции базы целиком.
    await session.execute(
        update(Customer)
        .where(Customer.id == customer_id)
        .values(initials=Customer.initials)
        .execution_options(synchronize_session=False)
    )


async def lock_order_customer(session, order_id):
    owner = await session.scalar(select(Order.customer_id).where(Order.id == order_id))
    if owner is not None:
        await lock_customer(session, owner)


async def unavailable_reason(session, order):
    if order.payment_method == PaymentMethod.CASH_ON_DELIVERY:
        return "Выбрана оплата наличными при получении"
    if order.status not in LIVE_PAYABLE:
        return "Заказ закрыт для оплаты"
    if order.supplier == "crm" or await session.scalar(
        select(OrderMeta.manual).where(OrderMeta.order_id == order.id)
    ):
        return "Онлайн-оплата доступна для заказов с сайта"
    if Decimal(str(order.total)) <= 0:
        return "В заказе нет суммы к оплате"
    has_return = await session.scalar(
        select(ReturnRequest.id)
        .where(ReturnRequest.order_id == order.id, ReturnRequest.status != "rejected")
        .limit(1)
    )
    if has_return:
        return RECONCILE
    # Привязанные платежи включают исходные суммы и сторно с противоположным знаком.
    linked = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .join(CashEntry, CashEntry.payment_id == Payment.id)
        .where(CashEntry.order_id == order.id)
    )
    # Нераспределённый по балансу кассовый приход с явной привязкой к заказу
    # тоже требует сверки. Сторно такого прихода имеет противоположный знак.
    cash_only = await session.scalar(
        select(
            func.sum(case((CashEntry.kind == "income", CashEntry.amount), else_=-CashEntry.amount))
        ).where(CashEntry.order_id == order.id, CashEntry.payment_id.is_(None))
    )
    if linked or (cash_only and cash_only > 0):
        return RECONCILE
    # Старые оплаты без кассы и авансы без заказа нельзя распределить автоматически.
    unallocated = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .outerjoin(CashEntry, CashEntry.payment_id == Payment.id)
        .where(Payment.customer_id == order.customer_id, CashEntry.order_id.is_(None))
    )
    if unallocated:
        return RECONCILE
    if await exceeds_available_debt(
        session, order.customer_id, order.id, Decimal(str(order.total))
    ):
        return RECONCILE
    return None


async def exceeds_available_debt(session, customer_id, order_id, amount, *, only_if_reserved=False):
    query = (
        pending_attempts()
        .with_only_columns(func.coalesce(func.sum(LivePaymentAttempt.amount), 0))
        .join(Order, Order.id == LivePaymentAttempt.order_id)
        .where(Order.customer_id == customer_id)
    )
    if order_id:
        query = query.where(Order.id != order_id)
    reserved = await session.scalar(query)
    if only_if_reserved and not reserved:
        return False
    totals = (await session.execute(customer_totals(customer_id))).one()
    return totals.balance - Decimal(reserved) / 100 < amount


async def manual_conflict(session, customer_id, order_id, *, new_income, payment_increase):
    """Под блокировкой клиента проверяет взаимно исключающие способы оплаты."""
    query = (
        pending_attempts()
        .join(Order, Order.id == LivePaymentAttempt.order_id)
        .where(Order.customer_id == customer_id)
    )
    if order_id:
        query = query.where(Order.id == order_id)
    if await session.scalar(query.limit(1)):
        return "По заказу открыта оплата Т-Банка. Сначала уточните её результат"
    if (
        new_income
        and order_id
        and await session.scalar(
            select(LivePaymentAttempt.id)
            .where(
                LivePaymentAttempt.order_id == order_id,
                LivePaymentAttempt.booked_payment_id.is_not(None),
            )
            .limit(1)
        )
    ):
        return "Оплата по этому заказу уже получена через Т-Банк"
    if payment_increase > 0 and await exceeds_available_debt(
        session, customer_id, order_id, payment_increase, only_if_reserved=True
    ):
        return "Часть долга клиента уже зарезервирована для оплаты Т-Банком"
    return None


async def book_confirmed(session, order, attempt):
    if attempt.booked_payment_id is not None:
        return
    amount = Decimal(attempt.amount) / 100
    reference = f"Т-Банк:{attempt.bank_order_id}"
    # Отсутствие штатной кассы либо нарушение ограничений откатывает транзакцию
    # целиком. Банк повторит уведомление после исправления конфигурации CRM.
    account = (
        await session.scalars(
            select(CashAccount)
            .where(CashAccount.id == BANK_ACCOUNT_ID)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()
    payment = Payment(
        customer_id=order.customer_id,
        amount=amount,
        reference=reference,
        comment=f"Онлайн-оплата заказа {order.number}, платёж Т-Банка №{attempt.payment_id}",
    )
    session.add(payment)
    await session.flush()
    session.add(
        CashEntry(
            kind="income",
            account_id=account.id,
            customer_id=order.customer_id,
            order_id=order.id,
            payment_id=payment.id,
            amount=amount,
            article="Оплата заказа через Т-Банк",
            reference=reference,
            comment=payment.comment,
        )
    )
    account.balance += amount
    attempt.booked_payment_id = payment.id
