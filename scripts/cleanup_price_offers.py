"""Пакетная очистка старых предложений. Запуск: python -m scripts.cleanup_price_offers."""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import get_settings
from app.db import engine
from app.models import CartItem, PriceOffer

OFFERS = PriceOffer.__table__
CART = CartItem.__table__
RETENTION = timedelta(days=7)


def obsolete(ids, cutoff):
    in_cart = (
        select(1)
        .where(
            CART.c.merged_into_id.is_(None),
            CART.c.provider == OFFERS.c.provider,
            CART.c.offer_key == OFFERS.c.offer_key,
        )
        .exists()
    )
    # Нельзя удалить последнее поколение (даже пустой ответ), пока оно скрывает
    # старое предложение, например защищённое корзиной или занятое другой транзакцией.
    other = OFFERS.alias()
    oldest = (
        select(func.min(other.c.fetched_at))
        .where(other.c.provider == OFFERS.c.provider, other.c.query_code == OFFERS.c.query_code)
        .correlate(OFFERS)
        .scalar_subquery()
    )
    return delete(OFFERS).where(
        OFFERS.c.id.in_(ids),
        OFFERS.c.fetched_at < cutoff,
        ~in_cart,
        OFFERS.c.fetched_at == oldest,
    )


async def cleanup(
    db: AsyncEngine, *, batch_size: int = 1000, max_rows: int = 250_000, pause: float = 0.1
) -> int:
    """Один проход по исходному диапазону id. Отдельная транзакция на каждый пакет."""
    if batch_size <= 0 or max_rows <= 0 or pause < 0:
        raise ValueError("Invalid cleanup limits")
    ttl = timedelta(minutes=get_settings().price_cache_ttl_minutes)
    cutoff = datetime.now(UTC) - max(RETENTION, ttl)
    key = OFFERS.c.id
    async with db.connect() as conn:
        upper = await conn.scalar(select(func.max(key)))
    cursor = removed = 0
    while upper is not None and cursor < upper and removed < max_rows:
        async with db.begin() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                await conn.execute(text("SET LOCAL lock_timeout = '500ms'"))
                await conn.execute(text("SET LOCAL statement_timeout = '10s'"))
            # Ограничиваем и число прочитанных строк, даже если всё свежее или в корзинах.
            page = (
                select(key)
                .where(key > cursor, key <= upper)
                .order_by(key)
                .limit(batch_size)
                .subquery()
            )
            end = await conn.scalar(select(func.max(page.c.id)))
            if end is None:
                break
            remaining = max_rows - removed
            locked = await conn.scalars(
                select(key)
                .where(key > cursor, key <= end, OFFERS.c.fetched_at < cutoff)
                .order_by(key)
                .limit(min(remaining, batch_size))
                .with_for_update(skip_locked=True)
            )
            ids = locked.all()
            if ids:
                # Только после блокировки берём новый снимок корзин. Добавление
                # могло завершиться между началом предыдущего SELECT и блокировкой.
                result = await conn.execute(obsolete(ids, cutoff))
                removed += result.rowcount
            cursor = ids[-1] if len(ids) == remaining else end
        if pause:
            await asyncio.sleep(pause if ids else pause / 5)
    return removed


async def main():
    try:
        removed = await cleanup(engine)
        print(f"Offer cleanup completed: removed={removed}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
