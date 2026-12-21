"""Валовая прибыль от отгрузок и фактических возвратов за период."""

from dataclasses import dataclass
from decimal import Decimal
from itertools import batched
from typing import NamedTuple

from sqlalchemy import func, select

from app.models import OrderItem, ReturnLine
from crm.common import rounded
from crm.inventory import all_costs_known
from crm.models import OrderLineMeta, ReturnCredit, StockDocument, StockMovement
from crm.purchase_costs import receipt_costs_for_items

# asyncpg поддерживает до 32767 параметров одного запроса.
ID_BATCH_SIZE = 1000


@dataclass
class GrossProfit:
    amount: Decimal = Decimal("0.00")
    missing_revenue: Decimal = Decimal("0.00")
    known_lines: int = 0
    missing_lines: int = 0

    def add(self, revenue, cost):
        if cost is None:
            self.missing_lines += 1
            self.missing_revenue += revenue
        else:
            self.known_lines += 1
            self.amount += revenue - cost

    @property
    def status(self):
        if self.missing_lines:
            return "Частичный расчёт" if self.known_lines else "Нет данных о закупке"
        return "По всем строкам" if self.known_lines else "Нет продаж и возвратов"

    @property
    def total(self):
        return self.amount if self.known_lines or not self.missing_lines else None


class StockIssue(NamedTuple):
    order_id: int
    warehouse_id: int
    product_id: int
    qty: int
    value: Decimal
    cost_known: bool


async def stock_issues(session, order_ids):
    # Одна отгрузка может включать несколько строк одного товара с одного склада.
    # Прямой ссылки на позицию заказа в движении нет.
    grouped = (
        select(
            StockDocument.order_id,
            StockDocument.warehouse_id,
            StockMovement.product_id,
            (-func.sum(StockMovement.qty)).label("qty"),
            (-func.sum(StockMovement.value)).label("value"),
            all_costs_known().label("cost_known"),
        )
        .join(StockMovement, StockMovement.document_id == StockDocument.id)
        .where(StockDocument.kind == "issue", StockDocument.order_id.in_(order_ids))
        .group_by(StockDocument.order_id, StockDocument.warehouse_id, StockMovement.product_id)
        .subquery()
    )
    rows = await session.execute(
        select(OrderItem.id, grouped)
        .join(OrderLineMeta, OrderLineMeta.item_id == OrderItem.id)
        .join(
            grouped,
            (grouped.c.order_id == OrderItem.order_id)
            & (grouped.c.warehouse_id == OrderLineMeta.warehouse_id)
            & (grouped.c.product_id == OrderLineMeta.product_id),
        )
        .where(OrderLineMeta.issued.is_(True))
    )
    return {item_id: StockIssue(*issue) for item_id, *issue in rows}


async def returned_stock_costs(session, issues, credits):
    affected = {issues[item_id] for _, _, item_id in credits if item_id in issues}
    if not affected:
        return {}
    # Предыдущие заявки других периодов могут уже использовать часть этой отгрузки.
    history = []
    item_ids = (i for i, issue in issues.items() if issue in affected)
    last_id = max(credit.id for credit, _, _ in credits)
    for batch in batched(item_ids, ID_BATCH_SIZE):
        rows = await session.execute(
            select(ReturnCredit, ReturnLine.order_item_id)
            .join(ReturnLine, ReturnLine.id == ReturnCredit.return_line_id)
            .where(ReturnLine.order_item_id.in_(batch), ReturnCredit.id <= last_id)
        )
        history.extend(rows)
    history.sort(key=lambda row: row[0].id)
    remaining = {issue: (issue.qty, issue.value) for issue in affected}
    costs = {}
    for credit, item_id in history:
        issue = issues[item_id]
        qty, value = remaining[issue]
        if credit.reversal_of:
            cost = -costs[credit.reversal_of]
        else:
            # Как при оприходовании, но распределяем и приёмки без возврата на склад.
            # Сторно освобождает исходную копейку, последний возврат забирает остаток.
            cost = rounded(value * credit.qty / qty)
        costs[credit.id] = cost
        remaining[issue] = (qty - credit.qty, value - cost)
    return costs


async def gross_profit(session, sold, credits):
    result = GrossProfit()
    if not sold and not credits:
        return result
    items = [item for order, _ in sold for item in order.items]
    unknown = {i.id for i in items if not i.supplier_price}
    unknown.update(item_id for credit, _, item_id in credits if not credit.cost)
    linked_costs = {}
    for batch in batched(unknown, ID_BATCH_SIZE):
        linked_costs.update(await receipt_costs_for_items(session, batch))
    order_ids = {order.id for order, _ in sold} | {r.order_id for _, r, _ in credits}
    issues = {}
    for batch in batched(order_ids, ID_BATCH_SIZE):
        issues.update(await stock_issues(session, batch))
    sold_issues = set()
    for item in items:
        issue = issues.get(item.id)
        if issue and not issue.cost_known:
            cost = None
        elif issue:
            # Реализация включает весь заказ: списываем сумму группы один раз.
            cost = Decimal(0) if issue in sold_issues else issue.value
            sold_issues.add(issue)
        else:
            unit = item.supplier_price or linked_costs.get(item.id)
            cost = unit * item.qty if unit is not None else None
        result.add(item.total, cost)

    stock_costs = await returned_stock_costs(session, issues, credits)
    for credit, _, item_id in credits:
        if credit.id in stock_costs:
            cost = stock_costs[credit.id] if issues[item_id].cost_known else None
        elif credit.stock_basis is not None:
            cost = credit.stock_basis
        else:
            unit = credit.cost or linked_costs.get(item_id)
            cost = unit * credit.qty if unit is not None else None
        result.add(-credit.price * credit.qty, -cost if cost is not None else None)
    return result
