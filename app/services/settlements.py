"""Начисления, фактические возвраты и оплаты покупателя в магазине и CRM."""

from sqlalchemy import func, select, union_all

from app.models import Customer, Order, Payment, ReturnLine, ReturnRequest
from crm.models import ReturnCredit


def credited_lines():
    return (
        select(ReturnCredit, ReturnRequest)
        .join(ReturnLine, ReturnLine.id == ReturnCredit.return_line_id)
        .join(ReturnRequest, ReturnRequest.id == ReturnLine.return_id)
    )


def customer_totals(customer_id=None):
    orders = select(Order.customer_id, Order.total.label("amount")).where(
        Order.status.notin_(("draft", "cancelled")), Order.tbank_demo.is_(False)
    )
    credits = (
        select(ReturnRequest.customer_id, (-ReturnCredit.price * ReturnCredit.qty).label("amount"))
        .select_from(ReturnCredit)
        .join(ReturnLine, ReturnLine.id == ReturnCredit.return_line_id)
        .join(ReturnRequest, ReturnRequest.id == ReturnLine.return_id)
    )
    payments = select(Payment.customer_id, func.sum(Payment.amount).label("total"))
    if customer_id is not None:
        orders = orders.where(Order.customer_id == customer_id)
        credits = credits.where(ReturnRequest.customer_id == customer_id)
        payments = payments.where(Payment.customer_id == customer_id)
    rows = union_all(orders, credits).subquery()
    charges = (
        select(rows.c.customer_id, func.sum(rows.c.amount).label("total"))
        .group_by(rows.c.customer_id)
        .subquery()
    )
    paid = payments.group_by(Payment.customer_id).subquery()
    charged_amount = func.coalesce(charges.c.total, 0)
    paid_amount = func.coalesce(paid.c.total, 0)
    totals = (
        select(
            Customer,
            charged_amount.label("charged"),
            paid_amount.label("paid"),
            (charged_amount - paid_amount).label("balance"),
        )
        .outerjoin(charges, charges.c.customer_id == Customer.id)
        .outerjoin(paid, paid.c.customer_id == Customer.id)
    )
    if customer_id is not None:
        totals = totals.where(Customer.id == customer_id)
    return totals


async def statement(session, customer_id, include_drafts=False):
    orders = (
        select(Order)
        .where(Order.customer_id == customer_id, Order.tbank_demo.is_(False))
        .order_by(Order.id.desc())
    )
    if not include_drafts:
        orders = orders.where(Order.status != "draft")
    totals = (await session.execute(customer_totals(customer_id))).one()
    return {
        "account_orders": (await session.scalars(orders)).all(),
        "credits": (
            await session.execute(
                credited_lines()
                .where(ReturnRequest.customer_id == customer_id)
                .order_by(ReturnCredit.id.desc())
            )
        ).all(),
        "payments": (
            await session.scalars(
                select(Payment)
                .where(Payment.customer_id == customer_id)
                .order_by(Payment.id.desc())
            )
        ).all(),
        "charged": totals.charged,
        "paid": totals.paid,
        "balance": totals.balance,
    }
