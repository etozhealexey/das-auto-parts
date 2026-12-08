"""Регистрация, вход и выход."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.csrf import require_csrf
from app.db import get_session
from app.deps import (
    get_cart_token,
    get_current_customer,
    lock_login_customer,
    login_customer,
    logout_customer,
    safe_next,
)
from app.models import Customer
from app.rate_limit import RateLimit
from app.services import auth as auth_service
from app.services.auth import password_work
from app.services.cart import attach_manager_defaults, merge_cart_on_login
from app.templating import templates

router = APIRouter()
auth_attempts = RateLimit(10, 60)


async def check_auth_form(request: Request):
    await require_csrf(request)
    auth_attempts.check(request)


async def finish_login(request, session, customer) -> bool:
    if not await lock_login_customer(session, customer):
        return False
    await merge_cart_on_login(session, customer, request.session.get("cart_token"))
    await login_customer(request, customer, session)
    return True


def render(request: Request, template: str, status_code: int = 200, **context):
    return templates.TemplateResponse(request, template, context, status_code=status_code)


@router.get("/register", response_class=HTMLResponse)
async def register_form(request: Request, next: str = "/", customer: Customer | None = Depends(get_current_customer)):
    if customer:
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "auth/register.html", active=None, customer=None, errors={}, values={}, next=safe_next(next))


@router.post("/register", dependencies=[Depends(check_auth_form)], response_class=HTMLResponse)
async def register(
    request: Request,
    company: str = Form(""),
    inn: str = Form(""),
    contact_name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    next: str = Form("/"),
    session: AsyncSession = Depends(get_session),
):
    values = {"company": company, "inn": inn, "contact_name": contact_name, "email": email, "phone": phone}
    errors = auth_service.validate_registration(
        company=company, inn=inn, contact_name=contact_name, email=email, phone=phone,
        password=password, password2=password2,
    )
    normalized_email = auth_service.normalize_email(email)

    def invalid():
        return render(
            request, "auth/register.html", active=None, customer=None, errors=errors, values=values,
            next=safe_next(next), status_code=400,
        )

    if errors:
        return invalid()
    customer = Customer(
        name=company.strip(),
        initials=auth_service.initials_from_name(company),
        email=normalized_email,
        password_hash=await password_work(auth_service.hash_password, password),
        inn=inn.strip() or None,
        contact_name=contact_name.strip(),
        phone=phone.strip(),
    )
    session.add(customer)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if not await session.scalar(select(Customer.id).where(Customer.email == normalized_email)):
            raise
        errors["email"] = "Клиент с таким e-mail уже зарегистрирован"
        return invalid()
    await attach_manager_defaults(session, customer)
    if not await finish_login(request, session, customer):
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse(safe_next(next), status_code=303)


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str = "/", customer: Customer | None = Depends(get_current_customer)):
    if customer:
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "auth/login.html", active=None, customer=None, error=None, email="", next=safe_next(next))


@router.post("/login", dependencies=[Depends(check_auth_form)], response_class=HTMLResponse)
async def login(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    session: AsyncSession = Depends(get_session),
):
    normalized_email = auth_service.normalize_email(email)
    customer = await session.scalar(select(Customer).where(Customer.email == normalized_email))
    if (
        customer is not None and customer.is_active
        and await password_work(auth_service.verify_password, password, customer.password_hash)
        and await finish_login(request, session, customer)
    ):
        return RedirectResponse(safe_next(next), status_code=303)
    return render(
        request, "auth/login.html", active=None, customer=None,
        error="Неверный e-mail или пароль", email=email, next=safe_next(next), status_code=401,
    )


@router.post("/logout", dependencies=[Depends(require_csrf)])
async def logout(request: Request, session: AsyncSession = Depends(get_session)):
    await logout_customer(request, session)
    return RedirectResponse("/", status_code=303)


__all__ = ["get_cart_token", "router"]
