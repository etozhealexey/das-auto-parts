from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select

from app.models import Customer, LivePaymentAttempt, Order, Payment
from app.services import tbank_accounting
from crm.common import audit, integer, money, text
from crm.models import CashAccount, CashEntry


async def accounts(session, ids):
    rows = (
        await session.scalars(
            select(CashAccount)
            .where(CashAccount.id.in_(sorted(set(ids))))
            .order_by(CashAccount.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) != len(set(ids)):
        raise HTTPException(422, "Выберите существующую кассу")
    return {r.id: r for r in rows}


def balance(account, delta):
    if account.balance + delta < 0:
        raise HTTPException(409, f"Недостаточно средств: {account.name}")
    if account.balance + delta > Decimal("99999999999999.99"):
        raise HTTPException(422, "Превышен допустимый баланс")
    account.balance += delta


async def guard_settlement(session, customer_id, order_id, *, payment_increase, new_income=False):
    await tbank_accounting.lock_customer(session, customer_id)
    conflict = await tbank_accounting.manual_conflict(
        session, customer_id, order_id, new_income=new_income, payment_increase=payment_increase
    )
    if conflict:
        raise HTTPException(409, conflict)


async def guard_charge_reduction(session, customer_id, amount):
    if amount > 0 and await tbank_accounting.exceeds_available_debt(
        session, customer_id, None, amount, only_if_reserved=True
    ):
        raise HTTPException(409, "Часть долга клиента уже зарезервирована для оплаты Т-Банком")


async def record(session, user, data, customer_id=None):
    kind = text(data, "kind", 20) or "income"
    if kind not in ("income", "expense", "transfer"):
        raise HTTPException(422, "Неизвестная операция")
    amount = money(data.get("amount"), positive=True)
    account_id = integer(data.get("account_id"))
    target_id = integer(data.get("target_id")) if kind == "transfer" else None
    if target_id == account_id:
        raise HTTPException(422, "Для перемещения выберите другую кассу")
    party_id = customer_id or (integer(data["customer_id"]) if data.get("customer_id") else None)
    settlement = data.get("settlement", "yes" if customer_id else "no") == "yes"
    if settlement and (not party_id or kind == "transfer"):
        raise HTTPException(422, "Для учёта в балансе выберите покупателя и приход или расход")
    if kind == "transfer" and party_id:
        raise HTTPException(422, "Перемещение не связано с контрагентом")
    if party_id and not await session.get(Customer, party_id):
        raise HTTPException(404, "Контрагент не найден")
    order_id = integer(data["order_id"]) if data.get("order_id") else None
    if settlement or (order_id and kind == "income" and party_id):
        await guard_settlement(
            session,
            party_id,
            order_id,
            new_income=kind == "income",
            payment_increase=amount if settlement and kind == "income" else 0,
        )
    if order_id:
        order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if (
            not order
            or order.tbank_demo
            or order.customer_id != party_id
            or order.status in ("draft", "cancelled")
        ):
            raise HTTPException(422, "Выберите действующий заказ этого контрагента")
    rows = await accounts(session, [account_id] + ([target_id] if target_id else []))
    balance(rows[account_id], amount if kind == "income" else -amount)
    if target_id:
        balance(rows[target_id], amount)
    reference = text(data, "reference", 150, True)
    comment = text(data, "comment", 500)
    payment = None
    # Взаиморасчёты меняют только клиентские поступления/возвраты, не закупки у поставщика.
    if settlement:
        if reference.startswith(("reversal:", "Т-Банк:")):
            raise HTTPException(422, "Этот префикс документа зарезервирован")
        payment = Payment(
            customer_id=party_id,
            manager_id=user.id,
            amount=amount if kind == "income" else -amount,
            reference=reference,
            comment=comment,
        )
        session.add(payment)
        await session.flush()
    entry = CashEntry(
        kind=kind,
        account_id=account_id,
        target_id=target_id,
        customer_id=party_id,
        order_id=order_id,
        payment_id=payment.id if payment else None,
        amount=amount,
        article=text(data, "article", 150, True),
        reference=reference,
        comment=comment,
        actor_id=user.id,
    )
    session.add(entry)
    await session.flush()
    audit(
        session,
        user,
        "cash.create",
        entry.id,
        kind=kind,
        amount=str(amount),
        customer_id=party_id,
        order_id=entry.order_id,
        account_id=entry.account_id,
    )
    return entry


async def reverse(session, user, entry_id, reason):
    entry = await session.scalar(
        select(CashEntry).where(CashEntry.id == entry_id).with_for_update()
    )
    if not entry:
        raise HTTPException(404, "Операция не найдена")
    if entry.payment_id and await session.scalar(
        select(LivePaymentAttempt.id).where(
            LivePaymentAttempt.booked_payment_id == entry.payment_id
        )
    ):
        raise HTTPException(
            409,
            "Подтверждённую банком оплату нельзя сторнировать. Оформите возврат отдельной операцией",
        )
    if entry.payment_id or (entry.order_id and entry.customer_id):
        await guard_settlement(
            session,
            entry.customer_id,
            entry.order_id,
            payment_increase=entry.amount if entry.payment_id and entry.kind == "expense" else 0,
        )
    if entry.reversal_of or await session.scalar(
        select(CashEntry.id).where(CashEntry.reversal_of == entry.id)
    ):
        raise HTTPException(409, "Операция уже сторнирована или является сторно")
    rows = await accounts(
        session, [entry.account_id] + ([entry.target_id] if entry.target_id else [])
    )
    balance(rows[entry.account_id], -entry.amount if entry.kind == "income" else entry.amount)
    if entry.target_id:
        balance(rows[entry.target_id], -entry.amount)
    payment = None
    if entry.payment_id:
        old = await session.scalar(
            select(Payment).where(Payment.id == entry.payment_id).with_for_update()
        )
        if old.reversal_of or await session.scalar(
            select(Payment.id).where(Payment.reversal_of == old.id)
        ):
            raise HTTPException(409, "Оплата уже сторнирована")
        payment = Payment(
            customer_id=old.customer_id,
            manager_id=user.id,
            amount=-old.amount,
            reference=f"reversal:{old.id}",
            comment=reason,
            reversal_of=old.id,
        )
        session.add(payment)
        await session.flush()
    new = CashEntry(
        kind="transfer"
        if entry.kind == "transfer"
        else ("expense" if entry.kind == "income" else "income"),
        account_id=entry.target_id if entry.kind == "transfer" else entry.account_id,
        target_id=entry.account_id if entry.kind == "transfer" else None,
        customer_id=entry.customer_id,
        order_id=entry.order_id,
        payment_id=payment.id if payment else None,
        amount=entry.amount,
        article="Сторно",
        reference=f"Сторно {entry.id}",
        comment=reason,
        reversal_of=entry.id,
        actor_id=user.id,
    )
    session.add(new)
    audit(
        session,
        user,
        "cash.reverse",
        entry.id,
        reason=reason,
        amount=str(entry.amount),
        account_id=entry.account_id,
        order_id=entry.order_id,
    )
    return entry.customer_id


async def reverse_payment(session, user, payment_id, reason):
    entry = await session.scalar(select(CashEntry).where(CashEntry.payment_id == payment_id))
    if entry:
        return await reverse(session, user, entry.id, reason)
    # Исторические оплаты магазина не были распределены по кассам. Их сторно не меняет новые кассы.
    old = await session.scalar(select(Payment).where(Payment.id == payment_id).with_for_update())
    if not old:
        raise HTTPException(404, "Оплата не найдена")
    await guard_settlement(session, old.customer_id, None, payment_increase=-old.amount)
    if old.reversal_of or await session.scalar(
        select(Payment.id).where(Payment.reversal_of == old.id)
    ):
        raise HTTPException(409, "Оплата уже сторнирована")
    session.add(
        Payment(
            customer_id=old.customer_id,
            manager_id=user.id,
            amount=-old.amount,
            reference=f"reversal:{old.id}",
            comment=reason,
            reversal_of=old.id,
        )
    )
    audit(session, user, "payment.reverse", old.id, reason=reason)
    return old.customer_id


async def supplier_statement(session, customer_id):
    from crm.inventory import supplier_receipts
    from crm.models import StockDocument

    receipts = (
        await session.execute(
            supplier_receipts()
            .where(StockDocument.party_id == customer_id)
            .order_by(StockDocument.id.desc())
        )
    ).all()
    cash = (
        await session.scalars(
            select(CashEntry)
            .where(
                CashEntry.customer_id == customer_id,
                CashEntry.payment_id.is_(None),
                CashEntry.kind.in_(["income", "expense"]),
            )
            .order_by(CashEntry.id.desc())
        )
    ).all()
    charged = sum((total for _, total, _ in receipts), Decimal(0))
    paid = sum((e.amount if e.kind == "expense" else -e.amount for e in cash), Decimal(0))
    return {
        "supplier_receipts": receipts,
        "supplier_unpriced": sum(missing for _, _, missing in receipts),
        "supplier_cash": cash,
        "supplier_charged": charged,
        "supplier_paid": paid,
        "supplier_balance": charged - paid,
    }
