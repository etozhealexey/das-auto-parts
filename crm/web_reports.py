import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Customer, Order
from app.services.settlements import customer_totals
from crm import documents
from crm.common import TZ, audit, finish, integer, local, manager, mutation, redirect, render, text
from crm.inventory import supplier_receipts
from crm.models import (
    CashAccount,
    CashEntry,
    Organization,
    PrintDocument,
    Stock,
    Warehouse,
)
from crm.orders import get_order, version
from crm.report_profit import missing_cost_details, sales_report

router = APIRouter()
MISSING_PAGE_SIZE = 100


@router.get("/settings")
async def settings_page(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    item = await session.get(Organization, 1)
    return render(
        request,
        user,
        "settings.html",
        active="settings",
        fields=documents.FIELDS,
        values=item.data if item else {},
        version=item.version if item else 0,
    )


@router.post("/settings")
async def settings_save(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    data, op, replay = await mutation(request, session, user, "settings.save")
    if replay:
        return redirect(op.result)
    item = await session.scalar(select(Organization).where(Organization.id == 1).with_for_update())
    if not item:
        raise HTTPException(409, "Сначала примените миграцию CRM")
    if integer(data.get("version"), 0) != item.version:
        raise HTTPException(409, "Настройки изменены другим менеджером. Обновите страницу")
    item.data = documents.organization_values(data)
    item.version += 1
    audit(session, user, "settings.save", 1, version=item.version)
    return await finish(session, op, "/crm/settings?saved=1")


@router.post("/orders/{order_id}/documents")
async def document_issue(
    order_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"document.issue:{order_id}")
    if replay:
        return redirect(op.result)
    order, meta = await get_order(session, order_id, True)
    version(meta, data)
    result = await documents.issue(session, user, order, text(data, "kind", 30, True))
    audit(session, user, "document.issue", result.id, order_id=order.id, kind=result.kind)
    return await finish(session, op, f"/crm/documents/{result.id}")


@router.get("/documents/{document_id}")
async def print_document(
    document_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    item = await session.get(PrintDocument, document_id)
    if not item:
        raise HTTPException(404, "Документ не найден")
    return render(
        request,
        user,
        "print.html",
        active="orders",
        item=item,
        doc=item.snapshot,
        title=documents.KINDS[item.kind],
    )


@router.get("/documents/{document_id}/qr.svg")
async def payment_qr(
    document_id: int, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    item = await session.get(PrintDocument, document_id)
    if not item or item.kind != "invoice_qr":
        raise HTTPException(404, "QR не найден")
    return Response(documents.qr_svg(item.snapshot), media_type="image/svg+xml")


def period(request):
    today = datetime.now(TZ).date()
    try:
        start = datetime.strptime(
            request.query_params.get("from", str(today.replace(day=1))), "%Y-%m-%d"
        ).replace(tzinfo=TZ)
        end = datetime.strptime(request.query_params.get("to", str(today)), "%Y-%m-%d").replace(
            tzinfo=TZ
        ) + timedelta(days=1)
    except (ValueError, OverflowError):
        raise HTTPException(422, "Некорректный период") from None
    if not (2000 <= start.year <= 2100 and 2000 <= (end - timedelta(days=1)).year <= 2100):
        raise HTTPException(422, "Дата вне допустимого диапазона")
    if not timedelta(0) < end - start <= timedelta(days=366):
        raise HTTPException(422, "Период должен быть от 1 до 366 дней")
    return start, end


async def report_data(session, start, end):
    since, until = start.astimezone(UTC), end.astimezone(UTC)
    sales = await sales_report(session, since, until)
    entries = (
        await session.scalars(
            select(CashEntry)
            .where(CashEntry.created_at >= since, CashEntry.created_at < until)
            .order_by(CashEntry.id)
        )
    ).all()
    accounts = (await session.scalars(select(CashAccount).order_by(CashAccount.id))).all()
    stocks = (
        await session.execute(
            select(
                Warehouse.name,
                func.coalesce(func.sum(Stock.qty), 0),
                case(
                    (
                        func.count(Stock.product_id).filter(Stock.unpriced_qty.is_distinct_from(0))
                        == 0,
                        func.coalesce(func.sum(Stock.value), 0),
                    )
                ),
            )
            .outerjoin(Stock, Stock.warehouse_id == Warehouse.id)
            .group_by(Warehouse.id)
            .order_by(Warehouse.id)
        )
    ).all()
    totals = await session.execute(customer_totals().order_by(Customer.name))
    balances = [(customer, balance) for customer, _, _, balance in totals]
    statuses = (
        await session.execute(
            select(Order.status, func.count(Order.id), func.sum(Order.total))
            .where(Order.tbank_demo.is_(False), Order.created_at >= since, Order.created_at < until)
            .group_by(Order.status)
        )
    ).all()
    receipts = supplier_receipts().subquery()
    period_receipts = (
        select(
            func.sum(receipts.c.amount).label("amount"),
            func.sum(receipts.c.unpriced_qty).label("unpriced_qty"),
        )
        .where(receipts.c.created_at >= since, receipts.c.created_at < until)
        .group_by(func.coalesce(receipts.c.correction_of, receipts.c.id))
        .subquery()
    )
    purchases, partial_purchases = (
        await session.execute(
            select(
                func.coalesce(func.sum(period_receipts.c.amount), 0),
                func.count().filter(period_receipts.c.unpriced_qty != 0),
            )
        )
    ).one()
    supplier_charges = (
        select(
            receipts.c.party_id,
            func.sum(receipts.c.amount).label("total"),
            func.sum(receipts.c.unpriced_qty).label("unpriced_qty"),
        )
        .group_by(receipts.c.party_id)
        .subquery()
    )
    supplier_paid = (
        select(
            CashEntry.customer_id,
            func.sum(
                case((CashEntry.kind == "expense", CashEntry.amount), else_=-CashEntry.amount)
            ).label("total"),
        )
        .where(
            CashEntry.payment_id.is_(None),
            CashEntry.kind.in_(["income", "expense"]),
            CashEntry.customer_id.is_not(None),
        )
        .group_by(CashEntry.customer_id)
        .subquery()
    )
    supplier_balances = (
        await session.execute(
            select(
                Customer,
                case(
                    (
                        func.coalesce(supplier_charges.c.unpriced_qty, 0) == 0,
                        func.coalesce(supplier_charges.c.total, 0)
                        - func.coalesce(supplier_paid.c.total, 0),
                    )
                ),
            )
            .outerjoin(supplier_charges, supplier_charges.c.party_id == Customer.id)
            .outerjoin(supplier_paid, supplier_paid.c.customer_id == Customer.id)
            .where((supplier_charges.c.total.is_not(None)) | (supplier_paid.c.total.is_not(None)))
            .order_by(Customer.name)
        )
    ).all()
    by_day = {}
    cursor = start.date()
    while cursor < end.date():
        by_day[cursor] = {"day": cursor, "income": Decimal(0), "expense": Decimal(0)}
        cursor += timedelta(days=1)
    for entry in entries:
        if entry.kind in ("income", "expense"):
            by_day[local(entry.created_at).date()][entry.kind] += entry.amount
    daily = list(by_day.values())
    maximum = max([Decimal(1)] + [max(d["income"], d["expense"]) for d in daily])
    return {
        "sold": sales.sold,
        "credits": sales.credits,
        "entries": entries,
        "accounts": accounts,
        "revenue": sales.revenue,
        "profit": sales.profit,
        "income": sum(day["income"] for day in daily),
        "expense": sum(day["expense"] for day in daily),
        "stocks": stocks,
        "balances": balances,
        "supplier_balances": supplier_balances,
        "order_stats": statuses,
        "purchases": purchases,
        "partial_purchases": partial_purchases,
        "daily": daily,
        "maximum": maximum,
    }


@router.get("/reports")
async def reports(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    start, end = period(request)
    data = await report_data(session, start, end)
    missing = data["profit"].missing
    page = integer(request.query_params.get("page", 1))
    page = min(page, max(1, (len(missing) + MISSING_PAGE_SIZE - 1) // MISSING_PAGE_SIZE))
    offset = (page - 1) * MISSING_PAGE_SIZE
    return render(
        request,
        user,
        "reports.html",
        active="reports",
        start=start.date(),
        end=(end - timedelta(days=1)).date(),
        missing_costs=await missing_cost_details(
            session, missing[offset : offset + MISSING_PAGE_SIZE]
        ),
        page=page,
        more=offset + MISSING_PAGE_SIZE < len(missing),
        **data,
    )


@router.get("/reports/export.csv")
async def export(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    start, end = period(request)
    data = await report_data(session, start, end)

    def safe(v):
        if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + v
        return v

    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Раздел", "Документ / контрагент", "Дата", "Сумма"])
    profit = data["profit"]
    writer.writerow(["Валовая прибыль", profit.status, "", profit.total])
    if profit.missing_lines:
        writer.writerow(
            [
                "Реализация без данных о закупке",
                f"Строк операций без закупки: {profit.missing_lines}",
                "",
                profit.missing_revenue,
            ]
        )
        for line, item in await missing_cost_details(session, profit.missing):
            writer.writerow(
                [
                    f"Без закупки · {line.operation}",
                    (
                        f"Заказ {item.number} · {item.brand} {item.code} · "
                        f"{line.reason(item.provider)} · /crm/orders/{item.order_id}"
                    ),
                    local(line.stamp).date(),
                    line.revenue,
                ]
            )
    for order, stamp in data["sold"]:
        writer.writerow(["Продажа", safe(order.number), local(stamp).date(), order.total])
    for credit, request_row, _ in data["credits"]:
        writer.writerow(
            [
                "Сторно возврата" if credit.reversal_of else "Возврат продажи",
                f"Заявка №{request_row.id}",
                local(credit.created_at).date(),
                -credit.price * credit.qty,
            ]
        )
    for e in data["entries"]:
        writer.writerow([e.kind, safe(e.reference), local(e.created_at).date(), e.amount])
    for c, value in data["balances"]:
        writer.writerow(["Текущий баланс", safe(c.name), "", value])
    title = "Закупки (только с известной ценой)" if data["partial_purchases"] else "Закупки"
    writer.writerow([title, "", "", data["purchases"]])
    for c, value in data["supplier_balances"]:
        title = "Долг поставщику" if value is not None else "Долг поставщику (цена не указана)"
        writer.writerow([title, safe(c.name), "", value])
    return Response(
        "\ufeff" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=crm-report.csv"},
    )
