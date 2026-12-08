"""Жизненный цикл ссылки и атомарность сброса пароля на независимых соединениях."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models import Customer, CustomerSession
from app.services.auth import hash_password, verify_password
from app.services.password_reset import is_reset_token_valid, issue_reset_token, reset_password
from tests import test_cart_flow as fixtures

client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider

EMAIL = "buyer@example.test"


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reset.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all([
            Customer(id=1, name="Buyer", initials="B", email=EMAIL, password_hash=hash_password("original")),
            Customer(id=2, name="Offline", initials="O", email="offline@example.test"),
            Customer(id=3, name="Disabled", initials="D", email="disabled@example.test",
                     password_hash=hash_password("original"), is_active=False),
        ])
        await session.flush()
        for customer_id, session_hash in ((1, "a"), (1, "b"), (2, "c")):
            session.add(CustomerSession(token_hash=session_hash, customer_id=customer_id,
                                        expires_at=datetime.now(UTC) + timedelta(days=1)))
        await session.commit()
    try:
        yield factory
    finally:
        await engine.dispose()


async def test_issue_rotation_expiration_and_account_status(sessions):
    async with sessions() as session:
        for email in ("missing@example.test", "offline@example.test", "disabled@example.test"):
            assert await issue_reset_token(session, email) is None
        first = await issue_reset_token(session, "  BUYER@Example.test ")
        assert first and len(first) == 43
        assert await session.scalar(select(Customer.reset_token_hash).where(Customer.id == 1)) == (
            hashlib.sha256(first.encode()).hexdigest()
        )
        assert await issue_reset_token(session, EMAIL) is None
        assert await is_reset_token_valid(session, first)
        await session.execute(update(Customer).where(Customer.id == 1).values(
            reset_requested_at=datetime.now(UTC) - timedelta(minutes=2),
        ))
        await session.commit()
        second = await issue_reset_token(session, EMAIL)
        assert second and second != first
        assert not await is_reset_token_valid(session, first)
        assert not await reset_password(session, first, "replacement")
        await session.execute(update(Customer).where(Customer.id == 1).values(
            reset_requested_at=datetime.now(UTC) - timedelta(minutes=30),
        ))
        await session.commit()
        assert not await is_reset_token_valid(session, second)
        assert not await reset_password(session, second, "replacement")
        third = await issue_reset_token(session, EMAIL)
        assert third
        await session.execute(update(Customer).where(Customer.id == 1).values(is_active=False))
        await session.commit()
        assert not await is_reset_token_valid(session, third)
        assert not await reset_password(session, third, "replacement")
        assert verify_password("original", await session.scalar(select(Customer.password_hash).where(Customer.id == 1)))


async def test_one_concurrent_issue_and_consumption(sessions):
    async def issue():
        async with sessions() as session:
            return await issue_reset_token(session, EMAIL)

    async def consume(token, password):
        async with sessions() as session:
            return await reset_password(session, token, password)

    tokens = [token for token in await asyncio.gather(issue(), issue()) if token]
    assert len(tokens) == 1
    token = tokens[0]
    assert not await consume(token, "short")
    assert not await consume("", "replacement")
    results = await asyncio.gather(consume(token, "replacement1"), consume(token, "replacement2"))
    assert sorted(results) == [False, True]
    assert not await consume(token, "another-pass")
    async with sessions() as session:
        assert not await is_reset_token_valid(session, token)
        password_hash = await session.scalar(select(Customer.password_hash).where(Customer.id == 1))
        assert not verify_password("original", password_hash)
        assert verify_password("replacement1" if results[0] else "replacement2", password_hash)
        assert list(await session.scalars(select(CustomerSession.token_hash))) == ["c"]


def test_reset_during_login_preserves_guest_cart_and_denies_old_credentials(client, db_sessionmaker, monkeypatch):
    from app.routers import auth
    from tests.helpers import shop_post

    original_password_work = auth.password_work

    async def reset_after_verification(function, *args):
        verified = await original_password_work(function, *args)
        if function is verify_password and verified:
            async with db_sessionmaker() as other:
                token = await issue_reset_token(other, "demo@test.ru")
                assert await reset_password(other, token, "replacement")
        return verified

    monkeypatch.setattr(auth, "password_work", reset_after_verification)
    assert fixtures.add(client).status_code == 200
    response = shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"}, follow_redirects=False)
    assert response.status_code == 401
    assert client.get("/garage", follow_redirects=False).status_code == 303
    assert client.get("/api/v1/cart/count").json() == {"count": 1}
