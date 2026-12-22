"""Итоги вчерашнего дня для закрытой группы менеджеров. Запуск через systemd."""

import asyncio
import fcntl
import logging
import os
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, text

from app.config import get_settings
from app.db import SessionLocal, engine
from app.models import Order, Payment
from app.services.telegram_notifications import DeliveryError, send_to_group
from crm.models import CashEntry
from crm.report_profit import sales_report

MSK = ZoneInfo("Europe/Moscow")
log = logging.getLogger(__name__)


def rub(value):
    return f"{value:,.2f} ₽".replace(",", " ").replace(".", ",")


async def new_orders(session, since, until, credits):
    # Возврат по новому заказу может быть только в эти же сутки или позднее.
    # Авансы без заказа и кассовые операции вне баланса клиента не распределяем.
    returned = defaultdict(Decimal)
    for credit, request, _ in credits:
        returned[request.order_id] += credit.price * credit.qty
    orders = await session.execute(
        select(Order.id, Order.total, func.coalesce(func.sum(Payment.amount), 0))
        .outerjoin(CashEntry, CashEntry.order_id == Order.id)
        .outerjoin(Payment, (Payment.id == CashEntry.payment_id) & (Payment.created_at < until))
        .where(
            Order.created_at >= since,
            Order.created_at < until,
            Order.tbank_demo.is_(False),
            Order.status.notin_(("draft", "cancelled")),
        )
        .group_by(Order.id, Order.total)
    )
    count = unpaid = 0
    due = Decimal(0)
    for order_id, total, paid in orders:
        count += 1
        balance = total - returned[order_id] - paid
        if balance > 0:
            due += balance
            unpaid += 1
    return count, unpaid, due


async def daily_message(session, day: date) -> str:
    since = datetime.combine(day, time.min, tzinfo=MSK).astimezone(UTC)
    until = since + timedelta(days=1)
    sales = await sales_report(session, since, until)
    count, unpaid, due = await new_orders(session, since, until, sales.credits)
    lines = [
        f"Das-Auto-Parts · {day:%d.%m.%Y} (МСК)",
        f"Новых заказов — {count}",
        f"Осталось к оплате по новым заказам — {unpaid} на {rub(due)}",
        "По текущему составу и статусам, с оплатами и возвратами до конца дня.",
        "Учтены только платежи, привязанные к заказам.",
        "",
        f"Реализация за вычетом возвратов — {rub(sales.revenue)}",
    ]
    for reversal, label in ((False, "Возвраты"), (True, "Сторно возвратов")):
        rows = [c for c, _, _ in sales.credits if bool(c.reversal_of) == reversal]
        qty = sum(abs(c.qty) for c in rows)
        amount = sum(c.price * abs(c.qty) for c in rows)
        lines.append(f"{label} — {qty} шт. на {rub(amount)}")

    profit = sales.profit
    scope = " по известным позициям" if profit.missing_lines and profit.known_lines else ""
    lines.append("")
    for label, amount in (("Себестоимость", profit.cost), ("Валовая прибыль", profit.amount)):
        value = rub(amount) if profit.total is not None else "нет данных"
        lines.append(f"{label}{scope} — {value}")
    if profit.missing_lines:
        lines.append(
            f"Без закупочной цены — {profit.missing_lines} стр. на {rub(profit.missing_revenue)}"
        )
    return "\n".join(lines)


def sync_directory(state: Path):
    # Фиксируем имя пустой отметки на диске до внешнего запроса и после переименования.
    fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def send_report(factory, transport, settings, state: Path, now: datetime) -> bool:
    local = now.astimezone(MSK)
    if local.hour < 9:
        return False
    if not settings.telegram_order_notifications_enabled:
        raise DeliveryError("Не настроена закрытая группа Telegram")
    day = local.date() - timedelta(days=1)
    sent = state / f"{day}.sent"
    sending = state / f"{day}.sending"
    with (state / "report.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if sent.exists():
            return False
        if sending.exists():
            log.error("Проверьте доставку отчёта за %s в группе и отметку %s", day, sending.name)
            raise DeliveryError("Требуется ручная сверка отчёта", uncertain=True)
        async with factory() as session:
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
            message = await daily_message(session, day)
        link = f"{settings.telegram_public_origin.rstrip('/')}/crm/reports?from={day}&to={day}"
        # Сбой процесса или потеря ответа оставляет .sending до ручной сверки.
        # Без заранее сохранённой отметки запрос отправлять нельзя.
        sending.touch(exist_ok=False)
        try:
            sync_directory(state)
        except OSError:
            sending.unlink()
            raise
        try:
            await send_to_group(
                transport,
                settings,
                "sendMessage",
                json={
                    "chat_id": settings.telegram_chat_id,
                    "text": f"{message}\n\n{link}",
                    "link_preview_options": {"is_disabled": True},
                },
            )
        except DeliveryError as exc:
            if not exc.uncertain:
                sending.unlink()
                sync_directory(state)
            raise
        sending.replace(sent)
        sync_directory(state)
        return True


async def main() -> int:
    try:
        state = Path(os.environ["STATE_DIRECTORY"])
        async with httpx.AsyncHTTPTransport() as transport:
            await send_report(SessionLocal, transport, get_settings(), state, datetime.now(UTC))
        return 0
    except Exception as exc:  # noqa: BLE001 — скрываем параметры БД и адрес бота в журнале
        log.error("Не удалось отправить дневной отчёт (%s)", type(exc).__name__)
        return 1
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
