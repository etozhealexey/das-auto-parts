from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Customer
from crm import finance
from crm.common import finish, integer, manager, mutation, redirect, render, text
from crm.models import CashAccount, CashEntry

router = APIRouter()


@router.get("/money")
async def money_page(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    page = integer(request.query_params.get("page", 1), 1, 100000)
    accounts = (await session.scalars(select(CashAccount).order_by(CashAccount.id))).all()
    clients = (await session.scalars(select(Customer).order_by(Customer.name))).all()
    entries = (
        await session.scalars(
            select(CashEntry).order_by(CashEntry.id.desc()).offset((page - 1) * 100).limit(101)
        )
    ).all()
    reversed_ids = set(
        (
            await session.scalars(
                select(CashEntry.reversal_of).where(
                    CashEntry.reversal_of.in_([e.id for e in entries])
                )
            )
        ).all()
    )
    return render(
        request,
        user,
        "money.html",
        active="money",
        accounts=accounts,
        account_names={a.id: a.name for a in accounts},
        clients=clients,
        client_names={c.id: c.name for c in clients},
        entries=entries[:100],
        more=len(entries) > 100,
        page=page,
        reversed_ids=reversed_ids,
    )


@router.post("/money")
async def cash_create(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    data, op, replay = await mutation(request, session, user, "cash.create")
    if replay:
        return redirect(op.result)
    await finance.record(session, user, data)
    return await finish(session, op, "/crm/money")


@router.post("/customers/{client_id}/payments")
async def payment_create(
    client_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"payment.create:{client_id}")
    if replay:
        return redirect(op.result)
    entry = await finance.record(session, user, data, client_id)
    return await finish(
        session,
        op,
        f"/crm/orders/{entry.order_id}" if entry.order_id else f"/crm/customers/{client_id}",
    )


@router.post("/money/{entry_id}/reverse")
async def cash_reverse(
    entry_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"cash.reverse:{entry_id}")
    if replay:
        return redirect(op.result)
    await finance.reverse(session, user, entry_id, text(data, "reason", 500, True))
    return await finish(session, op, "/crm/money")


@router.post("/payments/{payment_id}/reverse")
async def payment_reverse(
    payment_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"payment.reverse:{payment_id}")
    if replay:
        return redirect(op.result)
    client = await finance.reverse_payment(
        session, user, payment_id, text(data, "reason", 500, True)
    )
    return await finish(session, op, f"/crm/customers/{client}")
