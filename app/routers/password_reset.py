"""Формы восстановления доступа к личному кабинету магазина."""

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings, is_single_mailbox
from app.csrf import require_csrf
from app.db import get_session
from app.deps import get_current_customer
from app.models import Customer
from app.rate_limit import RateLimit
from app.services.auth import normalize_email, validate_password
from app.services.password_reset import is_reset_token_valid, issue_reset_token, reset_password
from app.services.password_reset_mail import send_password_reset_email
from app.templating import templates

router = APIRouter()
logger = logging.getLogger(__name__)
RETRY_DELAYS = (2, 8)
reset_requests = RateLimit(5, 600)
reset_submissions = RateLimit(15, 600)
CurrentCustomer = Annotated[Customer | None, Depends(get_current_customer)]
# Браузеру нужен Origin при отправке формы для проверки CSRF.
PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin"}


def page(request: Request, name: str, *, status_code: int = 200, **context):
    return templates.TemplateResponse(
        request,
        f"auth/{name}.html",
        context,
        status_code=status_code,
        headers=PRIVATE_HEADERS,
    )


def unavailable(request: Request, customer: Customer | None):
    return page(request, "forgot_password", unavailable=True, customer=customer, status_code=503)


async def deliver_link(email: str, token: str, sessions: async_sessionmaker[AsyncSession]):
    if await send_password_reset_email(email, token):
        return
    for delay in RETRY_DELAYS:
        await asyncio.sleep(delay)
        # Не держим соединение во время ожидания и SMTP. Повторно шлём только актуальную ссылку.
        async with sessions() as session:
            if not await is_reset_token_valid(session, token, email=email):
                return
        if await send_password_reset_email(email, token):
            return
    logger.warning("Не удалось отправить письмо восстановления пароля после повторных попыток")


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_form(request: Request, customer: CurrentCustomer):
    if not get_settings().password_reset_enabled:
        return unavailable(request, customer)
    return page(request, "forgot_password", customer=customer)


@router.post("/forgot-password", dependencies=[Depends(require_csrf)], response_class=HTMLResponse)
async def request_link(
    request: Request,
    background_tasks: BackgroundTasks,
    customer: CurrentCustomer,
    email: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    if not get_settings().password_reset_enabled:
        return unavailable(request, customer)
    reset_requests.check(request)
    address = normalize_email(email)
    if is_single_mailbox(address):
        token = await issue_reset_token(session, address)
        if token:
            background_tasks.add_task(deliver_link, address, token, async_sessionmaker(session.bind))
    return page(request, "forgot_password", customer=customer, sent=True)


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_form(request: Request, customer: CurrentCustomer):
    if not get_settings().password_reset_enabled:
        return unavailable(request, customer)
    return page(request, "reset_password", customer=customer, errors={})


@router.post("/reset-password", dependencies=[Depends(require_csrf)], response_class=HTMLResponse)
async def change_password(
    request: Request,
    customer: CurrentCustomer,
    token: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    if not get_settings().password_reset_enabled:
        return unavailable(request, customer)
    reset_submissions.check(request)
    errors = validate_password(password, password2)
    if errors:
        if await is_reset_token_valid(session, token):
            return page(
                request,
                "reset_password",
                customer=customer,
                errors=errors,
                token=token,
                status_code=400,
            )
    elif await reset_password(session, token, password):
        return RedirectResponse("/login?password_reset=1", status_code=303, headers=PRIVATE_HEADERS)
    return page(
        request, "reset_password", customer=customer, errors={}, invalid=True, status_code=400
    )
