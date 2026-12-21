import calendar
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.db import get_session
from app.models import Customer, LivePaymentAttempt, Order, PaymentMethod, ReturnLine, ReturnRequest
from app.services import acquiring
from app.services import returns as returns_service
from app.services.settlements import customer_totals
from crm import orders, purchase_costs, return_credits
from crm.common import (
    COLORS,
    STATUS,
    TZ,
    audit,
    finish,
    integer,
    local,
    manager,
    mutation,
    redirect,
    render,
    templates,
    text,
)
from crm.models import (
    Audit,
    CashAccount,
    OrderLineMeta,
    OrderMeta,
    PrintDocument,
    StockMovement,
    Warehouse,
)
from crm.report_profit import stock_issues

router = APIRouter()


@router.get("/")
async def calendar_page(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    today = datetime.now(TZ).date()
    try:
        chosen = datetime.strptime(request.query_params.get("date", str(today)), "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(422, "Некорректная дата") from None
    if not 2000 <= chosen.year <= 2100:
        raise HTTPException(422, "Дата вне допустимого диапазона")
    mode = request.query_params.get("view", "month")
    if mode not in ("month", "week", "day"):
        raise HTTPException(422, "Неизвестный вид календаря")
    if mode == "month":
        first = chosen.replace(day=1)
        start = first - timedelta(days=first.weekday())
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        end = last + timedelta(days=7 - last.weekday())
        previous = (first - timedelta(days=1)).replace(day=1)
        following = last + timedelta(days=1)
    else:
        start = chosen - timedelta(days=chosen.weekday()) if mode == "week" else chosen
        end = start + timedelta(days=7 if mode == "week" else 1)
        previous = start - (end - start)
        following = end
    stamp = func.coalesce(OrderMeta.start, Order.created_at)
    rows = (
        await session.execute(
            select(Order, OrderMeta)
            .outerjoin(OrderMeta, OrderMeta.order_id == Order.id)
            .options(selectinload(Order.customer))
            .where(
                stamp >= datetime.combine(start, datetime.min.time(), TZ),
                stamp < datetime.combine(end, datetime.min.time(), TZ),
            )
            .order_by(stamp, Order.id)
        )
    ).all()
    days = []
    cursor = start
    while cursor < end:
        entries = [
            {
                "order": o,
                "meta": m,
                "time": local(m.start if m else o.created_at),
                "color": (m.color if m and m.color else COLORS.get(o.status, "#8792a2")),
            }
            for o, m in rows
            if local(m.start if m else o.created_at).date() == cursor
        ]
        days.append(
            {
                "date": cursor,
                "entries": entries,
                "today": cursor == today,
                "outside": cursor.month != chosen.month,
            }
        )
        cursor += timedelta(days=1)
    return render(
        request,
        user,
        "calendar.html",
        active="calendar",
        days=days,
        chosen=chosen,
        today=today,
        previous=previous,
        following=following,
        mode=mode,
    )


@router.get("/orders")
async def order_list(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    q = request.query_params.get("q", "").strip()[:200]
    status = request.query_params.get("status", "")
    page = integer(request.query_params.get("page", 1), 1, 100000)
    query = (
        select(Order).join(Customer).options(selectinload(Order.customer)).order_by(Order.id.desc())
    )
    if q:
        query = query.where(
            or_(
                Order.contact_name.ilike(f"%{q}%"),
                Order.phone.ilike(f"%{q}%"),
                Order.number.ilike(f"%{q}%"),
                Customer.name.ilike(f"%{q}%"),
                Customer.contact_name.ilike(f"%{q}%"),
                Customer.phone.ilike(f"%{q}%"),
            )
        )
    if status:
        if status not in STATUS:
            raise HTTPException(422, "Неизвестный статус")
        query = query.where(Order.status == status)
    count = await session.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    items = (await session.scalars(query.offset((page - 1) * 100).limit(100))).all()
    return render(
        request,
        user,
        "orders.html",
        active="orders",
        items=items,
        q=q,
        status_filter=status,
        page=page,
        total=count,
    )


@router.get("/orders/new")
async def new_order(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    clients = (
        await session.scalars(
            select(Customer).where(Customer.is_active.is_(True)).order_by(Customer.name)
        )
    ).all()
    date = request.query_params.get("date", datetime.now(TZ).date().isoformat())
    return render(
        request,
        user,
        "order_new.html",
        active="orders",
        clients=clients,
        date=date,
        selected=request.query_params.get("customer_id", ""),
    )


@router.post("/orders/new")
async def create_order(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    data, op, replay = await mutation(request, session, user, "order.create")
    if replay:
        return redirect(op.result)
    result = await orders.create_order(session, user, data)
    return await finish(session, op, f"/crm/orders/{result.id}")


@router.get("/orders/{order_id}")
async def detail(
    order_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    order, meta = await orders.get_order(session, order_id)
    if order.tbank_demo:
        return render(
            request,
            user,
            "test_payment.html",
            active="orders",
            order=order,
            payment=await acquiring.payment_view(session, order.id),
        )
    line_meta = {
        m.item_id: m
        for m in (
            await session.scalars(
                select(OrderLineMeta).where(OrderLineMeta.item_id.in_([i.id for i in order.items]))
            )
        ).all()
    }
    warehouses = (await session.scalars(select(Warehouse).order_by(Warehouse.id))).all()
    accounts = (await session.scalars(select(CashAccount).order_by(CashAccount.id))).all()
    documents = (
        await session.scalars(
            select(PrintDocument)
            .where(PrintDocument.order_id == order.id)
            .order_by(PrintDocument.id.desc())
        )
    ).all()
    lock_reason = await orders.line_lock_reason(session, order, meta)
    issues = (
        await stock_issues(session, [order.id]) if any(m.issued for m in line_meta.values()) else {}
    )
    card_payment = (
        await acquiring.payment_view(session, order.id, live=True)
        if get_settings().tbank_live_enabled
        and order.payment_method != PaymentMethod.CASH_ON_DELIVERY
        and not (meta and meta.manual)
        else None
    )
    return render(
        request,
        user,
        "order.html",
        active="orders",
        order=order,
        meta=meta,
        line_meta=line_meta,
        unpriced_issues={item_id for item_id, issue in issues.items() if not issue.cost_known},
        line_lock_reason=lock_reason,
        linked_receipts=await purchase_costs.linked_receipts(
            session, [m.item_id for m in line_meta.values() if m.cost_receipt_movement_id]
        ),
        receipt_selectable={
            i.id
            for i in order.items
            if purchase_costs.can_link_receipt(order, meta, i, line_meta.get(i.id))
        },
        warehouses={w.id: w.name for w in warehouses},
        accounts=accounts,
        documents=documents,
        booked_bank_receipts=(
            await session.execute(
                select(
                    LivePaymentAttempt.payment_id,
                    LivePaymentAttempt.receipt_method,
                    LivePaymentAttempt.status,
                    select(Audit.id)
                    .where(
                        Audit.action == "tbank.release",
                        Audit.entity == str(order.id),
                        Audit.details["bank_order_id"].as_string()
                        == LivePaymentAttempt.bank_order_id,
                    )
                    .exists()
                    .label("after_release"),
                )
                .where(
                    LivePaymentAttempt.order_id == order.id,
                    LivePaymentAttempt.booked_payment_id.is_not(None),
                )
                .order_by(LivePaymentAttempt.id)
            )
        ).all(),
        card_payment=card_payment,
        unresolved_init=(
            await acquiring.unresolved_init(session, order)
            if card_payment and card_payment.awaiting_result
            else None
        ),
        start=local(meta.start if meta else order.created_at).strftime("%Y-%m-%dT%H:%M"),
        end=local(meta.end if meta else order.created_at).strftime("%Y-%m-%dT%H:%M"),
        balance=(await session.execute(customer_totals(order.customer_id))).one().balance,
    )


@router.post("/orders/{order_id}")
async def save(
    order_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"order.save:{order_id}")
    if replay:
        return redirect(op.result)
    order, meta = await orders.get_order(session, order_id, True)
    await orders.save_order(session, user, order, meta, data)
    return await finish(session, op, f"/crm/orders/{order_id}")


@router.post("/orders/{order_id}/lines")
async def add_line(
    order_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"order.line.add:{order_id}")
    if replay:
        return redirect(op.result)
    order, meta = await orders.get_order(session, order_id, True)
    await orders.add_line(session, user, order, meta, data)
    return await finish(session, op, f"/crm/orders/{order_id}")


@router.post("/orders/{order_id}/lines/{item_id}")
async def edit_line(
    order_id: int,
    item_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"order.line.edit:{item_id}")
    if replay:
        return redirect(op.result)
    order, meta = await orders.get_order(session, order_id, True)
    await orders.edit_line(session, user, order, meta, item_id, data)
    return await finish(session, op, f"/crm/orders/{order_id}")


async def receipt_line(session, order, meta, item_id):
    item = next((i for i in order.items if i.id == item_id), None)
    if item is None:
        raise HTTPException(404, "Позиция не найдена")
    line = await session.get(OrderLineMeta, item.id)
    if not purchase_costs.can_link_receipt(order, meta, item, line):
        raise HTTPException(409, "Выбор прихода для этой позиции недоступен")
    return item, line


@router.get("/orders/{order_id}/lines/{item_id}/receipt")
async def choose_receipt(
    order_id: int,
    item_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    order, meta = await orders.get_order(session, order_id)
    item, line = await receipt_line(session, order, meta, item_id)
    page = integer(request.query_params.get("page", 1), 1, 100000)
    options = purchase_costs.receipt_options(purchase_costs.purchase_cutoff(order, meta)).where(
        StockMovement.product_id == line.product_id
    )
    rows = (await session.execute(options.offset((page - 1) * 50).limit(51))).all()
    return render(
        request,
        user,
        "line_receipt.html",
        active="orders",
        order=order,
        meta=meta,
        item=item,
        rows=rows[:50],
        page=page,
        more=len(rows) > 50,
    )


@router.post("/orders/{order_id}/lines/{item_id}/receipt")
async def bind_receipt(
    order_id: int,
    item_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(
        request, session, user, f"order.line.receipt:{order_id}:{item_id}"
    )
    if replay:
        return redirect(op.result)
    order, meta = await orders.get_order(session, order_id, True)
    orders.version(meta, data)
    item, line = await receipt_line(session, order, meta, item_id)
    await purchase_costs.link_receipt(
        session, user, order, meta, item, line, integer(data.get("movement_id"), 1, 2147483647)
    )
    return await finish(session, op, f"/crm/orders/{order_id}")


@router.get("/returns")
async def returns_list(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    page = integer(request.query_params.get("page", 1), 1, 100000)
    query = (
        select(ReturnRequest)
        .options(selectinload(ReturnRequest.customer), selectinload(ReturnRequest.order))
        .order_by(ReturnRequest.id.desc())
    )
    status = request.query_params.get("status", "")
    if status:
        if status not in returns_service.STATUSES:
            raise HTTPException(422, "Неизвестный статус")
        query = query.where(ReturnRequest.status == status)
    items = (await session.scalars(query.offset((page - 1) * 100).limit(101))).all()
    return render(
        request,
        user,
        "returns.html",
        active="returns",
        items=items[:100],
        more=len(items) > 100,
        page=page,
        status_filter=status,
        return_statuses=returns_service.STATUSES,
    )


@router.get("/returns/{return_id}")
async def return_detail(
    return_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    item = await session.scalar(
        select(ReturnRequest)
        .where(ReturnRequest.id == return_id)
        .options(
            selectinload(ReturnRequest.customer),
            selectinload(ReturnRequest.order),
            selectinload(ReturnRequest.lines).selectinload(ReturnLine.item),
        )
    )
    if not item:
        raise HTTPException(404, "Заявка не найдена")
    credits = await return_credits.history(session, item.id)
    return render(
        request,
        user,
        "return.html",
        active="returns",
        item=item,
        return_statuses=returns_service.STATUSES,
        credits=credits,
        reversed_ids={c.reversal_of for c in credits if c.reversal_of},
        credit_version=credits[-1].id if credits else 0,
        remaining={
            line.id: line.qty - sum(c.qty for c in credits if c.return_line_id == line.id)
            for line in item.lines
        },
        allowed=(item.status, *returns_service.TRANSITIONS[item.status]),
        values={},
        error=None,
    )


@router.post("/returns/{return_id}")
async def return_save(
    return_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"return.save:{return_id}")
    if replay:
        return redirect(op.result)
    op.result = f"/crm/returns/{return_id}"
    # Общий сервис возвратов сам выполняет commit; операция и аудит сохраняются вместе с решением.
    audit(session, user, "return.save", return_id, status=text(data, "status", 20))
    try:
        await returns_service.change_status(
            session,
            return_id,
            user.id,
            text(data, "status", 20),
            text(data, "manager_comment", 2000),
        )
    except returns_service.ReturnError as exc:
        if "application/json" in request.headers.get("accept", ""):
            raise HTTPException(exc.status_code, str(exc)) from None
        await session.rollback()
        await session.refresh(user)
        response = await return_detail(return_id, request, user, session)
        context = {**response.context, "error": str(exc), "values": dict(data)}
        return templates.TemplateResponse(
            request, "return.html", context, status_code=exc.status_code
        )
    return redirect(op.result)


@router.post("/returns/{return_id}/receive")
async def receive_return(
    return_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"return.receive:{return_id}")
    if replay:
        return redirect(op.result)
    await return_credits.receive(session, user, return_id, data)
    return await finish(session, op, f"/crm/returns/{return_id}")


@router.post("/returns/{return_id}/credits/{credit_id}/reverse")
async def reverse_return(
    return_id: int,
    credit_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(
        request, session, user, f"return.reverse:{return_id}:{credit_id}"
    )
    if replay:
        return redirect(op.result)
    await return_credits.reverse_credit(session, user, return_id, credit_id, data)
    return await finish(session, op, f"/crm/returns/{return_id}")
