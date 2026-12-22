"""Журнал операций CRM. Выводим только согласованные поля, без банковских ссылок и комментариев."""

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from app.db import get_session
from app.models import Customer
from crm.common import STATUS, integer, manager, render
from crm.models import Audit

router = APIRouter()
ACTIONS = {
    "order.create": "Создание заказа",
    "order.save": "Изменение заказа",
    "order.line.add": "Добавление позиции",
    "order.line.edit": "Изменение позиции",
    "order.line.cost_receipt": "Привязка прихода",
    "stock.create": "Складской документ",
    "stock.correct": "Исправление накладной",
    "warehouse.create": "Создание склада",
    "product.create": "Создание товара",
    "product.save": "Изменение товара",
    "customer.create": "Создание контрагента",
    "customer.save": "Изменение контрагента",
    "cash.create": "Операция по кассе",
    "cash.reverse": "Сторно кассовой операции",
    "payment.reverse": "Сторно оплаты",
    "return.save": "Изменение возврата",
    "return.receive": "Приёмка возврата",
    "return.credit.reverse": "Сторно приёмки",
    "document.issue": "Выпуск документа",
    "settings.save": "Изменение настроек",
    "tbank.release": "Снятие резерва оплаты",
}
LINE_ACTIONS = {
    "delete": "Удаление позиции",
    "source": "Смена источника",
    "prices": "Изменение цен",
    "quantity": "Изменение количества",
}
KINDS = {
    "income": "Приход",
    "expense": "Расход",
    "transfer": "Перевод",
    "receipt": "Поступление",
    "adjustment": "Корректировка склада",
}
PATHS = {
    "order": "orders",
    "product": "products",
    "customer": "customers",
    "stock": "stock",
    "return": "returns",
    "document": "documents",
    "tbank": "orders",
}


VISIBLE = {
    "order.save": ("status", "old_status"),
    "order.line.add": ("code", "qty", "price", "cost", "item_id", "warehouse_id"),
    "order.line.edit": (
        "code",
        "qty",
        "price",
        "cost",
        "item_id",
        "warehouse_id",
        "action_name",
        "old_qty",
        "old_price",
        "old_cost",
        "old_warehouse_id",
    ),
    "order.line.cost_receipt": ("item_id", "unit_cost", "receipt_id"),
    "product.save": ("code", "price", "cost", "old_price", "old_cost"),
    "cash.create": ("kind", "amount", "order_id", "account_id"),
    "cash.reverse": ("amount", "order_id", "account_id"),
    "stock.create": ("kind",),
    "stock.correct": ("receipt_id",),
    "document.issue": ("order_id",),
    "tbank.release": ("amount",),
}


def describe(event):
    raw = event.details if isinstance(event.details, dict) else {}
    data = {
        key: raw[key]
        for key in VISIBLE.get(event.action, ())
        if key in raw and isinstance(raw[key], (str, int, type(None)))
    }
    name = ACTIONS.get(event.action, "Операция")
    if event.action == "order.line.edit":
        name = LINE_ACTIONS.get(data.get("action_name"), name)
    part = event.action.split(".")[0]
    target = PATHS.get(part)
    if event.action == "return.credit.reverse" or event.action not in ACTIONS:
        target = None
    entity = event.entity if event.entity.isdecimal() else ""
    link = f"/crm/{target}/{entity}" if target and entity else None
    info = []
    if data.get("kind") in KINDS:
        info.append(KINDS[data["kind"]])
    if data.get("status") in STATUS and event.action == "order.save":
        old = STATUS.get(data.get("old_status"))
        new = STATUS[data["status"]]
        info.append(f"{old} → {new}" if old and old != new else new)
    if data.get("code"):
        info.append(str(data["code"]))
    if data.get("item_id"):
        info.append(f"Строка №{data['item_id']}")
    for field, label in (
        ("qty", "Количество"),
        ("price", "Цена до скидки, ₽"),
        ("cost", "Закупка, ₽"),
        ("unit_cost", "Цена прихода, ₽"),
        ("warehouse_id", "Склад"),
        ("receipt_id", "Приход №"),
        ("order_id", "Заказ №"),
        ("account_id", "Касса №"),
    ):
        old, new = data.get("old_" + field), data.get(field)
        if old is not None or new is not None:
            value = str(new if new is not None else old)
            if "old_" + field in data and field in data and new != old:
                value = f"{old if old is not None else 'Под заказ'} → {new if new is not None else 'Под заказ'}"
            info.append(f"{label} {value}")
    amount = data.get("amount")
    if event.action == "tbank.release" and isinstance(amount, int):
        amount = f"{Decimal(amount) / 100:.2f}"
    if amount is not None:
        info.append(f"{amount} ₽")
    return name, entity, link, " · ".join(info)


@router.get("/audit")
async def journal(request: Request, user=Depends(manager), session=Depends(get_session)):
    params = request.query_params
    page = integer(params.get("page", 1), 1, 100000)
    action = params.get("action", "")
    actor = integer(params["actor"], 1, 2147483647) if params.get("actor") else None
    entity = integer(params["entity"], 1, 2147483647) if params.get("entity") else None
    query = select(Audit, Customer.name, Customer.contact_name).join(
        Customer, Customer.id == Audit.actor_id
    )
    if action:
        if action not in ACTIONS:
            raise HTTPException(422, "Неизвестный тип операции")
        query = query.where(Audit.action == action)
    if actor:
        query = query.where(Audit.actor_id == actor)
    if entity:
        query = query.where(Audit.entity == str(entity))
    events = await session.execute(
        query.order_by(Audit.id.desc()).offset((page - 1) * 50).limit(51)
    )
    rows = [
        (e.created_at, e.actor_id, contact or company, *describe(e))
        for e, company, contact in events
    ]
    return render(
        request,
        user,
        "audit.html",
        active="audit",
        rows=rows[:50],
        more=len(rows) > 50,
        page=page,
        action=action,
        actions=ACTIONS,
        actor=actor,
        entity=entity,
    )
