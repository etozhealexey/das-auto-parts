"""Подтверждённая менеджером закупочная цена конкретной позиции «Под заказ»."""

from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from crm.common import audit, rounded
from crm.models import OrderLineMeta, StockDocument, StockMovement, Warehouse


def can_link_receipt(order, meta, item, line):
    if not (meta and meta.manual and line and item.provider == "crm"):
        return False
    if line.warehouse_id is not None or line.issued or order.status == "cancelled":
        return False
    if order.status in ("done", "shipped"):
        return not item.supplier_price and line.cost_receipt_movement_id is None
    # Заявка на возврат фиксирует состав и цену продажи, но не выбор закупки.
    return not item.supplier_price or line.cost_receipt_movement_id is not None


def purchase_cutoff(order, meta):
    if order.status in ("done", "shipped"):
        return meta.completed_at or order.created_at
    return datetime.now(UTC)


def receipt_options(cutoff):
    correction = aliased(StockDocument)
    adjustment = aliased(StockMovement)
    corrected_qty = (
        select(func.coalesce(func.sum(adjustment.qty), 0))
        .select_from(correction)
        .join(adjustment, adjustment.document_id == correction.id)
        .where(
            correction.correction_of == StockDocument.id,
            correction.kind == "receipt_correction",
            correction.created_at <= cutoff,
            adjustment.product_id == StockMovement.product_id,
        )
        .correlate(StockDocument, StockMovement)
        .scalar_subquery()
    )
    return (
        select(StockMovement, StockDocument, Warehouse.name)
        .join(StockDocument, StockDocument.id == StockMovement.document_id)
        .join(Warehouse, Warehouse.id == StockDocument.warehouse_id)
        .where(
            StockMovement.cost_known.is_(True),
            StockDocument.kind == "receipt",
            StockDocument.created_at <= cutoff,
            StockMovement.qty + corrected_qty > 0,
        )
        .order_by(StockDocument.created_at.desc(), StockDocument.id.desc(), StockMovement.id)
    )


async def lock_receipts(session, movement_ids):
    # В том же порядке и под той же блокировкой, что и при исправлении накладной.
    await session.execute(
        select(StockDocument.id)
        .where(
            StockDocument.id.in_(
                select(StockMovement.document_id).where(StockMovement.id.in_(movement_ids))
            )
        )
        .order_by(StockDocument.id)
        .with_for_update()
    )


async def validate_sale_receipts(session, lines):
    movement_ids = {
        line.cost_receipt_movement_id for line in lines if line.cost_receipt_movement_id
    }
    if not movement_ids:
        return {}
    await lock_receipts(session, movement_ids)
    rows = await session.execute(
        receipt_options(datetime.now(UTC)).where(StockMovement.id.in_(movement_ids))
    )
    costs = {movement.id: rounded(movement.value / movement.qty) for movement, _, _ in rows}
    if costs.keys() != movement_ids:
        raise HTTPException(
            409, "Выбранный приход исправлен. Проверьте закупку и выберите действующую накладную"
        )
    return costs


async def link_receipt(session, user, order, meta, item, line, movement_id):
    await lock_receipts(session, [movement_id])
    row = (
        await session.execute(
            receipt_options(purchase_cutoff(order, meta)).where(
                StockMovement.product_id == line.product_id, StockMovement.id == movement_id
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(409, "Выберите действующую строку прихода этого товара на дату продажи")
    movement, doc, _ = row
    cost = rounded(movement.value / movement.qty)
    line.cost_receipt_movement_id = movement.id
    meta.version += 1
    audit(
        session,
        user,
        "order.line.cost_receipt",
        order.id,
        item_id=item.id,
        movement_id=movement.id,
        receipt_id=doc.id,
        unit_cost=str(cost),
    )


async def linked_receipts(session, item_ids):
    if not item_ids:
        return {}
    rows = await session.execute(
        select(
            OrderLineMeta.item_id,
            StockDocument.id,
            StockDocument.reference,
            StockMovement.qty,
            StockMovement.value,
        )
        .join(StockMovement, StockMovement.id == OrderLineMeta.cost_receipt_movement_id)
        .join(StockDocument, StockDocument.id == StockMovement.document_id)
        .where(OrderLineMeta.item_id.in_(item_ids))
    )
    return {
        item_id: {"id": doc_id, "reference": ref, "cost": rounded(value / qty)}
        for item_id, doc_id, ref, qty, value in rows
    }


async def receipt_costs_for_items(session, item_ids):
    return {i: doc["cost"] for i, doc in (await linked_receipts(session, item_ids)).items()}
