from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from crm.common import audit, check_version, document_quantities, rounded, text
from crm.models import Product, Stock, StockDocument, StockMovement, Warehouse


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
    warehouse = await session.scalar(
        select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update()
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
