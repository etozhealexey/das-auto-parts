import pytest
from pydantic import ValidationError
from sqlalchemy import text

from app.config import Settings
from app.db import create_db_engine


@pytest.mark.parametrize("values", [None, (2, 13, 1800), (2, 0, 1), (1, 1, -1), (1, 0, -1)])
def test_postgres_pool_from_environment(monkeypatch, values):
    names = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_RECYCLE_SECONDS")
    for index, name in enumerate(names):
        if values is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(values[index]))

    pool = create_db_engine(Settings(_env_file=None)).pool
    assert (pool.size(), pool._max_overflow, pool._recycle) == (values or (5, 10, -1))
    assert pool._pre_ping


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"db_pool_size": 0}, "db_pool_size"),
        ({"db_max_overflow": -1}, "db_max_overflow"),
        ({"db_pool_recycle_seconds": -2}, "db_pool_recycle_seconds"),
        ({"db_pool_recycle_seconds": 0}, "DB_POOL_RECYCLE_SECONDS"),
    ],
)
def test_invalid_pool_configuration(overrides, error):
    with pytest.raises(ValidationError, match=error):
        Settings(_env_file=None, **overrides)


@pytest.mark.parametrize(("size", "overflow"), [(1, 0), (2, 13)])
async def test_sqlite_in_memory_with_postgres_pool_settings(size, overflow):
    settings = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        db_pool_size=size,
        db_max_overflow=overflow,
        db_pool_recycle_seconds=1800,
    )
    engine = create_db_engine(settings)
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text("select 1")) == 1
    finally:
        await engine.dispose()
