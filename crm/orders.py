import re
import secrets
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models import Customer, LivePaymentAttempt, Order, OrderItem, ReturnRequest
from app.services import tbank_accounting
from crm.common import STATUS, audit, check_version, integer, money, rounded, text, timestamp
from crm.finance import guard_charge_reduction
from crm.inventory import (
    RESERVING_STATUSES,
    check_order_stock,
    document,
    move_stock,
    stock_balances,
    warehouse_demand,
)
from crm.models import OrderLineMeta, OrderMeta, Product, Warehouse
from crm.purchase_costs import receipt_costs_for_items, validate_sale_receipts


def code_key(value):
    return re.sub(r"[^0-9A-ZА-Я]", "", value.upper())


async def get_order(session, order_id, lock=False):
    if lock:
        await tbank_accounting.lock_order_customer(session, order_id)
    query = (
        select(Order)
        .where(Order.id == order_id)
        .options(selectinload(Order.items), selectinload(Order.customer))
        # Родитель защищает состав и версию между отдельными SELECT при READ COMMITTED.
        .with_for_update(read=not lock)
        .execution_options(populate_existing=True)
    )
    order = await session.scalar(query)
    if order is None:
        raise HTTPException(404, "Заказ не найден")
    if lock and order.tbank_demo:
        raise HTTPException(409, "Тестовый заказ доступен только для просмотра")
    meta = await session.get(OrderMeta, order_id, populate_existing=True)
    return order, meta


async def ensure_meta(session, order, meta):
    if meta is None:
        meta = OrderMeta(
            order_id=order.id,
            start=order.created_at,
            end=order.created_at,
            color="",
            discount=0,
            manual=False,
            version=1,
        )
        session.add(meta)
        await session.flush()
    return meta


def version(meta, data):
    check_version(data, meta.version if meta else 0)


def require_items(status, count):
    if status not in ("draft", "cancelled") and not count:
        raise HTTPException(409, "Действующий заказ должен содержать хотя бы один товар")


async def line_lock_reason(session, order, meta) -> str | None:
    if not meta or not meta.manual:
        return "Состав заказа с сайта зафиксирован при оформлении"
    if order.status in ("done", "shipped", "cancelled"):
        return "Состав завершённого заказа менять нельзя"
    if await session.scalar(
        select(ReturnRequest.id).where(ReturnRequest.order_id == order.id).limit(1)
    ):
        return "По заказу есть возврат: состав зафиксирован"
    return None


async def editable(session, order, meta):
    reason = await line_lock_reason(session, order, meta)
    if reason:
        raise HTTPException(409, reason)


async def product_for(session, data):
    if data.get("product_id"):
        product = await session.get(Product, integer(data["product_id"]))
        if not product or not product.active:
            raise HTTPException(422, "Выберите действующий товар")
        return product
    code = text(data, "code", 100, True)
    brand = text(data, "brand", 150)
    key = code_key(code)
    if not key:
        raise HTTPException(422, "Укажите артикул с буквами или цифрами")
    product = await session.scalar(
        select(Product).where(Product.code_key == key, Product.brand_key == brand.upper())
    )
    if product:
        if not product.active:
            raise HTTPException(409, "Товар в архиве. Восстановите его в справочнике")
        return product
    product = Product(
        code=code,
        code_key=key,
        brand=brand,
        brand_key=brand.upper(),
        name=text(data, "name", 300, True),
        price=money(data.get("price", 0)),
        cost=money(data.get("cost") or 0),
    )
    session.add(product)
    await session.flush()
    return product


async def recalculate(session, order, meta):
    metas = {
        m.item_id: m
        for m in (
            await session.scalars(
                select(OrderLineMeta).where(OrderLineMeta.item_id.in_([i.id for i in order.items]))
            )
        ).all()
    }
    total = Decimal(0)
    for line in order.items:
        if line.id in metas:
            line.price = rounded(metas[line.id].base_price * (1 - Decimal(meta.discount) / 100))
        total += line.price * line.qty
    if total > Decimal("9999999999.99"):
        raise HTTPException(422, "Сумма заказа превышает допустимую")
    if order.status not in {"draft", "cancelled"}:
        await guard_charge_reduction(session, order.customer_id, order.total - total)
    order.total = total


async def create_order(session, user, data):
    client = await session.get(Customer, integer(data.get("customer_id")))
    if not client or not client.is_active:
        raise HTTPException(422, "Выберите действующего контрагента")
    start = timestamp(data.get("start"))
    end = timestamp(data.get("end") or data.get("start"))
    if end < start:
        raise HTTPException(422, "Окончание не может быть раньше начала")
    order = Order(
        customer_id=client.id,
        number="TMP-" + secrets.token_hex(10),
        status="draft",
        total=0,
        contact_name=client.contact_name or client.name,
        phone=client.phone,
        comment=text(data, "comment", 2000),
        delivery_method="delivery",
        supplier_status="disabled",
        supplier="crm",
    )
    session.add(order)
    await session.flush()
    order.number = f"CRM-{10000 + order.id}"
    session.add(
        OrderMeta(
            order_id=order.id, start=start, end=end, manual=True, version=1, discount=0, color=""
        )
    )
    audit(session, user, "order.create", order.id, customer_id=client.id)
    return order


async def save_order(session, user, order, meta, data):
    version(meta, data)
    meta = await ensure_meta(session, order, meta)
    status = text(data, "status", 30, True)
    if status not in STATUS:
        raise HTTPException(422, "Неизвестный статус")
    if status == "draft" and (not meta.manual or order.status != "draft"):
        raise HTTPException(409, "Действующий заказ нельзя вернуть в черновики")
    if order.status in ("done", "shipped") and status not in (order.status, "done"):
        raise HTTPException(409, "Отгруженный заказ фиксирован. Оформите возврат или корректировку")
    if order.status == "cancelled" and status != "cancelled":
        raise HTTPException(409, "Отменённый заказ нельзя открыть повторно")
    shipped = {"shipped", "done"}
    handing_over = status in shipped and order.status not in shipped
    if (status == "cancelled" and order.status != status) or handing_over:
        pending = tbank_accounting.pending_attempts().where(LivePaymentAttempt.order_id == order.id)
        if handing_over:
            pending = pending.where(LivePaymentAttempt.receipt_method == "full_prepayment")
        if await session.scalar(pending.limit(1)):
            raise HTTPException(409, "Сначала уточните результат открытой оплаты Т-Банка")
    if meta.manual:
        require_items(status, len(order.items))
    start = timestamp(data.get("start"))
    end = timestamp(data.get("end") or data.get("start"))
    if end < start:
        raise HTTPException(422, "Окончание не может быть раньше начала")
    color = text(data, "color", 7)
    if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise HTTPException(422, "Некорректный цвет")
    if meta.manual:
        discount = money(data.get("discount", meta.discount), maximum=Decimal(100))
        if discount != meta.discount:
            await editable(session, order, meta)
            meta.discount = discount
            await recalculate(session, order, meta)
    if meta.manual and status in RESERVING_STATUSES and order.status not in RESERVING_STATUSES:
        await check_order_stock(session, order.id)
    if meta.manual and handing_over:
        lines = (
            await session.scalars(
                select(OrderLineMeta)
                .where(OrderLineMeta.item_id.in_([i.id for i in order.items]))
                .order_by(OrderLineMeta.warehouse_id, OrderLineMeta.product_id)
            )
        ).all()
        purchases = await validate_sale_receipts(session, lines)
        docs = {}
        items = {i.id: i for i in order.items}
        for line in lines:
            if line.cost_receipt_movement_id:
                items[line.item_id].supplier_price = purchases[line.cost_receipt_movement_id]
            if line.warehouse_id and not line.issued:
                if line.warehouse_id not in docs:
                    docs[line.warehouse_id] = await document(
                        session,
                        user.id,
                        "issue",
                        line.warehouse_id,
                        order_id=order.id,
                        reference=order.number,
                    )
                item = items[line.item_id]
                cost = await move_stock(
                    session, docs[line.warehouse_id], line.product_id, -item.qty, Decimal(0)
                )
                item.supplier_price = rounded(cost / item.qty) if cost is not None else Decimal(0)
                line.issued = True
    if handing_over:
        meta.completed_at = datetime.now(UTC)
    old = order.status
    if status == "cancelled" and old not in {"cancelled", "draft"}:
        await guard_charge_reduction(session, order.customer_id, order.total)
    order.status = status
    order.comment = text(data, "comment", 2000)
    order.phone = text(data, "phone", 50)
    order.contact_name = text(data, "contact_name", 150)
    order.address = text(data, "address", 2000)
    meta.start, meta.end, meta.color = start, end, color
    meta.version += 1
    audit(
        session, user, "order.save", order.id, old_status=old, status=status, version=meta.version
    )


async def selected_warehouse(session, value):
    if value == "":
        return None  # Явный выбор «Под заказ».
    warehouse_id = integer(value)
    if not await session.get(Warehouse, warehouse_id):
        raise HTTPException(422, "Склад не найден")
    return warehouse_id


async def warehouse_by_stock(session, order_id, product_id, qty):
    # До выбора склада вычитаем и строки самого заказа, в том числе черновика.
    balances = stock_balances(exclude_order_id=order_id, product_id=product_id)
    own = (
        warehouse_demand()
        .where(OrderItem.order_id == order_id, OrderLineMeta.product_id == product_id)
        .subquery()
    )
    free = balances.c.free - func.coalesce(own.c.qty, 0)
    stocks = (
        await session.execute(
            select(balances.c.warehouse_id, free)
            .outerjoin(own, own.c.warehouse_id == balances.c.warehouse_id)
            .where(free > 0)
            .limit(2)
        )
    ).all()
    prompt = "Выберите склад вручную или укажите «Под заказ»."
    if not stocks:
        raise HTTPException(409, f"Нет свободного остатка на складе. {prompt}")
    if len(stocks) > 1:
        raise HTTPException(409, f"Товар свободен на нескольких складах. {prompt}")
    warehouse_id, available = stocks[0]
    if qty > available:
        raise HTTPException(409, f"Свободно только {available} шт. {prompt}")
    return warehouse_id


def source_label(warehouse_id):
    return "Свой склад" if warehouse_id else "Под заказ"


async def add_line(session, user, order, meta, data):
    version(meta, data)
    await editable(session, order, meta)
    product = await product_for(session, data)
    qty = integer(data.get("qty"), 1, 100000)
    price = money(data.get("price", product.price))
    cost = money(data.get("cost", product.cost) or 0)
    source = data.get("warehouse_id", "")  # Формы прежних версий могли не передавать поле.
    if source == "auto":
        warehouse = await warehouse_by_stock(session, order.id, product.id, qty)
    else:
        warehouse = await selected_warehouse(session, source)
    item = OrderItem(
        order_id=order.id,
        provider="crm",
        brand=product.brand,
        code=product.code,
        name=product.name,
        supplier_price=cost,
        price=price,
        qty=qty,
        supplier=source_label(warehouse),
    )
    session.add(item)
    await session.flush()
    session.add(
        OrderLineMeta(
            item_id=item.id, product_id=product.id, warehouse_id=warehouse, base_price=price
        )
    )
    order.items.append(item)
    await session.flush()
    if warehouse and order.status in RESERVING_STATUSES:
        await check_order_stock(session, order.id, warehouse, product.id)
    await recalculate(session, order, meta)
    meta.version += 1
    audit(
        session,
        user,
        "order.line.add",
        order.id,
        item_id=item.id,
        qty=qty,
        warehouse_id=warehouse,
        code=item.code,
        price=str(price),
        cost=str(cost),
    )


async def change_source(session, item, line, data):
    if line.issued:
        raise HTTPException(409, "Товар уже списан со склада")
    warehouse_id = await selected_warehouse(session, data.get("warehouse_id"))
    details = {"old_warehouse_id": line.warehouse_id, "warehouse_id": warehouse_id}
    if warehouse_id and line.cost_receipt_movement_id:
        if data.get("detach_receipt") != "yes":
            raise HTTPException(409, "Подтвердите снятие привязки к приходу")
        details["detached_receipt_movement_id"] = line.cost_receipt_movement_id
        # Старые версии сохраняли цену прихода в строке до отгрузки.
        if item.supplier_price:
            choice = data.get("detach_cost")
            if choice not in ("manual", "remove"):
                raise HTTPException(409, "Укажите, сохранить ли закупку после отвязки прихода")
            details["detach_cost"] = choice
            if choice == "remove":
                details["removed_cost"] = str(item.supplier_price)
                item.supplier_price = Decimal(0)
        line.cost_receipt_movement_id = None
    line.warehouse_id = warehouse_id
    item.supplier = source_label(warehouse_id)
    return details


async def edit_line(session, user, order, meta, item_id, data):
    version(meta, data)
    await editable(session, order, meta)
    item = next((i for i in order.items if i.id == item_id), None)
    if item is None:
        raise HTTPException(404, "Позиция не найдена")
    line = await session.get(OrderLineMeta, item.id)
    old_warehouse, old_qty = line.warehouse_id, item.qty
    action = data.get("line_action", data.get("action", "save"))
    old_price = str(line.base_price)
    details = {}
    if action == "source":
        details = await change_source(session, item, line, data)
    elif action == "delete":
        require_items(order.status, len(order.items) - 1)
        await session.delete(line)
        order.items.remove(item)
    elif action in ("quantity", "prices", "save"):
        if action in ("quantity", "save"):
            item.qty = integer(data.get("qty"), 1, 100000)
        if action in ("prices", "save"):
            line.base_price = money(data.get("price"))
            cost = money(data.get("cost"))
            current = item.supplier_price
            if line.cost_receipt_movement_id:
                current = (await receipt_costs_for_items(session, [item.id]))[item.id]
            details.update(old_cost=str(current), cost=str(cost))
            if cost != current:
                line.cost_receipt_movement_id = None
                item.supplier_price = cost
    else:
        raise HTTPException(422, "Неизвестное действие с позицией")
    await session.flush()
    # Существующий дефицит не мешает уменьшить резерв или изменить цену.
    if (
        order.status in RESERVING_STATUSES
        and line.warehouse_id
        and (line.warehouse_id != old_warehouse or item.qty > old_qty)
    ):
        await check_order_stock(session, order.id, line.warehouse_id, line.product_id)
    await recalculate(session, order, meta)
    meta.version += 1
    audit(
        session,
        user,
        "order.line.edit",
        order.id,
        item_id=item_id,
        action_name=action,
        code=item.code,
        old_qty=old_qty,
        old_price=old_price,
        **({"qty": item.qty, "price": str(line.base_price)} if action != "delete" else {}),
        **details,
    )
