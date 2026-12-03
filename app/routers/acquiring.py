"""Оплата заказа на платёжной форме Т-Банка."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.csrf import require_csrf
from app.db import get_session
from app.deps import get_current_customer
from app.models import Customer, Order
from app.services import acquiring
from app.services.tbank import TBankClient, TBankError, parse_notification

router = APIRouter()


async def owned_payment_order(
    order_id: int,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
) -> Order:
    settings = get_settings()
    if not (settings.tbank_demo_enabled or settings.tbank_live_enabled):
        raise HTTPException(404, "Оплата картой недоступна")
    if customer is None:
        raise HTTPException(303, headers={"Location": f"/login?next=/orders/{order_id}"})
    order = await session.scalar(
        select(Order).where(
            Order.id == order_id,
            Order.customer_id == customer.id,
            Order.tbank_demo.is_(settings.tbank_demo_enabled),
            Order.status != "draft",
        )
    )
    if order is None:
        raise HTTPException(404, "Заказ не найден")
    return order


@router.post("/orders/{order_id}/payments/tbank/start", dependencies=[Depends(require_csrf)])
async def start_order_payment(
    session: AsyncSession = Depends(get_session),
    order: Order = Depends(owned_payment_order),
    receipt_choice: Annotated[list[str] | None, Form()] = None,
):
    detail = f"/orders/{order.id}"
    if not order.tbank_demo and not get_settings().tbank_accept_new_payments:
        return RedirectResponse(detail + "?payment_issue=paused", status_code=303)
    if receipt_choice and len(receipt_choice) != 1:
        return RedirectResponse(detail + "?payment_issue=choice", status_code=303)
    try:
        url = await acquiring.start_payment(
            session,
            order,
            TBankClient(get_settings()),
            receipt_choice=receipt_choice[0] if receipt_choice else None,
        )
    except acquiring.ReceiptChoiceChanged:
        return RedirectResponse(detail + "?payment_issue=choice", status_code=303)
    except (TBankError, acquiring.AcquiringError, SQLAlchemyError):
        return RedirectResponse(detail + "?payment_issue=start", status_code=303)
    return RedirectResponse(url or detail, status_code=303)


@router.post("/orders/{order_id}/payments/tbank/refresh", dependencies=[Depends(require_csrf)])
async def refresh_order_payment(
    session: AsyncSession = Depends(get_session),
    order: Order = Depends(owned_payment_order),
):
    detail = f"/orders/{order.id}"
    try:
        await acquiring.refresh_payment(session, order, TBankClient(get_settings()))
    except (TBankError, acquiring.AcquiringError, SQLAlchemyError):
        detail += "?payment_issue=refresh"
    return RedirectResponse(detail, status_code=303)


@router.post("/payments/tbank/notification", response_class=PlainTextResponse)
async def notification(request: Request, session: AsyncSession = Depends(get_session)):
    settings = get_settings()
    if not (settings.tbank_demo_enabled or settings.tbank_live_enabled):
        raise HTTPException(404)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            return PlainTextResponse("Invalid notification", status_code=413)
        body.extend(chunk)
    try:
        event = parse_notification(bytes(body), settings)
    except TBankError:
        return PlainTextResponse("Invalid notification", status_code=400)
    try:
        await acquiring.apply_notification(session, event, TBankClient(settings))
    except acquiring.AcquiringError:
        return PlainTextResponse("Invalid notification", status_code=400)
    except (TBankError, SQLAlchemyError):
        return PlainTextResponse("Temporary failure", status_code=503)
    return PlainTextResponse("OK")
