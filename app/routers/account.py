"""Гараж, сметы, кабинет менеджера и ручной учёт оплат."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.csrf import form_data
from app.db import get_session
from app.deps import get_current_customer
from app.models import CustomerArticles, Estimate, EstimateLine, Vehicle
from app.services import saved_parts
from app.services.settlements import statement
from app.templating import templates

router = APIRouter()
ESTIMATE_STATUSES = {"open": "Черновик", "confirmed": "Подтверждена", "closed": "Закрыта"}
ORDER_STATUSES = {
    "new": "Новый",
    "confirmed": "Подтверждён",
    "shipped": "Отгружен",
    "done": "Выполнен",
    "cancelled": "Отменён",
}


async def member(request: Request, customer=Depends(get_current_customer)):
    if customer is None:
        raise HTTPException(303, headers={"Location": "/login?next=" + request.url.path})
    return customer


async def manager(customer=Depends(member)):
    if not customer.is_manager:
        raise HTTPException(403, "Доступ только для менеджера")
    return customer


def render(request, customer, template, **context):
    return templates.TemplateResponse(
        request,
        template,
        {
            "customer": customer,
            "statuses": ESTIMATE_STATUSES,
            "order_statuses": ORDER_STATUSES,
            **context,
        },
    )


def text(data, key, limit, required=False):
    value = str(data.get(key, "")).strip()
    if (required and not value) or len(value) > limit:
        raise HTTPException(422, f"Поле {key}: заполните значение длиной до {limit} символов")
    return value or None


def integer(data, key, low, high, optional=False):
    value = data.get(key, "")
    if optional and not value:
        return None
    try:
        result = int(value)
    except (ValueError, TypeError):
        raise HTTPException(422, f"Поле {key}: требуется целое число") from None
    if not low <= result <= high:
        raise HTTPException(422, f"Поле {key}: допустимо от {low} до {high}")
    return result


def money(data, key, positive=False):
    try:
        value = Decimal(str(data.get(key, "")).replace(",", "."))
        if not value.is_finite() or value < 0 or value > Decimal("9999999999.99"):
            raise ValueError
        if positive and value == 0:
            raise ValueError
        if value != value.quantize(Decimal("0.01")):
            raise ValueError
        return value.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise HTTPException(
            422, f"Поле {key}: укажите сумму в рублях с точностью до копеек"
        ) from None


async def owned(session, model, row_id, customer):
    row = await session.scalar(
        select(model).where(model.id == row_id, model.customer_id == customer.id)
    )
    if row is None:
        raise HTTPException(404, "Запись не найдена")
    return row


def redirect(path):
    return RedirectResponse(path, status_code=303)


@router.get("/garage")
async def garage(
    request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session)
):
    vehicles = (
        await session.scalars(
            select(Vehicle).where(Vehicle.customer_id == customer.id).order_by(Vehicle.id)
        )
    ).all()
    return render(request, customer, "garage.html", active="garage", vehicles=vehicles)


@router.get("/garage/new")
@router.get("/garage/{vehicle_id}/edit")
async def vehicle_form(
    request: Request,
    vehicle_id: int | None = None,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    vehicle = await owned(session, Vehicle, vehicle_id, customer) if vehicle_id else None
    return render(request, customer, "vehicle_form.html", active="garage", vehicle=vehicle)


@router.post("/garage/new")
@router.post("/garage/{vehicle_id}/edit")
async def save_vehicle(
    request: Request,
    vehicle_id: int | None = None,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    vehicle = (
        await owned(session, Vehicle, vehicle_id, customer)
        if vehicle_id
        else Vehicle(customer_id=customer.id)
    )
    brand, model = text(data, "brand", 100, True), text(data, "model", 100, True)
    year = integer(data, "year", 1900, datetime.now(UTC).year + 1, optional=True)
    vin = text(data, "vin", 17)
    if vin and (
        len(vin) != 17 or any(c not in "ABCDEFGHJKLMNPRSTUVWXYZ0123456789" for c in vin.upper())
    ):
        raise HTTPException(422, "VIN должен содержать 17 латинских букв и цифр, без I, O, Q")
    vehicle.brand, vehicle.model, vehicle.year = brand, model, year
    vehicle.vin, vehicle.plate = vin.upper() if vin else None, text(data, "plate", 20)
    session.add(vehicle)
    await session.commit()
    return redirect("/garage")


@router.post("/garage/{vehicle_id}/delete")
async def remove_vehicle(
    vehicle_id: int,
    request: Request,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    await form_data(request)
    vehicle = await owned(session, Vehicle, vehicle_id, customer)
    await session.execute(
        update(Estimate).where(Estimate.vehicle_id == vehicle.id).values(vehicle_id=None)
    )
    await session.delete(vehicle)
    await session.commit()
    return redirect("/garage")


@router.get("/estimates")
async def estimates(
    request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session)
):
    items = (
        await session.scalars(
            select(Estimate)
            .options(selectinload(Estimate.vehicle))
            .where(Estimate.customer_id == customer.id)
            .order_by(Estimate.id.desc())
        )
    ).all()
    vehicles = (
        await session.scalars(select(Vehicle).where(Vehicle.customer_id == customer.id))
    ).all()
    return render(
        request, customer, "estimates.html", active="estimates", estimates=items, vehicles=vehicles
    )


@router.post("/estimates/new")
async def new_estimate(
    request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session)
):
    data = await form_data(request)
    vehicle_id = integer(data, "vehicle_id", 1, 2147483647, optional=True)
    if vehicle_id:
        await owned(session, Vehicle, vehicle_id, customer)
    item = Estimate(
        customer_id=customer.id,
        vehicle_id=vehicle_id,
        title=text(data, "title", 200, True),
        total=0,
    )
    session.add(item)
    await session.commit()
    return redirect(f"/estimates/{item.id}")


@router.get("/estimates/{estimate_id}")
async def estimate_detail(
    estimate_id: int,
    request: Request,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    item = await owned(session, Estimate, estimate_id, customer)
    lines = (
        await session.scalars(
            select(EstimateLine)
            .where(EstimateLine.estimate_id == item.id)
            .order_by(EstimateLine.id)
        )
    ).all()
    vehicles = (
        await session.scalars(select(Vehicle).where(Vehicle.customer_id == customer.id))
    ).all()
    return render(
        request,
        customer,
        "estimate_detail.html",
        active="estimates",
        estimate=item,
        lines=lines,
        vehicles=vehicles,
    )


@router.post("/estimates/{estimate_id}/edit")
async def edit_estimate(
    estimate_id: int,
    request: Request,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    item = await owned(session, Estimate, estimate_id, customer)
    vehicle_id = integer(data, "vehicle_id", 1, 2147483647, optional=True)
    if vehicle_id:
        await owned(session, Vehicle, vehicle_id, customer)
    status = data.get("status", "open")
    if status not in ESTIMATE_STATUSES:
        raise HTTPException(422, "Неизвестный статус сметы")
    item.title, item.vehicle_id, item.status = text(data, "title", 200, True), vehicle_id, status
    await session.commit()
    return redirect(f"/estimates/{item.id}")


async def locked_estimate(session, estimate_id, customer):
    item = await session.scalar(
        select(Estimate)
        .where(Estimate.id == estimate_id, Estimate.customer_id == customer.id)
        .with_for_update()
    )
    if item is None:
        raise HTTPException(404, "Смета не найдена")
    if item.status != "open":
        raise HTTPException(409, "Для изменения позиций верните смету в черновик")
    return item


@router.post("/estimates/{estimate_id}/lines")
@router.post("/estimates/{estimate_id}/lines/{line_id}")
async def save_line(
    estimate_id: int,
    request: Request,
    line_id: int | None = None,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    item = await locked_estimate(session, estimate_id, customer)
    line = (
        await session.scalar(
            select(EstimateLine).where(
                EstimateLine.id == line_id, EstimateLine.estimate_id == item.id
            )
        )
        if line_id
        else EstimateLine(estimate_id=item.id)
    )
    if line is None:
        raise HTTPException(404, "Позиция не найдена")
    if data.get("action") == "delete" and line_id:
        await session.delete(line)
    else:
        kind = data.get("kind", "part")
        if kind not in ("part", "labor"):
            raise HTTPException(422, "Выберите запчасть или работу")
        line.kind, line.name, line.code = (
            kind,
            text(data, "name", 300, True),
            text(data, "code", 100),
        )
        line.qty, line.price = integer(data, "qty", 1, 9999), money(data, "price")
        session.add(line)
    await session.flush()
    total = await session.scalar(
        select(func.coalesce(func.sum(EstimateLine.price * EstimateLine.qty), 0)).where(
            EstimateLine.estimate_id == item.id
        )
    )
    if total > Decimal("9999999999.99"):
        raise HTTPException(422, "Сумма сметы слишком велика")
    item.total = total
    await session.commit()
    return redirect(f"/estimates/{item.id}")


@router.post("/estimates/{estimate_id}/delete")
async def remove_estimate(
    estimate_id: int,
    request: Request,
    customer=Depends(member),
    session: AsyncSession = Depends(get_session),
):
    await form_data(request)
    item = await owned(session, Estimate, estimate_id, customer)
    await session.execute(delete(EstimateLine).where(EstimateLine.estimate_id == item.id))
    await session.delete(item)
    await session.commit()
    return redirect("/estimates")


@router.get("/settlements")
async def settlements(
    request: Request, customer=Depends(member), session: AsyncSession = Depends(get_session)
):
    return render(
        request,
        customer,
        "settlements.html",
        active="settlements",
        **await statement(session, customer.id),
    )


@router.get("/my-parts")
async def my_parts(request: Request, customer=Depends(member), session=Depends(get_session)):
    saved = await session.get(CustomerArticles, customer.id)
    response = render(
        request, customer, "my_parts.html",
        recent=saved.recent if saved else [], favorites=saved.favorites if saved else [],
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/my-parts")
async def change_parts(request: Request, customer=Depends(member), session=Depends(get_session)):
    data = await form_data(request)
    action = data.get("action")
    code = saved_parts.article(str(data.get("code", "")))
    if action not in ("add", "remove", "clear") or (action != "clear" and not code):
        raise HTTPException(422, "Проверьте артикул и действие.")
    saved = await saved_parts.locked_list(session, customer.id)
    if action == "clear":
        saved.recent = []
    elif action == "remove":
        saved.favorites = [v for v in saved.favorites if v != code]
    elif code not in saved.favorites:
        if len(saved.favorites) >= saved_parts.MAX_FAVORITES:
            raise HTTPException(409, "В избранном уже 100 артикулов. Удалите ненужные.")
        saved.favorites = [code, *saved.favorites]
    await session.commit()
    return RedirectResponse("/my-parts", status_code=303)
