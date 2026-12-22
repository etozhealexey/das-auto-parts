"""Доставка уведомлений из очереди магазина в закрытую группу менеджеров."""

import asyncio
import logging
from collections.abc import Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import load_only

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import OrderItem
from app.models import TelegramOrderNotification as Notification
from app.services.telegram_group import private_group_id

log = logging.getLogger(__name__)
POLL_SECONDS = 3.1
SEND_TIMEOUT = 12
LEASE_SECONDS = 90
MESSAGE_LIMIT = 4096

# У реального HTTP/1.1 транспорта даже DEBUG-запись ответа может содержать токен
# в Location. Фильтр действует лишь в задаче запроса бота, другие клиенты пишут свои логи.
_telegram_request = ContextVar("telegram_request", default=False)


def _allow_transport_log(_record: logging.LogRecord) -> bool:
    return not _telegram_request.get()


for _name in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_name).addFilter(_allow_transport_log)


async def _claim(factory: async_sessionmaker) -> tuple[Notification, Sequence[OrderItem]] | None:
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
        event = result.scalar_one_or_none()
        if event is None:
            return None
        # Для заказов с сайта состав фиксируется при оформлении, в том числе у старых событий.
        items = await session.scalars(
            select(OrderItem)
            .where(OrderItem.order_id == event.order_id)
            .options(
                load_only(
                    OrderItem.brand, OrderItem.code, OrderItem.name, OrderItem.qty, OrderItem.price
                )
            )
            .order_by(OrderItem.id)
        )
        return event, items.all()


def _rub(amount: Decimal | float) -> str:
    return f"{amount:,.2f} ₽".replace(",", " ").replace(".", ",")


def format_order_notification(
    event: Notification, items: Sequence[OrderItem], origin: str
) -> tuple[str, str, str]:
    """Заголовок, строки заказа и ссылка в порядке отображения."""
    header = f"Новый заказ {event.number}\nСумма: {_rub(event.total)}"
    lines = []
    for index, item in enumerate(items, 1):
        part = " ".join(f"{item.brand} {item.code}".split())
        name = " ".join((item.name or "").split()) or "Без названия"
        lines.append(
            f"{index}. {part} — {name}\n   {item.qty} шт. × {_rub(item.price)} = {_rub(item.total)}"
        )
    return header, "\n".join(lines), f"{origin.rstrip('/')}/crm/orders/{event.order_id}"


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _order_request(
    settings: Settings, event: Notification, items: Sequence[OrderItem]
) -> tuple[str, dict]:
    if not items:
        raise DeliveryError("в заказе нет позиций для уведомления")
    header, listing, crm_link = format_order_notification(
        event, items, settings.telegram_public_origin
    )
    text = f"{header}\n\n{listing}\n\n{crm_link}"
    target = {"chat_id": settings.telegram_chat_id}
    if len(text) <= MESSAGE_LIMIT:
        # Артикулы, URL и @упоминания из каталога остаются буквальным текстом.
        entity = {
            "type": "pre",
            "offset": _utf16_length(header) + 2,
            "length": _utf16_length(listing),
        }
        return "sendMessage", {
            "json": {
                **target,
                "text": text,
                "entities": [entity],
                "link_preview_options": {"is_disabled": True},
            }
        }
    return "sendDocument", {
        "data": {**target, "caption": f"{header}\n\n{crm_link}"},
        "files": {
            "document": (f"{event.number}.txt", text.encode("utf-8"), "text/plain; charset=utf-8")
        },
    }


class DeliveryError(Exception):
    def __init__(self, reason: str, retry_after: int = 0, *, uncertain: bool = False):
        super().__init__(reason)
        self.retry_after = retry_after
        # При потере подтверждения сообщение могло дойти. Стратегию повтора
        # выбирает вызывающая служба, очередь заказов сохраняет прежнее поведение.
        self.uncertain = uncertain


async def _api(transport: httpx.AsyncBaseTransport, token: str, method: str, **request_body):
    # Прямой транспорт не логирует URL через AsyncClient и не переходит по redirect.
    request = httpx.Request("POST", f"https://api.telegram.org/bot{token}/{method}", **request_body)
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
    rejected = isinstance(body, dict) and body.get("ok") is False
    raise DeliveryError(
        f"Telegram HTTP {response.status_code}",
        retry_after,
        uncertain=method != "getChat" and not rejected,
    )


async def _send(
    transport: httpx.AsyncBaseTransport,
    settings: Settings,
    event: Notification,
    items: Sequence[OrderItem],
):
    method, body = _order_request(settings, event, items)
    await send_to_group(transport, settings, method, **body)


async def send_to_group(transport, settings, method, **body):
    """Отправка только в настроенную закрытую группу с проверкой перед каждым сообщением."""
    token = settings.telegram_bot_token.get_secret_value()
    context_token = _telegram_request.set(True)
    sending = False
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            chat = await _api(
                transport, token, "getChat", json={"chat_id": settings.telegram_chat_id}
            )
            if private_group_id(chat) != int(settings.telegram_chat_id):
                raise DeliveryError("адресат не подтверждён как закрытая группа")
            sending = True
            message = await _api(transport, token, method, **body)
            if not isinstance(message, dict) or type(message.get("message_id")) is not int:
                raise DeliveryError("Telegram не подтвердил отправку", uncertain=True)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        # При ошибке соединения или ожидании свободного подключения запрос
        # ещё не отправлен. Тайм-аут записи или чтения уже неоднозначен.
        before_request = isinstance(
            exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
        )
        raise DeliveryError(
            "сеть или некорректный ответ", uncertain=sending and not before_request
        ) from None
    finally:
        _telegram_request.reset(context_token)


async def deliver_next(
    factory: async_sessionmaker, transport: httpx.AsyncBaseTransport, settings: Settings
) -> float:
    """Доставить одну запись. Вернуть паузу до следующего обращения к Telegram."""
    claim = await _claim(factory)
    if claim is None:
        return POLL_SECONDS
    event, items = claim

    pause = POLL_SECONDS
    try:
        await _send(transport, settings, event, items)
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
