"""Доставка заявок dasautopartseu.ru. Единственный обработчик очереди запускает systemd."""

import asyncio
import logging
import os
import stat
import time
from pathlib import Path

import httpx

from app.config import get_settings
from app.services.telegram_notifications import MESSAGE_LIMIT, DeliveryError, send_to_group

QUEUE = Path("/var/spool/daseu")
log = logging.getLogger(__name__)


def read_lead(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
            raise ValueError("Invalid lead")
        text = stream.read(65537).decode().strip()
        if not text:
            raise ValueError("Empty lead")
        return text


async def deliver(transport, settings, body):
    title = "Новая заявка · dasautopartseu.ru"
    text = f"{title}\n\n{body}"
    target = {"chat_id": settings.telegram_chat_id}
    if len(text.encode("utf-16-le")) // 2 > MESSAGE_LIMIT:
        await send_to_group(
            transport,
            settings,
            "sendDocument",
            data={**target, "caption": title},
            files={"document": ("lead.txt", body.encode(), "text/plain; charset=utf-8")},
        )
    else:
        await send_to_group(
            transport,
            settings,
            "sendMessage",
            json={
                **target,
                "text": text,
                "link_preview_options": {"is_disabled": True},
                "entities": [
                    {
                        "type": "pre",
                        "offset": len(title) + 2,
                        "length": len(body.encode("utf-16-le")) // 2,
                    }
                ],
            },
        )


async def drain(folder, settings, transport):
    for pending in sorted(folder.glob("*.lead")):
        # После потери подтверждения повтор может продублировать заявку.
        review = pending.with_suffix(".review")
        pending.rename(review)
        try:
            body = read_lead(review)
        except (OSError, ValueError):
            log.error("Ошибка чтения заявки %s", review.name)
            continue
        try:
            await deliver(transport, settings, body)
        except DeliveryError as exc:
            if exc.uncertain:
                log.error("Требуется сверка доставки %s", review.name)
                continue
            # Не оставляем отклонённую заявку в начале очереди.
            review.rename(folder / f"retry-{time.time_ns()}.lead")
            log.warning("Доставка отложена: %s", exc)
            return max(30, exc.retry_after)
        review.unlink()
        await asyncio.sleep(1)
    return 3


async def main():
    settings = get_settings()
    if not settings.telegram_order_notifications_enabled:
        raise SystemExit("Уведомления Telegram отключены")
    for path in QUEUE.glob("*.review"):
        log.error("После перезапуска требуется сверка доставки %s", path.name)
    async with httpx.AsyncHTTPTransport() as transport:
        while True:
            await asyncio.sleep(await drain(QUEUE, settings, transport))


if __name__ == "__main__":
    asyncio.run(main())
