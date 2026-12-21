"""Проверки мониторинга с локальной БД и поддельными HTTP-ответами."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app import db
from app.models import LivePaymentAttempt, Order, PriceListImport
from app.services.telegram_notifications import DeliveryError
from scripts import shop_monitor as monitor
from tests import test_cart_flow as shop
from tests import test_telegram_notifications as tg

settings = tg.settings

db_sessionmaker = shop.db_sessionmaker


async def test_storefront_rejects_bad_health_response():
    for response, ok in (
        (httpx.Response(200, json={"status": "ok"}), True),
        (httpx.Response(200, text="maintenance"), False),
        (httpx.Response(503, json={"status": "ok"}), False),
        (httpx.Response(200, json=[]), False),
    ):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req, response=response: response)
        ) as client:
            assert await monitor.site_ok(client, "https://shop.test") is ok


def test_problem_queries_skip_regular_operations(db_sessionmaker, settings):
    now = datetime.now(UTC)
    settings.price_list_url = "https://example.test/price"

    async def check():
        async with db_sessionmaker.begin() as session:
            session.add(Order(id=1, customer_id=1, number="DAP-1"))
            for idx, (age, state, pid, rejected) in enumerate(
                [
                    (3, None, None, False),
                    (90, "NEW", "42", False),
                    (45, "LOCAL_RELEASED", None, False),
                    (45, None, None, True),
                ]
            ):
                session.add(
                    LivePaymentAttempt(
                        order_id=1,
                        amount=100,
                        terminal_digest="fake",
                        bank_order_id=str(idx),
                        created_at=now - timedelta(minutes=age),
                        payment_id=pid,
                        status=state,
                        init_not_created=rejected,
                    )
                )
            session.add(
                PriceListImport(
                    warehouse=settings.price_list_warehouse,
                    source="local",
                    status="done",
                )
            )
        assert await monitor.database_checks(db_sessionmaker, settings, now) == {
            "import": True,
            "payment": True,
        }
        async with db_sessionmaker.begin() as session:
            await session.execute(update(PriceListImport).values(status="failed"))
            await session.execute(
                update(LivePaymentAttempt)
                .where(LivePaymentAttempt.bank_order_id == "0")
                .values(created_at=now - timedelta(minutes=20))
            )
        assert await monitor.database_checks(db_sessionmaker, settings, now) == {
            "import": False,
            "payment": False,
        }

    asyncio.run(check())


def test_pool_timeout_visible_without_changing_original_error(monkeypatch, tmp_path):
    marker = tmp_path / "pool"
    monkeypatch.setattr(db, "POOL_TIMEOUT_MARKER", marker)
    monkeypatch.setattr(db.get_settings(), "app_env", "production")

    async def check():
        sessions = db.get_session()
        await anext(sessions)
        with pytest.raises(PoolTimeout):
            await sessions.athrow(PoolTimeout("pool busy"))

    asyncio.run(check())
    assert marker.exists() and not marker.read_bytes()
    assert not monitor.pool_ok(marker, marker.stat().st_mtime + 1)
    assert monitor.pool_ok(marker, marker.stat().st_mtime + 301)


async def test_alert_is_deduplicated_and_recovery_requires_positive_evidence():
    sent = []
    state = monitor.Alerts()

    async def send(text):
        sent.append(text)

    for ok in (False, True, False, False, False, None, None):
        await state.observe({"payment": ok}, send)
    assert len(sent) == 1 and "плат" in sent[0].lower()
    for _ in range(3):
        await state.observe({"payment": True}, send)
    assert len(sent) == 2 and "Восстановлено" in sent[1]


async def test_telegram_failure_retried_only_in_verified_private_group(settings):
    requests = []
    state = monitor.Alerts()
    public = True

    def responder(request):
        requests.append(request.url.path.rsplit("/", 1)[-1])
        if requests[-1] == "getChat":
            if public:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": {"type": "supergroup", "id": -100123, "username": "bad"},
                    },
                )
            return tg.group_response()
        body = json.loads(request.content)
        assert "магазин" in body["text"].lower()
        assert body["chat_id"] == "-100123"
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.MockTransport(responder) as transport:

        async def send(text):
            await monitor.notify(transport, settings, text)

        await state.observe({"site": False}, send)
        with pytest.raises(DeliveryError):
            await state.observe({"site": False}, send)
        assert "sendMessage" not in requests
        public = False
        await state.observe({"site": False}, send)
        await state.observe({"site": False}, send)
        assert requests.count("sendMessage") == 1
