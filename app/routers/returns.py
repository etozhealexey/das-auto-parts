"""Форма заявки на возврат, история покупателя и обработка менеджером."""

import secrets

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.csrf import form_data
from app.db import get_session
from app.models import Order, ReturnLine, ReturnRequest
from app.routers.account import member, redirect, render
from app.services import returns as service

router = APIRouter()


def private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def owned_order(session, order_id, customer):
    order = await session.scalar(select(Order).where(
        Order.id == order_id, Order.customer_id == customer.id, Order.status != "draft",
        Order.tbank_demo.is_(False),
    ).options(selectinload(Order.items)))
    if order is None:
        raise HTTPException(404, "Заказ не найден")
    return order


async def form_response(request, session, customer, order, *, fragment=False, error=None, values=None, status=200):
    used = await service.used_quantities(session, order.id)
    remaining = {item.id: max(0, item.qty - used.get(item.id, 0)) for item in order.items}
    values = values or {"request_key": secrets.token_hex(16), "reason": "", "comment": ""}
    response = render(
        request, customer, "partials/return_form.html" if fragment else "return_form.html",
        active="orders", order=order, remaining=remaining, values=values, error=error,
        can_submit=order.status != "cancelled" and any(remaining.values()),
    )
    response.status_code = status
    return private(response)


@router.get("/orders/{order_id}/return")
async def return_form(
    order_id: int, request: Request, fragment: bool = Query(False),
    customer=Depends(member), session: AsyncSession = Depends(get_session),
):
    order = await owned_order(session, order_id, customer)
    return await form_response(request, session, customer, order, fragment=fragment)


@router.post("/orders/{order_id}/return")
async def return_submit(
    order_id: int, request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    order = await owned_order(session, order_id, customer)
    wants_json = "application/json" in request.headers.get("accept", "")
    try:
        quantities = {}
        for key in data:
            if not key.startswith("qty_"):
                continue
            if len(data.getlist(key)) != 1:
                raise service.ReturnError("Повторяющееся количество товара")
            try:
                item_id, qty = int(key[4:]), int(data[key] or "0")
            except (ValueError, TypeError):
                raise service.ReturnError("Укажите целое количество товара") from None
            if qty < 0:
                raise service.ReturnError("Количество не может быть отрицательным")
            if qty:
                quantities[item_id] = qty
        result = await service.create_request(
            session, customer.id, order_id, str(data.get("request_key", "")),
            str(data.get("reason", "")), str(data.get("comment", "")), quantities,
        )
    except service.ReturnError as exc:
        await session.rollback()
        if wants_json:
            return private(JSONResponse({"detail": str(exc)}, status_code=exc.status_code))
        await session.refresh(customer)
        order = await owned_order(session, order_id, customer)
        return await form_response(
            request, session, customer, order, error=str(exc), values=dict(data), status=exc.status_code
        )
    url = f"/returns/{result.id}?created=1"
    if wants_json:
        return private(JSONResponse({"ok": True, "url": url, "id": result.id}))
    return redirect(url)


async def list_requests(request, session, customer, *, manager_view=False):
    query = select(ReturnRequest).options(selectinload(ReturnRequest.order), selectinload(ReturnRequest.customer))
    if not manager_view:
        query = query.where(ReturnRequest.customer_id == customer.id)
    items = (await session.scalars(query.order_by(ReturnRequest.id.desc()).limit(200))).all()
    return private(render(request, customer, "returns.html", active="manager" if manager_view else "orders",
                          returns=items, return_statuses=service.STATUSES, manager_view=manager_view))


@router.get("/returns")
async def returns_list(request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session)):
    return await list_requests(request, session, customer)




async def detail(request, session, customer, return_id, *, manager_view=False, error=None, values=None):
    query = select(ReturnRequest).where(ReturnRequest.id == return_id).options(
        selectinload(ReturnRequest.order), selectinload(ReturnRequest.customer),
        selectinload(ReturnRequest.lines).selectinload(ReturnLine.item),
    )
    if not manager_view:
        query = query.where(ReturnRequest.customer_id == customer.id)
    result = await session.scalar(query)
    if result is None:
        raise HTTPException(404, "Заявка не найдена")
    return private(render(
        request, customer, "return_detail.html", active="manager" if manager_view else "orders",
        item=result, manager_view=manager_view, return_statuses=service.STATUSES,
        allowed_statuses=(result.status, *service.TRANSITIONS[result.status]),
        error=error, values=values or {},
    ))


@router.get("/returns/{return_id}")
async def return_detail(return_id: int, request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session)):
    return await detail(request, session, customer, return_id)
