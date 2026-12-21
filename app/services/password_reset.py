"""Выдача и однократное погашение ссылки на восстановление доступа."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Customer, CustomerSession
from app.services.auth import hash_password, normalize_email, password_work, validate_password

RESET_TTL = timedelta(minutes=30)
RESET_COOLDOWN = timedelta(minutes=1)


async def issue_reset_token(session: AsyncSession, email: str) -> str | None:
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    # Одно поле на клиента: успешная повторная выдача сразу заменяет прежнюю ссылку.
    customer_id = await session.scalar(
        update(Customer)
        .where(
            Customer.email == normalize_email(email), Customer.is_active.is_(True),
            Customer.password_hash.is_not(None),
            or_(Customer.reset_requested_at.is_(None), Customer.reset_requested_at <= now - RESET_COOLDOWN),
        )
        .values(reset_token_hash=_token_hash(token), reset_requested_at=now)
        .returning(Customer.id)
        .execution_options(synchronize_session="fetch")
    )
    await session.commit()
    return token if customer_id is not None else None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _valid_link(token: str):
    return (
        Customer.reset_token_hash == _token_hash(token),
        Customer.reset_requested_at > datetime.now(UTC) - RESET_TTL,
        Customer.is_active.is_(True),
        Customer.password_hash.is_not(None),
    )


async def is_reset_token_valid(
    session: AsyncSession, token: str, *, email: str | None = None
) -> bool:
    if len(token) != 43 or not token.isascii():
        return False
    query = select(Customer.id).where(*_valid_link(token))
    if email is not None:
        query = query.where(Customer.email == email)
    return await session.scalar(query) is not None


async def reset_password(session: AsyncSession, token: str, password: str) -> bool:
    if validate_password(password, password) or not await is_reset_token_valid(session, token):
        return False
    password_hash = await password_work(hash_password, password)
    # Повторно проверяем ссылку в самом UPDATE: параллельный запрос мог уже её погасить.
    customer_id = await session.scalar(
        update(Customer)
        .where(*_valid_link(token))
        .values(password_hash=password_hash, reset_token_hash=None)
        .returning(Customer.id)
        .execution_options(synchronize_session="fetch")
    )
    if customer_id is not None:
        await session.execute(delete(CustomerSession).where(CustomerSession.customer_id == customer_id))
    await session.commit()
    return customer_id is not None
