import hashlib
import json
import re
import secrets
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from app.config import get_settings
from app.csrf import form_context, form_data
from app.deps import get_current_customer, login_redirect
from app.models import Customer
from app.templating import _format_date, _format_money
from crm.models import Audit, Operation

STATUS = {
    "draft": "Черновик",
    "new": "Заявка",
    "waiting": "Ожидает запчасти",
    "confirmed": "В работе",
    "shipped": "Отгружен",
    "done": "Выполнен",
    "cancelled": "Отменён",
}
COLORS = {
    "draft": "#8792a2",
    "new": "#31aabd",
    "waiting": "#75ad40",
    "confirmed": "#d44759",
    "shipped": "#596dc4",
    "done": "#8b9099",
    "cancelled": "#b6a08b",
}
TZ = ZoneInfo(get_settings().timezone)
templates = Jinja2Templates(
    directory=str(Path(__file__).parent / "templates"), context_processors=[form_context]
)
templates.env.filters.update(money=_format_money, date=_format_date)
templates.env.globals.update(
    statuses=STATUS,
    stock_kinds={
        "receipt": "Поступление",
        "adjustment": "Корректировка склада",
        "issue": "Отгрузка",
        "receipt_correction": "Исправление накладной",
        "return": "Приёмка возврата",
        "return_reversal": "Сторно приёмки",
    },
    colors=COLORS,
    site_name=get_settings().site_name,
    new_key=lambda: secrets.token_hex(16),
)


async def manager(request: Request, customer=Depends(get_current_customer)):
    if customer is None:
        raise HTTPException(303, headers={"Location": login_redirect(request).headers["location"]})
    if not customer.is_manager:
        raise HTTPException(403, "Доступ в СРМ только для менеджеров")
    return customer


def render(request, user, template, **context):
    context.setdefault("request_key", secrets.token_hex(16))
    context.setdefault("active", "")
    return templates.TemplateResponse(request, template, {"user": user, **context})


def redirect(path):
    return RedirectResponse(path, status_code=303)


def text(data, name, limit=300, required=False):
    value = str(data.get(name, "")).strip()
    if (required and not value) or len(value) > limit:
        raise HTTPException(422, f"Поле «{name}»: заполните значение до {limit} символов")
    return value


def integer(value, low=1, high=1000000):
    try:
        result = int(str(value))
    except (ValueError, TypeError):
        raise HTTPException(422, "Укажите целое число") from None
    if not low <= result <= high:
        raise HTTPException(422, f"Число должно быть от {low} до {high}")
    return result


def check_version(data, current):
    if str(data.get("version", "")) != str(current):
        raise HTTPException(409, "Данные изменились. Обновите страницу")


def document_quantities(lines, data):
    by_key = {f"qty_{line.id}": line for line in lines}
    if any(key.startswith("qty_") and key not in by_key for key in data):
        raise HTTPException(422, "Позиция не входит в документ")
    result = []
    for key, line in by_key.items():
        qty = integer(data.get(key) or 0, 0, 100000)
        if qty:
            result.append((line, qty))
    if not result:
        raise HTTPException(422, "Укажите количество хотя бы одной позиции")
    return result


def money(value, maximum=Decimal("9999999999.99"), positive=False):
    try:
        result = Decimal(str(value).replace(",", "."))
        if (
            not result.is_finite()
            or result < 0
            or result > maximum
            or result != result.quantize(Decimal(".01"))
            or (positive and result == 0)
        ):
            raise ValueError
    except (ValueError, InvalidOperation):
        raise HTTPException(422, "Укажите сумму с точностью до копеек") from None
    return result


def rounded(value):
    return Decimal(value).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def timestamp(value):
    try:
        result = datetime.fromisoformat(str(value))
        if result.tzinfo is None:
            result = result.replace(tzinfo=TZ)
        if not 2000 <= result.year <= 2100:
            raise ValueError
        return result.astimezone(UTC)
    except (TypeError, ValueError):
        raise HTTPException(422, "Укажите корректную дату") from None


def local(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(TZ)


def audit(session, user, action, entity, **details):
    session.add(Audit(actor_id=user.id, action=action, entity=str(entity), details=details))


async def mutation(request, session, user, action, *, preflight=False):
    data = await form_data(request)
    key = text(data, "request_key", 32, True)
    if not re.fullmatch("[a-f0-9]{32}", key):
        raise HTTPException(422, "Обновите форму")
    # Блокировка менеджера сериализует повторы одной формы, включая одновременную отправку.
    current = await session.scalar(
        select(Customer)
        .where(Customer.id == user.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if not current or not current.is_active or not current.is_manager:
        raise HTTPException(403, "Доступ в СРМ только для менеджеров")
    repeated = {"product_id", "qty", "cost"} if action == "stock.create" else set()
    if any(len(data.getlist(k)) > 1 for k in data if k not in repeated):
        raise HTTPException(422, "Повторяющееся поле формы")
    digest = hashlib.sha256(
        json.dumps(
            {
                k: [str(v) for v in data.getlist(k)]
                for k in sorted(data)
                if k not in ("csrf", "request_key")
            },
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    operation = await session.get(Operation, key)
    if operation:
        if (
            operation.actor_id != user.id
            or operation.action != action
            or operation.digest != digest
        ):
            raise HTTPException(409, "Эта форма уже использована. Обновите страницу")
        return data, operation, True
    operation = Operation(key=key, actor_id=user.id, action=action, digest=digest)
    if not preflight:
        session.add(operation)
    return data, operation, False


async def finish(session, operation, path):
    operation.result = path
    await session.commit()
    return redirect(path)


templates.env.globals["local"] = local
