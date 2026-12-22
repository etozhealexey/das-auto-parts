"""Валовая прибыль от отгрузок и фактических возвратов за период."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import batched
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import load_only, selectinload

from app.models import Order, OrderItem, ReturnLine, ReturnRequest
from app.services.settlements import credited_lines
from crm.common import rounded
from crm.inventory import all_costs_known
from crm.models import OrderLineMeta, OrderMeta, ReturnCredit, StockDocument, StockMovement
from crm.purchase_costs import receipt_costs_for_items

# asyncpg поддерживает до 32767 параметров одного запроса.
ID_BATCH_SIZE = 1000


@dataclass(frozen=True, slots=True)
class MissingCost:
    item_id: int
    stamp: datetime
    operation: str
    revenue: Decimal
    from_stock: bool

    def reason(self, provider):
        if self.from_stock:
            return "Не определена себестоимость складского списания"
        if provider == "crm":
            return "Не выбран приход для позиции «Под заказ»"
        return "Не указана закупочная цена"


@dataclass
class GrossProfit:
    amount: Decimal = Decimal("0.00")
    missing_revenue: Decimal = Decimal("0.00")
    known_lines: int = 0
    cost: Decimal = Decimal("0.00")
    missing: list[MissingCost] = field(default_factory=list)

    def add(self, revenue, cost, item_id, stamp, operation, from_stock):
        if cost is None:
            self.missing.append(MissingCost(item_id, stamp, operation, revenue, from_stock))
            self.missing_revenue += revenue
        else:
            self.known_lines += 1
            self.cost += cost
            self.amount += revenue - cost

    @property
    def missing_lines(self):
        return len(self.missing)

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
    unknown = {i.id for order, _ in sold for i in order.items if not i.supplier_price}
    unknown.update(item_id for credit, _, item_id in credits if not credit.cost)
    linked_costs = {}
    for batch in batched(unknown, ID_BATCH_SIZE):
        linked_costs.update(await receipt_costs_for_items(session, batch))
    order_ids = {order.id for order, _ in sold} | {r.order_id for _, r, _ in credits}
    issues = {}
    for batch in batched(order_ids, ID_BATCH_SIZE):
        issues.update(await stock_issues(session, batch))
    sold_issues = set()
    for order, stamp in sold:
        for item in order.items:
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
            result.add(item.total, cost, item.id, stamp, "Продажа", issue is not None)

    stock_costs = await returned_stock_costs(session, issues, credits)
    for credit, _, item_id in credits:
        if credit.id in stock_costs:
            cost = stock_costs[credit.id] if issues[item_id].cost_known else None
        elif credit.stock_basis is not None:
            cost = credit.stock_basis
        else:
            unit = credit.cost or linked_costs.get(item_id)
            cost = unit * credit.qty if unit is not None else None
        result.add(
            -credit.price * credit.qty,
            -cost if cost is not None else None,
            item_id,
            credit.created_at,
            "Сторно возврата" if credit.reversal_of else "Возврат",
            item_id in issues,
        )
    return result


@dataclass
class SalesReport:
    sold: Sequence[tuple[Order, datetime]]
    credits: Sequence[tuple[ReturnCredit, ReturnRequest, int]]
    revenue: Decimal
    profit: GrossProfit


async def sales_report(session, since, until):
    """Единый расчёт CRM и сводки менеджерам за полуоткрытый интервал в UTC."""
    stamp = func.coalesce(OrderMeta.completed_at, Order.created_at)
    sold = (
        await session.execute(
            select(Order, stamp)
            .outerjoin(OrderMeta, OrderMeta.order_id == Order.id)
            .where(
                Order.tbank_demo.is_(False),
                Order.status.in_(["done", "shipped"]),
                stamp >= since,
                stamp < until,
            )
            .options(
                load_only(Order.number, Order.total),
                selectinload(Order.items).load_only(
                    OrderItem.supplier_price, OrderItem.price, OrderItem.qty
                ),
            )
            .order_by(stamp.desc(), Order.id.desc())
        )
    ).all()
    credits = (
        await session.execute(
            credited_lines()
            .add_columns(ReturnLine.order_item_id)
            .join(Order, Order.id == ReturnRequest.order_id)
            .where(
                Order.tbank_demo.is_(False),
                ReturnCredit.created_at >= since,
                ReturnCredit.created_at < until,
            )
            .options(load_only(ReturnRequest.order_id))
            .order_by(ReturnCredit.id)
        )
    ).all()
    revenue = sum((o.total for o, _ in sold), Decimal(0)) - sum(
        c.price * c.qty for c, _, _ in credits
    )
    profit = await gross_profit(session, sold, credits)

    return SalesReport(sold, credits, revenue, profit)


async def missing_cost_details(session, lines):
    # Возврат может относиться к продаже вне периода. Загружаем реквизиты только
    # для показанных строк, одной выборкой на страницу, пакетами при выгрузке CSV.
    items = {}
    for batch in batched({line.item_id for line in lines}, ID_BATCH_SIZE):
        rows = await session.execute(
            select(
                OrderItem.id,
                Order.id.label("order_id"),
                Order.number,
                OrderItem.code,
                OrderItem.brand,
                OrderItem.provider,
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(OrderItem.id.in_(batch))
        )
        items.update((row.id, row) for row in rows)
    return [(line, items[line.item_id]) for line in lines]
