"""Независимая от веб-процесса проверка магазина. Запускается отдельной службой."""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import POOL_TIMEOUT_MARKER, SessionLocal
from app.models import LivePaymentAttempt, PriceListImport
from app.services.tbank_accounting import pending_attempts
from app.services.telegram_notifications import DeliveryError, send_to_group

log = logging.getLogger(__name__)
LABELS = {
    "site": "Магазин по HTTPS",
    "database": "Подключение к базе данных",
    "pool": "Свободные подключения к базе магазина",
    "payment": "Проверка создания платежей Т-Банка",
    "import": "Импорт складского прайса",
}


async def site_ok(client, origin):
    try:
        async with asyncio.timeout(10):
            response = await client.get(origin.rstrip("/") + "/api/v1/health")
            response.raise_for_status()
            body = response.json()
            return isinstance(body, dict) and body.get("status") == "ok"
    except (httpx.HTTPError, TimeoutError, ValueError):
        return False


def pool_ok(marker, now):
    try:
        return now - marker.stat().st_mtime > 300
    except FileNotFoundError:
        return True
    except OSError:
        return None


async def database_checks(factory, settings, now):
    async with factory() as session:
        # Обычное ожидание оплаты покупателем не является инцидентом.
        attempt = LivePaymentAttempt
        unresolved = await session.scalar(
            pending_attempts()
            .where(
                attempt.payment_id.is_(None),
                attempt.status.is_(None),
                attempt.created_at < now - timedelta(minutes=15),
            )
            .limit(1)
        )
        result = {"payment": unresolved is None}
        if settings.price_list_url or settings.price_list_source == "mail":
            latest = await session.scalar(
                select(PriceListImport.status)
                .where(
                    PriceListImport.warehouse == settings.price_list_warehouse,
                    PriceListImport.status != "running",
                )
                .order_by(PriceListImport.id.desc())
                .limit(1)
            )
            result["import"] = latest in ("done", "skipped")
        return result


async def sample(client, settings):
    results = {
        "site": await site_ok(client, settings.telegram_public_origin),
        "pool": pool_ok(POOL_TIMEOUT_MARKER, time.time()),
    }
    try:
        async with asyncio.timeout(10):
            results.update(await database_checks(SessionLocal, settings, datetime.now(UTC)))
        results["database"] = True
    except (SQLAlchemyError, OSError, TimeoutError):
        # Если БД недоступна, данных о восстановлении платежей и импорта нет.
        results.update({"database": False, "payment": None, "import": None})
    return results


class Alerts:
    """Два последовательных результата для смены состояния. Сбой отправки не гасит сигнал."""

    def __init__(self):
        self.open = set()
        self.previous = {}

    async def observe(self, results, send):
        changed = {
            key
            for key, ok in results.items()
            if ok is not None and self.previous.get(key) is ok and ok == (key in self.open)
        }
        self.previous = results.copy()
        if not changed:
            return
        lines = [
            ("Восстановлено" if results[key] else "Требует внимания") + " — " + LABELS[key]
            for key in sorted(changed)
        ]
        await send("Das-Auto-Parts\n" + "\n".join(lines))
        self.open.symmetric_difference_update(changed)


async def notify(transport, settings, text):
    await send_to_group(
        transport,
        settings,
        "sendMessage",
        json={
            "chat_id": settings.telegram_chat_id,
            "text": text,
        },
    )


async def main():
    settings = get_settings()
    if not settings.telegram_order_notifications_enabled:
        raise SystemExit("Для мониторинга нужно настроить закрытую группу Telegram")
    state = Alerts()
    async with httpx.AsyncClient() as client, httpx.AsyncHTTPTransport() as transport:

        async def send(text):
            await notify(transport, settings, text)

        while True:
            delay = 60
            try:
                await state.observe(await sample(client, settings), send)
            except DeliveryError as exc:
                delay = max(delay, exc.retry_after)
                log.warning("Оповещение не доставлено, повтор через %d с", delay)
            except Exception as exc:  # noqa: BLE001 — сохраняем цикл при сбое диагностики
                # Исключения транспорта и БД могут содержать адреса или реквизиты.
                log.error("Не удалось проверить магазин (%s)", type(exc).__name__)
            await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(main())
