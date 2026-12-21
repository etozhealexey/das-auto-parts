from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Customer
from crm.common import audit, finish, integer, manager, money, mutation, redirect, render, text
from crm.inventory import (
    correct_receipt,
    document,
    move_stock,
    receipt_corrections,
    supplier_receipts,
)
from crm.models import Product, Stock, StockDocument, StockMovement, Warehouse

router = APIRouter()


@router.get("/stock")
async def stock_page(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    page = integer(request.query_params.get("page", 1), 1, 100000)
    q = request.query_params.get("q", "")[:200]
    query = (
        select(Stock, Product, Warehouse)
        .join(Product, Product.id == Stock.product_id)
        .join(Warehouse, Warehouse.id == Stock.warehouse_id)
        .order_by(Product.name, Warehouse.name)
    )
    if q:
        query = query.where(Product.name.ilike(f"%{q}%") | Product.code.ilike(f"%{q}%"))
    items = (await session.execute(query.offset((page - 1) * 100).limit(101))).all()
    docs = (
        await session.scalars(
            select(StockDocument)
            .order_by(StockDocument.id.desc())
            .offset((page - 1) * 100)
            .limit(101)
        )
    ).all()
    return render(
        request,
        user,
        "stock.html",
        active="stock",
        items=items[:100],
        documents=docs[:100],
        more=len(items) > 100 or len(docs) > 100,
        page=page,
        q=q,
    )


@router.get("/stock/new")
async def stock_new(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    warehouses = (await session.scalars(select(Warehouse).order_by(Warehouse.id))).all()
    clients = (await session.scalars(select(Customer).order_by(Customer.name))).all()
    return render(
        request,
        user,
        "stock_new.html",
        active="stock",
        warehouses=warehouses,
        clients=clients,
        kind=request.query_params.get("kind", "receipt"),
    )


@router.post("/stock")
async def stock_create(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    data, op, replay = await mutation(request, session, user, "stock.create")
    if replay:
        return redirect(op.result)
    kind = text(data, "kind", 20)
    if kind not in ("receipt", "adjustment"):
        raise HTTPException(422, "Неизвестный складской документ")
    party_id = integer(data["party_id"]) if data.get("party_id") else None
    if (kind == "receipt" and not party_id) or (
        party_id and not await session.get(Customer, party_id)
    ):
        raise HTTPException(422, "Выберите поставщика")
    warehouse_id = integer(data.get("warehouse_id"))
    result = await document(
        session,
        user.id,
        kind,
        warehouse_id,
        party_id=party_id,
        reference=text(data, "reference", 150, True),
        invoice=text(data, "invoice", 150),
        comment=text(data, "comment", 2000, kind == "adjustment"),
    )
    ids = data.getlist("product_id")
    qtys = data.getlist("qty")
    costs = data.getlist("cost")
    if not ids or not len(ids) == len(qtys) == len(costs) or len(ids) > 200:
        raise HTTPException(422, "Добавьте от 1 до 200 товаров")
    seen = set()
    for raw_id, raw_qty, raw_cost in zip(ids, qtys, costs, strict=True):
        product_id = integer(raw_id)
        if product_id in seen:
            raise HTTPException(422, "Объедините повторяющийся товар в одну строку")
        seen.add(product_id)
        qty = integer(raw_qty, 1 if kind == "receipt" else -100000, 100000)
        if qty == 0:
            raise HTTPException(422, "Количество не может быть нулевым")
        # Прежняя форма сама подставляла ноль вместо пустой закупки.
        cost = money(raw_cost) if raw_cost else None
        if cost == 0 and data.get("cost_input") != "explicit":
            cost = None
        await move_stock(session, result, product_id, qty, cost)
    audit(session, user, "stock.create", result.id, kind=kind)
    return await finish(session, op, f"/crm/stock/{result.id}")


@router.get("/stock/{document_id}")
async def stock_detail(
    document_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    item = await session.get(StockDocument, document_id)
    if not item:
        raise HTTPException(404, "Документ не найден")
    lines = (
        await session.execute(
            select(StockMovement, Product)
            .join(Product, Product.id == StockMovement.product_id)
            .where(StockMovement.document_id == item.id)
            .order_by(StockMovement.id)
        )
    ).all()
    version, corrected = (
        await receipt_corrections(session, item.id) if item.kind == "receipt" else (0, {})
    )
    warehouse = await session.get(Warehouse, item.warehouse_id)
    party = await session.get(Customer, item.party_id) if item.party_id else None
    supplier_total = None
    if item.kind == "receipt_correction":
        _, amount, missing = (
            await session.execute(supplier_receipts().where(StockDocument.id == item.id))
        ).one()
        if not missing:
            supplier_total = amount
    return render(
        request,
        user,
        "stock_detail.html",
        active="stock",
        item=item,
        lines=lines,
        warehouse=warehouse,
        party=party,
        correction_version=version,
        corrected=corrected,
        supplier_total=supplier_total,
        total=sum((r.value for r, _ in lines), Decimal(0))
        if all(r.cost_known for r, _ in lines)
        else None,
    )


@router.post("/warehouses")
async def warehouse_create(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    data, op, replay = await mutation(request, session, user, "warehouse.create")
    if replay:
        return redirect(op.result)
    item = Warehouse(name=text(data, "name", 150, True))
    session.add(item)
    audit(session, user, "warehouse.create", "new", name=item.name)
    return await finish(session, op, "/crm/stock/new")


@router.post("/stock/{document_id}/correct")
async def stock_correct(
    document_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"stock.correct:{document_id}")
    if replay:
        return redirect(op.result)
    result = await correct_receipt(session, user, document_id, data)
    return await finish(session, op, f"/crm/stock/{result.id}")
