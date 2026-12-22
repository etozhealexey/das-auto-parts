from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import case, func, select, tuple_
from sqlalchemy.orm import aliased

from app.models import Order, OrderItem
from crm.common import audit, check_version, document_quantities, rounded, text
from crm.models import (
    OrderLineMeta,
    OrderMeta,
    Product,
    Stock,
    StockDocument,
    StockMovement,
    Warehouse,
)

RESERVING_STATUSES = ("new", "waiting", "confirmed")


def warehouse_demand():
    return (
        select(
            OrderLineMeta.warehouse_id,
            OrderLineMeta.product_id,
            func.sum(OrderItem.qty).label("qty"),
        )
        .join(OrderItem, OrderItem.id == OrderLineMeta.item_id)
        .where(OrderLineMeta.warehouse_id.is_not(None), OrderLineMeta.issued.is_(False))
        .group_by(OrderLineMeta.warehouse_id, OrderLineMeta.product_id)
    )


def reservations(exclude_order_id=None):
    query = (
        warehouse_demand()
        .join(Order, Order.id == OrderItem.order_id)
        .join(OrderMeta, OrderMeta.order_id == Order.id)
        .where(
            OrderMeta.manual.is_(True),
            Order.tbank_demo.is_(False),
            Order.status.in_(RESERVING_STATUSES),
        )
    )
    if exclude_order_id is not None:
        query = query.where(Order.id != exclude_order_id)
    return query


def stock_balances(*, exclude_order_id=None, product_id=None):
    """Физический остаток и резерв на одном снимке, включая старые заказы без прихода."""
    stock = select(Stock)
    booked = reservations(exclude_order_id)
    if product_id is not None:
        stock = stock.where(Stock.product_id == product_id)
        booked = booked.where(OrderLineMeta.product_id == product_id)
    stock, booked = stock.subquery(), booked.subquery()
    on_hand = func.coalesce(stock.c.qty, 0)
    reserved = func.coalesce(booked.c.qty, 0)
    return (
        select(
            func.coalesce(stock.c.warehouse_id, booked.c.warehouse_id).label("warehouse_id"),
            func.coalesce(stock.c.product_id, booked.c.product_id).label("product_id"),
            on_hand.label("on_hand"),
            reserved.label("reserved"),
            (on_hand - reserved).label("free"),
            stock.c.value,
            stock.c.unpriced_qty,
        )
        .select_from(stock)
        .join(
            booked,
            (stock.c.warehouse_id == booked.c.warehouse_id)
            & (stock.c.product_id == booked.c.product_id),
            full=True,
        )
        .subquery()
    )


def stock_rows(product_id=None):
    balances = stock_balances(product_id=product_id)
    return (
        select(balances, Product, Warehouse.name.label("warehouse_name"))
        .select_from(balances)
        .join(Product, Product.id == balances.c.product_id)
        .join(Warehouse, Warehouse.id == balances.c.warehouse_id)
        .order_by(Product.name, Warehouse.name, Product.id)
    )


async def require_free_stock(session, warehouse_id, product_id, requested, free):
    if requested > free:
        product = await session.get(Product, product_id)
        warehouse = await session.get(Warehouse, warehouse_id)
        raise HTTPException(
            409,
            f"Недостаточно на складе «{warehouse.name}» для {product.code}. "
            f"Требуется {requested} шт., свободно {max(0, free)} шт. "
            "Проверьте открытые заказы и остаток.",
        )


async def check_order_stock(session, order_id, warehouse_id=None, product_id=None):
    demand = warehouse_demand().where(OrderItem.order_id == order_id)
    if warehouse_id is not None:
        demand = demand.where(
            OrderLineMeta.warehouse_id == warehouse_id, OrderLineMeta.product_id == product_id
        )
    needed = {(w, p): qty for w, p, qty in await session.execute(demand)}
    if not needed:
        return
    for wid in sorted({w for w, _ in needed}):
        await lock_warehouse(session, wid)
    # Отдельный SELECT после ожидания блокировок видит уже проведённые резервы.
    balances = stock_balances(exclude_order_id=order_id, product_id=product_id)
    w, p = balances.c.warehouse_id, balances.c.product_id
    rows = await session.execute(
        select(w, p, balances.c.free).where(tuple_(w, p).in_(list(needed)))
    )
    available = {(w, p): free for w, p, free in rows}
    for (wid, pid), qty in needed.items():
        await require_free_stock(session, wid, pid, qty, available.get((wid, pid), 0))


def stock_valuation(stock, qty, cost, exact_value, source_known):
    """Сумма движения, достоверность её оценки и неоценённое количество после него."""
    missing = stock.unpriced_qty
    if qty > 0:
        known = cost is not None if source_known is None else source_known
        value = exact_value if exact_value is not None else rounded((cost or Decimal(0)) * qty)
        if not known and missing is not None:
            missing += qty
        return value, known, missing

    remaining = stock.qty + qty
    if exact_value is not None:
        # Сторно возвращает ровно ту же сумму, даже при изменении средней стоимости.
        if missing is not None:
            missing += 0 if source_known else qty
            if not 0 <= missing <= remaining:
                missing = None
        return exact_value, source_known, missing if remaining else 0

    if source_known is not None and missing is not None:
        # Исправление конкретного прихода. До первого смешанного списания
        # доля с известной закупкой оценивается отдельно, по её средней цене.
        if not source_known and missing >= -qty:
            return -stock.unpriced_value if missing == -qty else Decimal(0), False, missing + qty
        priced = stock.qty - missing
        if source_known and priced >= -qty:
            return rounded((stock.value - stock.unpriced_value) * qty / priced), True, missing

    value = rounded(stock.value * qty / stock.qty)
    if missing == 0 or not remaining:
        return value, missing == 0, 0
    # После пропорционального расхода смешанного остатка точная средняя
    # неизвестна до исчерпания остатка. Однородный остаток можно учесть точно.
    return value, False, remaining if missing == stock.qty else None


async def move_stock(
    session,
    document,
    product_id,
    qty,
    cost,
    *,
    supplier_amount=None,
    exact_value=None,
    source_known=None,
):
    # Каждый документ заранее держит складскую блокировку; защищены также ещё не существующие остатки.
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, "Товар не найден")
    stock = await session.get(Stock, (document.warehouse_id, product_id))
    if stock is None:
        stock = Stock(
            warehouse_id=document.warehouse_id,
            product_id=product_id,
            qty=0,
            value=Decimal(0),
            unpriced_qty=0,
            unpriced_value=Decimal(0),
        )
        session.add(stock)
    remaining_qty = stock.qty + qty
    if remaining_qty < 0:
        raise HTTPException(409, f"Недостаточно на складе: {product.code}. Остаток {stock.qty}")
    if qty < 0:
        own_order = document.order_id if document.kind == "issue" else None
        booked = (
            reservations(own_order)
            .where(
                OrderLineMeta.warehouse_id == document.warehouse_id,
                OrderLineMeta.product_id == product_id,
            )
            .subquery()
        )
        reserved = await session.scalar(select(booked.c.qty)) or 0
        await require_free_stock(
            session, document.warehouse_id, product_id, -qty, stock.qty - reserved
        )
    value, known, unpriced_qty = stock_valuation(stock, qty, cost, exact_value, source_known)
    remaining_value = stock.value + value
    if remaining_value < 0 or (remaining_qty == 0 and remaining_value != 0):
        raise HTTPException(
            409,
            f"Невозможно списать исходную стоимость {product.code}: проверьте последующие движения по складу",
        )
    if remaining_qty > 100000000 or remaining_value > Decimal("99999999999999.99"):
        raise HTTPException(422, "Превышен допустимый остаток")
    stock.qty = remaining_qty
    stock.value = remaining_value
    # Возврат неоценённой смешанной отгрузки содержит часть учётной суммы.
    # Храним её отдельно до сторно или следующего усреднения остатка.
    unpriced_value = stock.unpriced_value + (0 if known else value)
    if (
        unpriced_qty is not None
        and remaining_qty
        and (not 0 <= unpriced_value <= remaining_value or (not unpriced_qty and unpriced_value))
    ):
        unpriced_qty = None
    stock.unpriced_qty = unpriced_qty
    stock.unpriced_value = unpriced_value if unpriced_qty else Decimal(0)
    session.add(
        StockMovement(
            document_id=document.id,
            product_id=product_id,
            qty=qty,
            value=value,
            supplier_amount=supplier_amount,
            cost_known=known,
        )
    )
    await session.flush()
    return abs(value) if known else None


def all_costs_known():
    return func.count().filter(StockMovement.cost_known.is_(False)) == 0


async def lock_warehouse(session, warehouse_id):
    # FOR NO KEY UPDATE сериализует складские операции и совместим с KEY SHARE,
    # взятым при сохранении ссылки строки заказа на склад. Не повышаем до FOR UPDATE.
    warehouse = await session.scalar(
        select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update(key_share=True)
    )
    if warehouse is None:
        raise HTTPException(404, "Склад не найден")
    return warehouse


async def document(session, actor_id, kind, warehouse_id, **values):
    await lock_warehouse(session, warehouse_id)
    # Сравниваем с моментом реализации по времени проведения документа после блокировки склада.
    result = StockDocument(
        actor_id=actor_id,
        kind=kind,
        warehouse_id=warehouse_id,
        created_at=datetime.now(UTC),
        **values,
    )
    session.add(result)
    await session.flush()
    return result


async def receipt_corrections(session, receipt_id):
    rows = (
        await session.execute(
            select(StockDocument.id, StockMovement.product_id, StockMovement.qty)
            .join(StockMovement, StockMovement.document_id == StockDocument.id)
            .where(StockDocument.correction_of == receipt_id)
        )
    ).all()
    corrected = {}
    for _, product_id, qty in rows:
        corrected[product_id] = corrected.get(product_id, 0) - qty
    return max((row.id for row in rows), default=0), corrected


async def correct_receipt(session, user, receipt_id, data):
    receipt = await session.scalar(
        select(StockDocument).where(StockDocument.id == receipt_id).with_for_update()
    )
    if receipt is None:
        raise HTTPException(404, "Накладная не найдена")
    if receipt.kind != "receipt":
        raise HTTPException(409, "Исправить можно исходную приходную накладную")
    current, corrected = await receipt_corrections(session, receipt_id)
    check_version(data, current)
    lines = (
        await session.scalars(select(StockMovement).where(StockMovement.document_id == receipt_id))
    ).all()
    corrections = document_quantities(lines, data)
    result = await document(
        session,
        user.id,
        "receipt_correction",
        receipt.warehouse_id,
        party_id=receipt.party_id,
        correction_of=receipt.id,
        reference=f"Исправление накладной №{receipt.id}",
        comment=text(data, "reason", 500, True),
    )
    for line, qty in corrections:
        if qty + corrected.get(line.product_id, 0) > line.qty:
            raise HTTPException(409, "Исправление превышает количество по накладной")
        supplier_amount = -rounded(line.value * qty / line.qty)
        await move_stock(
            session,
            result,
            line.product_id,
            -qty,
            0,
            supplier_amount=supplier_amount,
            source_known=line.cost_known,
        )
    audit(session, user, "stock.correct", result.id, receipt_id=receipt_id)
    return result


def supplier_receipts():
    amount = func.coalesce(StockMovement.supplier_amount, StockMovement.value)
    # Расчёты с поставщиком зависят от закупки в исходной накладной.
    # Оценка самого списания по средней на складе может отличаться.
    original = aliased(StockMovement)
    missing = case((original.cost_known.is_(False), StockMovement.qty), else_=0)
    return (
        select(
            StockDocument, func.sum(amount).label("amount"), func.sum(missing).label("unpriced_qty")
        )
        .join(StockMovement, StockMovement.document_id == StockDocument.id)
        .join(
            original,
            (original.document_id == func.coalesce(StockDocument.correction_of, StockDocument.id))
            & (original.product_id == StockMovement.product_id),
        )
        .where(StockDocument.kind.in_(("receipt", "receipt_correction")))
        .group_by(StockDocument.id)
    )
