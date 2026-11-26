import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import Base
from app.models import Customer
from scripts import seed


@pytest.mark.asyncio
async def test_seed_leaves_existing_loginless_contact_untouched(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(seed, "SessionLocal", factory)
    monkeypatch.setattr(get_settings(), "database_url", "sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as session:
            session.add(Customer(name="Existing company", initials="EC"))
        await seed.seed()
        async with factory() as session:
            account = await session.scalar(select(Customer))
            assert (account.email, account.password_hash) == (None, None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "url"),
    [
        ("production", "postgresql+asyncpg://localhost/test"),
        ("local", "postgresql+asyncpg://db.example.test/live"),
        ("local", "postgresql+asyncpg://localhost/db?host=remote.example.test"),
        ("local", "postgresql+asyncpg:///implicit"),
    ],
)
async def test_seed_refuses_before_opening_database(monkeypatch, mode, url):
    def unexpected():
        pytest.fail("seed attempted to open a non-local database")

    monkeypatch.setattr(get_settings(), "app_env", mode)
    monkeypatch.setattr(get_settings(), "database_url", url)
    monkeypatch.setattr(seed, "SessionLocal", unexpected)
    with pytest.raises(SystemExit):
        await seed.seed()
