"""Периодический импорт складского прайса. Запуск: python -m scripts.pricelist_worker."""

import asyncio
import logging
import signal

from app.services.pricelist.importer import refresh_loop


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Дождаться текущего импорта, не начиная следующий.
        loop.add_signal_handler(sig, stop.set)
    await refresh_loop(stop)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # В URL запроса httpx может быть токен поставщика.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(main())
