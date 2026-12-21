"""Проведение и сторно фактически принятых товаров по согласованной заявке."""

from collections import Counter

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models import LivePaymentAttempt, Order, ReturnLine, ReturnRequest
from app.services import tbank_accounting
from crm.common import audit, check_version, document_quantities, rounded, text
from crm.finance import guard_charge_reduction
from crm.inventory import all_costs_known, document, move_stock
from crm.models import OrderLineMeta, ReturnCredit, StockDocument, StockMovement
from crm.purchase_costs import receipt_costs_for_items


async def history(session, return_id):
    return (
        await session.scalars(
            select(ReturnCredit)
            .join(ReturnLine, ReturnLine.id == ReturnCredit.return_line_id)
            .where(ReturnLine.return_id == return_id)
            .order_by(ReturnCredit.id)
        )
    ).all()


async def locked_return(session, return_id):
    request = await session.scalar(
        select(ReturnRequest)
        .where(ReturnRequest.id == return_id)
        .with_for_update()
        .options(selectinload(ReturnRequest.lines).selectinload(ReturnLine.item))
    )
    if request is None:
        raise HTTPException(404, "Заявка не найдена")
    await tbank_accounting.lock_customer(session, request.customer_id)
    order = await session.scalar(
        select(Order).where(Order.id == request.order_id).with_for_update()
    )
    pending = tbank_accounting.pending_attempts().where(LivePaymentAttempt.order_id == order.id)
    if await session.scalar(pending.limit(1)):
        raise HTTPException(409, "Сначала уточните результат открытой оплаты Т-Банка")
    if request.status != "approved" or order.status not in ("done", "shipped"):
        raise HTTPException(409, "Для проведения нужна согласованная заявка на отгруженный заказ")
    return request


async def restock_value(session, doc, product_id, qty):
    # Склад уже заблокирован. Распределяем точную сумму отгрузки по принятым единицам,
    # включая прошлые заявки по тому же заказу и сторно ошибочных приёмок.
    source = (
        StockDocument.order_id == doc.order_id,
        StockDocument.warehouse_id == doc.warehouse_id,
    )
    issued_qty, issued_value, cost_known = (
        await session.execute(
            select(-func.sum(StockMovement.qty), -func.sum(StockMovement.value), all_costs_known())
            .join(StockDocument, StockDocument.id == StockMovement.document_id)
            .where(*source, StockDocument.kind == "issue", StockMovement.product_id == product_id)
        )
    ).one()
    returned_qty, returned_value = (
        await session.execute(
            select(
                func.coalesce(func.sum(ReturnCredit.qty), 0),
                func.coalesce(func.sum(ReturnCredit.stock_basis), 0),
            )
            .select_from(ReturnCredit)
            .join(StockDocument, StockDocument.id == ReturnCredit.stock_document_id)
            .join(ReturnLine, ReturnLine.id == ReturnCredit.return_line_id)
            .join(OrderLineMeta, OrderLineMeta.item_id == ReturnLine.order_item_id)
            .where(*source, OrderLineMeta.product_id == product_id)
        )
    ).one()
    if not issued_qty or qty > issued_qty - returned_qty:
        raise HTTPException(409, "Количество превышает остаток исходной отгрузки")
    return rounded((issued_value - returned_value) * qty / (issued_qty - returned_qty)), cost_known


async def receive(session, user, return_id, data):
    request = await locked_return(session, return_id)
    credits = await history(session, return_id)
    check_version(data, credits[-1].id if credits else 0)
    accepted = Counter()
    for credit in credits:
        accepted[credit.return_line_id] += credit.qty
    received = document_quantities(request.lines, data)
    await guard_charge_reduction(
        session, request.customer_id, sum(line.item.price * qty for line, qty in received)
    )
    receipt_costs = await receipt_costs_for_items(
        session, [line.order_item_id for line, _ in received if not line.item.supplier_price]
    )
    movements = []
    for line, qty in received:
        if qty + accepted[line.id] > line.qty:
            raise HTTPException(409, "Количество превышает остаток по заявке")
        credit = ReturnCredit(
            return_line_id=line.id,
            qty=qty,
            price=line.item.price,
            cost=line.item.supplier_price or receipt_costs.get(line.order_item_id, 0),
            actor_id=user.id,
        )
        session.add(credit)
        if data.get("restock") == "yes":
            meta = await session.get(OrderLineMeta, line.order_item_id)
            if meta and meta.issued:
                movements.append((meta.warehouse_id, meta.product_id, credit))
    # Сохраняем порядок блокировок складов, как при отгрузке заказа.
    docs = {}
    for warehouse_id, product_id, credit in sorted(movements, key=lambda row: row[:2]):
        if warehouse_id not in docs:
            docs[warehouse_id] = await document(
                session,
                user.id,
                "return",
                warehouse_id,
                order_id=request.order_id,
                reference=f"Возврат №{return_id}",
            )
        doc = docs[warehouse_id]
        credit.stock_basis, known = await restock_value(session, doc, product_id, credit.qty)
        await move_stock(
            session,
            doc,
            product_id,
            credit.qty,
            credit.cost,
            exact_value=credit.stock_basis,
            source_known=known,
        )
        credit.stock_document_id = doc.id
    audit(
        session,
        user,
        "return.receive",
        return_id,
        quantities={str(line.id): qty for line, qty in received},
    )


async def reverse_credit(session, user, return_id, credit_id, data):
    request = await locked_return(session, return_id)
    credits = await history(session, return_id)
    original = next((credit for credit in credits if credit.id == credit_id), None)
    if original is None:
        raise HTTPException(404, "Проведение не найдено")
    if original.reversal_of or any(c.reversal_of == credit_id for c in credits):
        raise HTTPException(409, "Это проведение уже сторнировано")
    reason = text(data, "reason", 500, True)
    stock_doc = None
    if original.stock_document_id:
        if original.stock_basis is None:
            raise HTTPException(409, "У приёмки отсутствует исходная складская стоимость")
        line = next(line for line in request.lines if line.id == original.return_line_id)
        meta = await session.get(OrderLineMeta, line.order_item_id)
        stock_doc = await document(
            session,
            user.id,
            "return_reversal",
            meta.warehouse_id,
            order_id=request.order_id,
            reference=f"Сторно возврата №{return_id}",
            comment=reason,
        )
        known = await session.scalar(
            select(StockMovement.cost_known).where(
                StockMovement.document_id == original.stock_document_id,
                StockMovement.product_id == meta.product_id,
            )
        )
        if known is None:
            raise HTTPException(409, "Не найдено складское движение приёмки")
        await move_stock(
            session,
            stock_doc,
            meta.product_id,
            -original.qty,
            0,
            exact_value=-original.stock_basis,
            source_known=known,
        )
    session.add(
        ReturnCredit(
            return_line_id=original.return_line_id,
            reversal_of=original.id,
            qty=-original.qty,
            price=original.price,
            cost=original.cost,
            actor_id=user.id,
            reason=reason,
            stock_document_id=stock_doc.id if stock_doc else None,
            stock_basis=-original.stock_basis if stock_doc else None,
        )
    )
    audit(session, user, "return.credit.reverse", credit_id, return_id=return_id, reason=reason)
