import re

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Customer
from app.services.auth import initials_from_name
from app.services.settlements import statement
from crm.common import (
    audit,
    check_version,
    finish,
    integer,
    manager,
    money,
    mutation,
    redirect,
    render,
    text,
)
from crm.finance import supplier_statement
from crm.inventory import stock_rows
from crm.models import CashAccount, Party, Product
from crm.orders import code_key

router = APIRouter()


@router.get("/customers")
async def customers(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    q = request.query_params.get("q", "").strip()[:200]
    page = integer(request.query_params.get("page", 1), 1, 100000)
    query = (
        select(Customer, Party)
        .outerjoin(Party, Party.customer_id == Customer.id)
        .order_by(Customer.name, Customer.id)
    )
    if q:
        query = query.where(
            or_(
                Customer.name.ilike(f"%{q}%"),
                Customer.contact_name.ilike(f"%{q}%"),
                Customer.phone.ilike(f"%{q}%"),
                Customer.email.ilike(f"%{q}%"),
                Customer.inn.ilike(f"%{q}%"),
            )
        )
    items = (await session.execute(query.offset((page - 1) * 100).limit(101))).all()
    return render(
        request,
        user,
        "customers.html",
        active="customers",
        items=items[:100],
        more=len(items) > 100,
        page=page,
        q=q,
    )


@router.get("/customers/new")
async def customer_new(request: Request, user=Depends(manager)):
    return render(request, user, "customer_new.html", active="customers")


def customer_values(client, profile, data):
    client.name = text(data, "name", 200, True)
    client.initials = initials_from_name(client.name)
    client.contact_name = text(data, "contact_name", 150)
    client.phone = text(data, "phone", 50)
    inn = text(data, "inn", 12)
    if inn and not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
        raise HTTPException(422, "ИНН должен содержать 10 или 12 цифр")
    client.inn = inn or None
    client.manager_name = text(data, "manager_name", 100)
    client.manager_phone = text(data, "manager_phone", 50)
    profile.kind = text(data, "kind", 20) or "customer"
    if profile.kind not in ("customer", "supplier", "both"):
        raise HTTPException(422, "Выберите тип контрагента")
    profile.address = text(data, "address", 2000)
    profile.kpp = text(data, "kpp", 9)
    if profile.kpp and not re.fullmatch(r"[0-9]{9}", profile.kpp):
        raise HTTPException(422, "КПП должен содержать 9 цифр")
    profile.email = text(data, "email", 200)
    if profile.email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", profile.email):
        raise HTTPException(422, "Некорректный email")
    profile.note = text(data, "note", 2000)


@router.post("/customers/new")
async def customer_create(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    data, op, replay = await mutation(request, session, user, "customer.create")
    if replay:
        return redirect(op.result)
    client = Customer(name="", initials="", is_manager=False, is_active=True)
    profile = Party()
    customer_values(client, profile, data)
    session.add(client)
    await session.flush()
    profile.customer_id = client.id
    session.add(profile)
    audit(session, user, "customer.create", client.id)
    return await finish(session, op, f"/crm/customers/{client.id}")


@router.get("/customers/{client_id}")
async def customer_detail(
    client_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    # Авторизация могла уже загрузить эту карточку в кэш сессии.
    client = await session.get(
        Customer, client_id, with_for_update={"read": True}, populate_existing=True
    )
    if not client:
        raise HTTPException(404, "Контрагент не найден")
    profile = await session.get(Party, client_id, populate_existing=True)
    accounts = (await session.scalars(select(CashAccount).order_by(CashAccount.id))).all()
    return render(
        request,
        user,
        "customer.html",
        active="customers",
        client=client,
        profile=profile,
        accounts=accounts,
        **await statement(session, client.id, include_drafts=True),
        **await supplier_statement(session, client.id),
    )


@router.post("/customers/{client_id}")
async def customer_save(
    client_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"customer.save:{client_id}")
    if replay:
        return redirect(op.result)
    client = await session.scalar(
        select(Customer)
        .where(Customer.id == client_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not client:
        raise HTTPException(404, "Контрагент не найден")
    profile = await session.get(Party, client_id, populate_existing=True)
    check_version(data, profile.version if profile else 0)
    if not profile:
        profile = Party(customer_id=client_id, version=0)
        session.add(profile)
    customer_values(client, profile, data)
    profile.version += 1
    audit(session, user, "customer.save", client.id)
    return await finish(session, op, f"/crm/customers/{client.id}")


@router.get("/products")
async def products(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    q = request.query_params.get("q", "").strip()[:200]
    page = integer(request.query_params.get("page", 1), 1, 100000)
    query = select(Product).order_by(Product.id.desc())
    if q:
        query = query.where(
            or_(
                Product.code_key.contains(code_key(q)) if code_key(q) else Product.id < 0,
                Product.name.ilike(f"%{q}%"),
                Product.brand.ilike(f"%{q}%"),
            )
        )
    if request.query_params.get("archived") != "1":
        query = query.where(Product.active.is_(True))
    items = (await session.scalars(query.offset((page - 1) * 100).limit(101))).all()
    return render(
        request,
        user,
        "products.html",
        active="products",
        items=items[:100],
        more=len(items) > 100,
        page=page,
        q=q,
    )


@router.get("/products/search")
async def product_search(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    q = request.query_params.get("q", "").strip()[:200]
    query = select(Product).where(Product.active.is_(True))
    if q:
        query = query.where(
            or_(
                Product.code_key.contains(code_key(q)) if code_key(q) else Product.id < 0,
                Product.name.ilike(f"%{q}%"),
                Product.brand.ilike(f"%{q}%"),
            )
        )
    items = (await session.scalars(query.order_by(Product.name).limit(30))).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "code": p.code,
            "brand": p.brand,
            "price": str(p.price),
            "cost": str(p.cost),
        }
        for p in items
    ]


@router.post("/products")
async def product_create(
    request: Request, user=Depends(manager), session: AsyncSession = Depends(get_session)
):
    from crm.orders import product_for

    data, op, replay = await mutation(request, session, user, "product.create")
    if replay:
        return redirect(op.result)
    product = await product_for(session, data)
    audit(session, user, "product.create", product.id)
    return await finish(session, op, f"/crm/products/{product.id}")


@router.get("/products/{product_id}")
async def product_detail(
    product_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    product = await session.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Товар не найден")
    stocks = (await session.execute(stock_rows(product_id))).all()
    return render(request, user, "product.html", active="products", product=product, stocks=stocks)


@router.post("/products/{product_id}")
async def product_save(
    product_id: int,
    request: Request,
    user=Depends(manager),
    session: AsyncSession = Depends(get_session),
):
    data, op, replay = await mutation(request, session, user, f"product.save:{product_id}")
    if replay:
        return redirect(op.result)
    product = await session.scalar(
        select(Product).where(Product.id == product_id).with_for_update()
    )
    if not product:
        raise HTTPException(404, "Товар не найден")
    check_version(data, product.version)
    old_price, old_cost = product.price, product.cost
    product.version += 1
    product.name = text(data, "name", 300, True)
    product.price = money(data.get("price"))
    product.cost = money(data.get("cost"))
    product.active = data.get("active") == "yes"
    audit(
        session,
        user,
        "product.save",
        product.id,
        code=product.code,
        old_price=str(old_price),
        price=str(product.price),
        old_cost=str(old_cost),
        cost=str(product.cost),
    )
    return await finish(session, op, f"/crm/products/{product.id}")
