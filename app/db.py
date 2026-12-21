from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import Settings, get_settings


class Base(DeclarativeBase):
    pass


def create_db_engine(settings: Settings) -> AsyncEngine:
    url = make_url(settings.database_url)
    pool_options = {}
    if url.get_backend_name() == "postgresql":
        pool_options = {
            "pool_size": settings.db_pool_size,
            "max_overflow": settings.db_max_overflow,
            "pool_recycle": settings.db_pool_recycle_seconds,
        }
    return create_async_engine(
        url, echo=False, pool_pre_ping=True, hide_parameters=True, **pool_options
    )


POOL_TIMEOUT_MARKER = Path("data/.storefront-pool-timeout")
engine = create_db_engine(get_settings())
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        try:
            yield session
        except PoolTimeout:
            # Монитор работает отдельно, даже когда у приложения закончились подключения.
            if get_settings().app_env == "production":
                with suppress(OSError):
                    POOL_TIMEOUT_MARKER.touch(mode=0o600)
            raise
