"""Общие зависимости: текущий клиент из cookie-сессии, токен корзины, редирект на вход."""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, false, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.csrf import get_form_token
from app.db import get_session
from app.models import Customer, CustomerSession

SESSION_AUTH_KEY = "auth_session"
SESSION_CART_KEY = "cart_token"


async def get_current_customer(
    request: Request, session: AsyncSession = Depends(get_session)
) -> Customer | None:
    token = request.session.get(SESSION_AUTH_KEY)
    if token:
        customer = await session.scalar(
            select(Customer).join(CustomerSession)
            .where(CustomerSession.token_hash == _session_hash(token),
                   CustomerSession.expires_at > datetime.now(UTC), Customer.is_active.is_(True))
        )
        if customer is not None:
            return customer
    if token or "customer_id" in request.session:
        # Старые подписанные cookie не имеют отзываемой записи. Требуется новый вход.
        request.session.clear()
    get_cart_token(request)
    return None


def get_cart_token(request: Request) -> str:
    """Токен анонимной корзины; создаётся при первом обращении и живёт в сессии."""
    token = request.session.get(SESSION_CART_KEY)
    if not token:
        token = uuid.uuid4().hex
        request.session[SESSION_CART_KEY] = token
    return token


def _session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _revoke_session(request: Request, session: AsyncSession) -> None:
    token = request.session.get(SESSION_AUTH_KEY)
    if token:
        await session.execute(delete(CustomerSession).where(CustomerSession.token_hash == _session_hash(token)))


async def lock_login_customer(session: AsyncSession, customer: Customer) -> bool:
    """Сверить проверенный хэш под блокировкой до объединения корзины и выдачи сессии."""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite не поддерживает FOR UPDATE. Начинаем пишущую транзакцию до сверки.
        await session.execute(update(Customer).where(false()).values(is_active=Customer.is_active))
    customer_id = await session.scalar(
        select(Customer.id)
        .where(Customer.id == customer.id, Customer.password_hash == customer.password_hash,
               Customer.is_active.is_(True))
        .with_for_update()
    )
    return customer_id is not None


async def login_customer(request: Request, customer: Customer, session: AsyncSession) -> None:
    await _revoke_session(request, session)
    now = datetime.now(UTC)
    await session.execute(delete(CustomerSession).where(CustomerSession.expires_at <= now))
    token = secrets.token_urlsafe(32)
    session.add(CustomerSession(
        token_hash=_session_hash(token), customer_id=customer.id,
        expires_at=now + timedelta(days=get_settings().session_max_age_days),
    ))
    await session.commit()
    request.session.clear()
    request.session[SESSION_AUTH_KEY] = token
    get_form_token(request)


async def logout_customer(request: Request, session: AsyncSession) -> None:
    await _revoke_session(request, session)
    await session.commit()
    request.session.clear()


def login_redirect(request: Request) -> RedirectResponse:
    next_url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(next_url, safe='')}", status_code=303)


def safe_next(next_url: str | None, default: str = "/") -> str:
    """Разрешаем только внутренние пути, чтобы не редиректить на чужие сайты."""
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return next_url
    return default
