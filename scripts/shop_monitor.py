"""Независимая от веб-процесса проверка магазина. Запускается отдельной службой."""

import asyncio
import json
import logging
import os
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import POOL_TIMEOUT_MARKER, SessionLocal
from app.models import LivePaymentAttempt, PriceListImport, TelegramOrderNotification
from app.services.tbank_accounting import pending_attempts
from app.services.telegram_notifications import DeliveryError, send_to_group
from scripts.monitor_services import HEARTBEAT, service_checks, worker_ok

log = logging.getLogger(__name__)
LABELS = {
    "site": "Магазин по HTTPS",
    "database": "Подключение к базе данных",
    "pool": "Свободные подключения к базе магазина",
    "payment": "Проверка создания платежей Т-Банка",
    "import": "Загрузка нового прайса поставщика",
    "running": "Импорт прайса дольше 30 минут",
    "pricelist": "Служба обновления прайса",
    "worker": "Плановая проверка прайса",
    "fresh": "Прайс поставщика за последние 26 часов",
    "crm": "Доступность CRM",
    "notifications": "Доставка уведомлений о заказах в Telegram",
    "disk": "Свободное место на диске (нужно больше 20%)",
    "critical": "Критический порог диска (нужно больше 10% свободного места)",
    "systemd": "Проверка состояния фоновых служб",
    "backup": "Ежедневная резервная копия",
    "offer-cleanup": "Очистка устаревших предложений",
    "tbank-reconcile": "Автоматическая сверка платежей Т-Банка",
    "daily-report": "Отправка ежедневного отчёта",
}
PROBLEMS = {
    "import": "Не удалось обновить прайс. Проверьте журнал импорта",
    "worker": "Ошибка плановой проверки прайса или загрузчик перестал отвечать",
    "fresh": "Нет свежего прайса за 26 часов. Проверьте выгрузку поставщика",
    "running": "Загрузка прайса не завершилась за 30 минут",
    "disk": "На диске осталось 20% места или меньше",
    "critical": "На диске осталось 10% места или меньше",
}


async def site_ok(client, origin, *, crm=False):
    try:
        async with asyncio.timeout(10):
            if crm:
                response = await client.get(
                    "http://127.0.0.1:8001/healthz", headers={"Host": httpx.URL(origin).host}
                )
            else:
                response = await client.get(origin.rstrip("/") + "/api/v1/health")
            response.raise_for_status()
            body = response.json()
            return (
                isinstance(body, dict)
                and body.get("status") == "ok"
                and (not crm or body.get("service") == "crm")
            )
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
        queue = TelegramOrderNotification
        overdue = await session.scalar(
            select(queue.order_id)
            .where(
                queue.sent_at.is_(None),
                queue.next_attempt_at.is_not(None),
                (queue.next_attempt_at < now - timedelta(minutes=10)) | (queue.attempts >= 5),
            )
            .limit(1)
        )
        result["notifications"] = overdue is None
        if settings.price_list_url or settings.price_list_source == "mail":
            price = PriceListImport
            query = (
                select(price)
                .where(price.warehouse == settings.price_list_warehouse)
                .order_by(price.id.desc())
                .limit(1)
            )
            latest = await session.scalar(query)
            failed = await session.scalar(query.where(price.status == "failed"))
            success = await session.scalar(query.where(price.status == "done"))
            # Пропуск старого файла не обновляет данные и не исправляет прошлую ошибку.
            result["failed_id"] = failed.id if failed else 0
            result["import"] = (
                success.id > result["failed_id"] if success else (False if failed else None)
            )
            result["running"] = (
                not latest
                or latest.status != "running"
                or now - latest.loaded_at <= timedelta(minutes=30)
            )
            result["fresh"] = bool(
                success
                and now - (success.source_updated_at or success.loaded_at) <= timedelta(hours=26)
            )
        return result


def disk_checks():
    try:
        usage = shutil.disk_usage("/")
        capacity = usage.free + usage.used
        return {"disk": 5 * usage.free > capacity, "critical": 10 * usage.free > capacity}
    except OSError:
        return {"disk": None, "critical": None}


async def sample(client, settings):
    price_enabled = bool(settings.price_list_url or settings.price_list_source == "mail")
    site, crm, services = await asyncio.gather(
        site_ok(client, settings.telegram_public_origin),
        site_ok(client, settings.telegram_public_origin, crm=True),
        service_checks(price_enabled),
    )
    results = {
        **services,
        **disk_checks(),
        "site": site,
        "crm": crm,
        "pool": pool_ok(POOL_TIMEOUT_MARKER, time.time()),
    }
    if price_enabled:
        results["worker"] = worker_ok(HEARTBEAT, time.time(), settings.price_list_refresh_minutes)
    try:
        async with asyncio.timeout(10):
            results.update(await database_checks(SessionLocal, settings, datetime.now(UTC)))
        results["database"] = True
    except (SQLAlchemyError, OSError, TimeoutError):
        # Если БД недоступна, данных о восстановлении платежей и импорта нет.
        results["database"] = False
    return results


class Alerts:
    """Ошибку импорта сообщаем сразу, для остальных сбоев ждём две проверки."""

    def __init__(self, path=None):
        self.open = set()
        self.previous = {}
        self.failed_id = None
        self.path = path
        if path:
            try:
                saved = json.loads(path.read_text())
                self.open = set(saved["open"]) & LABELS.keys()
                self.failed_id = saved["failed_id"]
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, KeyError):
                log.warning("Не удалось прочитать состояние оповещений")

    def save(self):
        if not self.path:
            return
        try:
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps({"open": sorted(self.open), "failed_id": self.failed_id}))
            temp.replace(self.path)
        except OSError:
            log.warning("Не удалось записать состояние оповещений")

    async def observe(self, results, send):
        # Два письма могут быть разобраны между опросами. Сдвигаем отметку
        # только после подтверждения доставки или в уже открытом инциденте.
        results = results.copy()
        failed_id = results.pop("failed_id", self.failed_id)
        if self.failed_id is None and failed_id and results.get("import") is False:
            # При первом запуске запись о сбое может оказаться единственной.
            # Даже после рестарта повторим её, если Telegram сейчас недоступен.
            self.failed_id = failed_id - 1
            self.save()
        recovered = (
            self.failed_id is not None
            and failed_id is not None
            and failed_id > self.failed_id
            and results.get("import") is True
            and "import" not in self.open
        )
        changed = {
            key
            for key, ok in results.items()
            if ok is not None
            and ok == (key in self.open)
            and (self.previous.get(key) is ok or (key == "import" and not ok))
        }
        self.previous = results.copy()
        lines = [
            "Восстановлено — " + LABELS[key]
            if results[key]
            else "Требует внимания — " + PROBLEMS.get(key, LABELS[key])
            for key in sorted(changed)
        ]
        if recovered:
            lines.append("Сбой обновления прайса между проверками. Загрузка уже восстановлена")
        if lines:
            await send("Das-Auto-Parts\n" + "\n".join(lines))
        if changed or failed_id != self.failed_id:
            self.open.symmetric_difference_update(changed)
            self.failed_id = failed_id
            self.save()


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
    directory = os.getenv("STATE_DIRECTORY")
    state = Alerts(Path(directory) / "alerts.json" if directory else None)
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
