from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select

from crm.common import audit, check_version, document_quantities, rounded, text
from crm.models import Product, Stock, StockDocument, StockMovement, Warehouse


async def move_stock(
    session, document, product_id, qty, cost, *, supplier_amount=None, exact_value=None
):
    # Каждый документ заранее держит складскую блокировку; защищены также ещё не существующие остатки.
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, "Товар не найден")
    stock = await session.get(Stock, (document.warehouse_id, product_id))
    if stock is None:
        stock = Stock(
            warehouse_id=document.warehouse_id, product_id=product_id, qty=0, value=Decimal(0)
        )
        session.add(stock)
    remaining_qty = stock.qty + qty
    if remaining_qty < 0:
        raise HTTPException(409, f"Недостаточно на складе: {product.code}. Остаток {stock.qty}")
    if exact_value is not None:
        value = exact_value
    elif qty > 0:
        value = rounded(cost * qty)
    else:
        value = -stock.value if -qty == stock.qty else -rounded(stock.value * (-qty) / stock.qty)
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
    session.add(
        StockMovement(
            document_id=document.id,
            product_id=product_id,
            qty=qty,
            value=value,
            supplier_amount=supplier_amount,
        )
    )
    await session.flush()
    return -value if qty < 0 else value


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
        await move_stock(session, result, line.product_id, -qty, 0, supplier_amount=supplier_amount)
    audit(session, user, "stock.correct", result.id, receipt_id=receipt_id)
    return result


def supplier_receipts():
    amount = func.coalesce(StockMovement.supplier_amount, StockMovement.value)
    return (
        select(StockDocument, func.sum(amount).label("amount"))
        .join(StockMovement, StockMovement.document_id == StockDocument.id)
        .where(StockDocument.kind.in_(("receipt", "receipt_correction")))
        .group_by(StockDocument.id)
    )
