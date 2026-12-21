"""Сверка спорных попыток интернет-оплаты менеджером."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.services import acquiring, tbank_accounting
from app.services.tbank import TBankClient, TBankError
from crm import orders
from crm.common import audit, finish, manager, mutation, redirect, text

router = APIRouter()


@router.post("/orders/{order_id}/payments/tbank/reconcile")
async def reconcile_payment(
    order_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    action = f"tbank.release:{order_id}"
    data, op, replay = await mutation(request, session, user, action, preflight=True)
    if replay:
        return redirect(op.result)
    bank_order_id = text(data, "bank_order_id", 32, True)
    reference = text(data, "bank_reference", 150, True)
    if data.get("confirmed_absent") != "yes":
        raise HTTPException(422, "Подтвердите отсутствие платежа по данным Т-Банка")
    if not get_settings().tbank_live_enabled:
        raise HTTPException(409, "Рабочий терминал Т-Банка отключён")
    client = TBankClient(get_settings())
    try:
        order, _ = await orders.get_order(session, order_id, True)
        await acquiring.require_unresolved_init(session, order, client, bank_order_id)
        # Не держим соединение и блокировки менеджера/заказа во время запроса к банку.
        await session.commit()
        if await acquiring.check_bank_order(session, order_id, bank_order_id, client):
            raise HTTPException(409, "Банк нашёл платёж. Обновите карточку и проверьте его статус")
        # После I/O повторно проверяем права, ключ формы и ту же попытку под блокировкой.
        _, op, replay = await mutation(request, session, user, action)
        if replay:
            return redirect(op.result)
        order, _ = await orders.get_order(session, order_id, True)
        attempt = await acquiring.require_unresolved_init(session, order, client, bank_order_id)
    except TBankError:
        raise HTTPException(
            503, "Т-Банк не подтвердил результат проверки. Резерв не снят"
        ) from None
    except acquiring.AcquiringError:
        raise HTTPException(
            409, "Данные платежа изменились или не совпали. Обновите карточку"
        ) from None
    attempt.status = tbank_accounting.LOCAL_RELEASED
    audit(
        session,
        user,
        "tbank.release",
        order_id,
        attempt_id=attempt.id,
        bank_order_id=bank_order_id,
        amount=attempt.amount,
        bank_reference=reference,
        check_order="empty",
    )
    return await finish(session, op, f"/crm/orders/{order_id}")
