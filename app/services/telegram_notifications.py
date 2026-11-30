"""Доставка уведомлений из очереди магазина в закрытую группу менеджеров."""

import asyncio
import logging
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import TelegramOrderNotification as Notification
from app.services.telegram_group import private_group_id

log = logging.getLogger(__name__)
POLL_SECONDS = 3.1
SEND_TIMEOUT = 12
LEASE_SECONDS = 90

# У реального HTTP/1.1 транспорта даже DEBUG-запись ответа может содержать токен
# в Location. Фильтр действует лишь в задаче запроса бота, другие клиенты пишут свои логи.
_telegram_request = ContextVar("telegram_request", default=False)


def _allow_transport_log(_record: logging.LogRecord) -> bool:
    return not _telegram_request.get()


for _name in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_name).addFilter(_allow_transport_log)


async def _claim(factory: async_sessionmaker) -> Notification | None:
    now = datetime.now(UTC)
    due = Notification.next_attempt_at <= now
    candidate = (
        select(Notification.order_id)
        .where(due)
        .order_by(Notification.next_attempt_at, Notification.order_id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    # Одна транзакция резервирует запись. После сбоя процесса бронь истечёт.
    async with factory.begin() as session:
        result = await session.execute(
            update(Notification)
            .where(Notification.order_id == candidate, due)
            .values(
                next_attempt_at=now + timedelta(seconds=LEASE_SECONDS),
                attempts=Notification.attempts + 1,
            )
            .returning(Notification)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none()


def _message(event: Notification, origin: str) -> str:
    return (
        f"Новый заказ {event.number}\n"
        f"Сумма: {event.total:.2f} ₽\n"
        f"Количество: {event.quantity} шт.\n"
        f"{origin.rstrip('/')}/crm/orders/{event.order_id}"
    )


class DeliveryError(Exception):
    def __init__(self, reason: str, retry_after: int = 0):
        super().__init__(reason)
        self.retry_after = retry_after


async def _api(transport: httpx.AsyncBaseTransport, token: str, method: str, payload: dict):
    # Прямой транспорт не логирует URL через AsyncClient и не переходит по redirect.
    request = httpx.Request("POST", f"https://api.telegram.org/bot{token}/{method}", json=payload)
    response = await transport.handle_async_request(request)
    try:
        await response.aread()
        body = response.json()
    finally:
        await response.aclose()
    if (
        response.is_success
        and isinstance(body, dict)
        and body.get("ok") is True
        and "result" in body
    ):
        return body["result"]
    parameters = body.get("parameters") if isinstance(body, dict) else None
    retry = parameters.get("retry_after") if isinstance(parameters, dict) else None
    retry_after = retry if type(retry) is int and 0 < retry <= 2**31 - 1 else 0
    raise DeliveryError(f"Telegram HTTP {response.status_code}", retry_after)


async def _send(transport: httpx.AsyncBaseTransport, settings: Settings, event: Notification):
    token = settings.telegram_bot_token.get_secret_value()
    target = {"chat_id": settings.telegram_chat_id}
    context_token = _telegram_request.set(True)
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            chat = await _api(transport, token, "getChat", target)
            if private_group_id(chat) != int(settings.telegram_chat_id):
                raise DeliveryError("адресат не подтверждён как закрытая группа")
            message = await _api(
                transport,
                token,
                "sendMessage",
                {
                    **target,
                    "text": _message(event, settings.telegram_public_origin),
                    "link_preview_options": {"is_disabled": True},
                },
            )
            if not isinstance(message, dict) or type(message.get("message_id")) is not int:
                raise DeliveryError("Telegram не подтвердил отправку")
    except (httpx.HTTPError, OSError, ValueError):
        raise DeliveryError("сеть или некорректный ответ") from None
    finally:
        _telegram_request.reset(context_token)


async def deliver_next(
    factory: async_sessionmaker, transport: httpx.AsyncBaseTransport, settings: Settings
) -> float:
    """Доставить одну запись. Вернуть паузу до следующего обращения к Telegram."""
    event = await _claim(factory)
    if event is None:
        return POLL_SECONDS

    pause = POLL_SECONDS
    try:
        await _send(transport, settings, event)
    except DeliveryError as exc:
        delay = max(min(15 * 2 ** min(event.attempts - 1, 8), 3600), exc.retry_after)
        next_attempt = datetime.now(UTC) + timedelta(seconds=delay)
        sent_at = None
        pause = max(pause, exc.retry_after)
        log.warning("Заказ %s: %s, повтор через %s с", event.number, exc, delay)
    else:
        next_attempt = None
        sent_at = datetime.now(UTC)

    # Если срок брони истёк и запись захватили вновь, завершать её может только новый обработчик.
    async with factory.begin() as session:
        await session.execute(
            update(Notification)
            .where(Notification.order_id == event.order_id, Notification.attempts == event.attempts)
            .values(sent_at=sent_at, next_attempt_at=next_attempt)
        )
    return pause


async def notification_loop(stop: asyncio.Event) -> None:
    settings = get_settings()
    if not settings.telegram_order_notifications_enabled:
        return
    async with httpx.AsyncHTTPTransport() as transport:
        while not stop.is_set():
            try:
                pause = await deliver_next(SessionLocal, transport, settings)
            except Exception as exc:  # noqa: BLE001 — цикл должен пережить сбой БД или транспорта
                # Исключения библиотек могут содержать параметры соединения или запроса.
                log.error("Сбой обработки очереди Telegram (%s)", type(exc).__name__)
                pause = 15
            try:
                await asyncio.wait_for(stop.wait(), timeout=pause)
            except TimeoutError:
                pass
