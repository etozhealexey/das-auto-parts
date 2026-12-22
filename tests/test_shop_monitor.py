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
            "failed_id": 0,
            "fresh": True,
            "running": True,
            "notifications": True,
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
            "failed_id": 1,
            "fresh": False,
            "running": True,
            "notifications": True,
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


def test_import_freshness_and_failed_download_are_independent(db_sessionmaker, settings):
    now = datetime.now(UTC)
    settings.price_list_url = "https://example.test/price"

    async def record(status, minutes=0, **extra):
        async with db_sessionmaker.begin() as session:
            session.add(
                PriceListImport(
                    warehouse=settings.price_list_warehouse,
                    source="local",
                    started_at=now - timedelta(minutes=minutes),
                    status=status,
                    **extra,
                )
            )
        return await monitor.database_checks(db_sessionmaker, settings, now)

    async def verify():
        from email.utils import format_datetime

        old = format_datetime(now - timedelta(hours=27))
        await record("done", 90, last_modified=old)
        await record("skipped", 60)
        result = await record("running", 40)
        assert not result["fresh"] and not result["running"] and result["import"]
        result = await record("failed", 30, message="secret")
        assert not result["import"] and result["running"]
        result = await record("skipped", 3)
        assert not result["import"] and not result["fresh"]
        result = await record("done")
        assert result["import"] and result["fresh"] and result["running"]

    asyncio.run(verify())


async def test_import_alert_immediate_and_recovery_persists(tmp_path):
    messages = []

    async def send(text):
        messages.append(text)

    path = tmp_path / "alerts.json"
    await monitor.Alerts(path).observe({"import": False}, send)
    assert len(messages) == 1 and "прайс" in messages[0].lower()
    restarted = monitor.Alerts(path)
    for result in (False, None, True, None, True):
        await restarted.observe({"import": result}, send)
    assert len(messages) == 1
    await restarted.observe({"import": True}, send)
    assert len(messages) == 2 and "Восстановлено" in messages[-1]
    assert not monitor.Alerts(path).open


async def test_worker_check_records_no_change_and_exceptions(monkeypatch, settings, tmp_path):
    from app.services.pricelist import importer

    marker = tmp_path / "heartbeat"
    settings.price_list_url = "https://example.test/price"
    monkeypatch.setattr(importer, "get_settings", lambda: settings)
    monkeypatch.setattr(importer, "FIRST_CHECK_DELAY", 0.001)
    for failed in (True, False):
        stop = asyncio.Event()

        async def run(stop=stop, failed=failed):
            stop.set()
            if failed:
                raise RuntimeError("private URL")

        monkeypatch.setattr(importer, "run_import", run)
        await asyncio.wait_for(importer.refresh_loop(stop, heartbeat=marker), timeout=1)
        now = marker.stat().st_mtime
        assert monitor.worker_ok(marker, now, 30) is (not failed)
        assert not monitor.worker_ok(marker, now + 4500, 30)
        assert "private" not in marker.read_text()


def test_timer_health_handles_started_stale_failed_and_stopped():
    from scripts.monitor_services import timer_ok

    timer = {"ActiveState": "active", "ActiveEnterTimestamp": "@900"}
    service = {"ActiveState": "inactive", "Result": "success", "ExecMainExitTimestamp": "@880"}
    assert timer_ok(timer, service, 1000, 300)
    assert not timer_ok(timer, service, 1181, 300)
    assert not timer_ok(timer, dict(service, Result="exit-code"), 1000, 300)
    assert not timer_ok(dict(timer, ActiveState="inactive"), service, 1000, 300)
    assert timer_ok(timer, dict(service, ExecMainExitTimestamp=""), 1000, 300) is None
    assert not timer_ok(timer, dict(service, ExecMainExitTimestamp=""), 1300, 300)


def test_recovered_import_between_samples_survives_delivery_error(
    db_sessionmaker, settings, tmp_path
):
    now = datetime.now(UTC)
    settings.price_list_url = "https://example.test/price"
    messages = []
    state = tmp_path / "alerts.json"

    async def send(text):
        messages.append(text)

    async def fail(text):
        raise OSError("down")

    async def sample(*statuses):
        async with db_sessionmaker.begin() as s:
            for status in statuses:
                s.add(
                    PriceListImport(
                        warehouse=settings.price_list_warehouse,
                        source="private-source",
                        status=status,
                        message="secret",
                    )
                )
        return await monitor.database_checks(db_sessionmaker, settings, now)

    async def check():
        monitor_state = monitor.Alerts(state)
        await monitor_state.observe(await sample("done"), send)
        with pytest.raises(OSError):
            await monitor_state.observe(await sample("failed", "done"), fail)
        await monitor.Alerts(state).observe(await sample(), send)
        await monitor.Alerts(state).observe(await sample("skipped"), send)
        assert len(messages) == 1
        assert "восстанов" in messages[0].lower() and "прайс" in messages[0].lower()
        assert "private" not in messages[0] and "secret" not in messages[0]

    asyncio.run(check())


def test_long_backup_does_not_use_timer_uptime():
    from scripts.monitor_services import timer_ok

    timer = {"ActiveState": "active", "ActiveEnterTimestamp": "@100"}
    service = {
        "ActiveState": "activating",
        "Result": "success",
        "ExecMainStartTimestamp": "@200000",
        "ExecMainExitTimestamp": "",
    }
    assert timer_ok(timer, service, 200600, 26 * 3600) is None
    assert timer_ok(timer, service, 204000, 26 * 3600) is False


async def test_crm_health_accepts_only_the_internal_crm_response():
    def respond(request):
        assert request.url.host == "127.0.0.1" and request.url.path == "/healthz"
        assert request.headers["host"] == "shop.test"
        return httpx.Response(200, json={"status": "ok", "service": "crm"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert await monitor.site_ok(http, "https://shop.test", crm=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"}))
    ) as http:
        assert not await monitor.site_ok(http, "https://shop.test", crm=True)


def test_separate_disk_thresholds(monkeypatch):
    from types import SimpleNamespace

    for free, flags in [(25, (True, True)), (20, (False, True)), (10, (False, False))]:
        disk = SimpleNamespace(used=100 - free, free=free)
        monkeypatch.setattr(monitor.shutil, "disk_usage", lambda root, disk=disk: disk)
        assert monitor.disk_checks() == dict(zip(("disk", "critical"), flags, strict=True))


def test_order_notification_stuck_or_delivered(db_sessionmaker, settings):
    from app.models import TelegramOrderNotification

    async def verify():
        now = datetime.now(UTC)
        async with db_sessionmaker.begin() as s:
            s.add(Order(id=1, customer_id=1, number="DAP-1"))
            s.add(
                TelegramOrderNotification(
                    order_id=1,
                    number="DAP-1",
                    total=10,
                    quantity=1,
                    attempts=5,
                    next_attempt_at=now + timedelta(minutes=1),
                )
            )
        assert (await monitor.database_checks(db_sessionmaker, settings, now))[
            "notifications"
        ] is False
        async with db_sessionmaker.begin() as s:
            await s.execute(
                update(TelegramOrderNotification).values(sent_at=now, next_attempt_at=None)
            )
        assert (await monitor.database_checks(db_sessionmaker, settings, now))[
            "notifications"
        ] is True

    asyncio.run(verify())


async def test_first_error_is_not_lost_on_telegram_outage(tmp_path):
    path = tmp_path / "alerts.json"
    messages = []

    async def fail(text):
        raise OSError("down")

    async def send(text):
        messages.append(text)

    with pytest.raises(OSError):
        await monitor.Alerts(path).observe({"import": False, "failed_id": 12}, fail)
    await monitor.Alerts(path).observe({"import": True, "failed_id": 12}, send)
    await monitor.Alerts(path).observe({"import": True, "failed_id": 12}, send)
    assert len(messages) == 1


def test_disabled_report_is_not_an_incident_even_after_restart(tmp_path):
    from scripts.monitor_services import parse_units

    units = []
    for job in ("backup", "offer-cleanup", "tbank-reconcile"):
        units.extend(
            (
                f"Id=das-auto-parts-{job}.timer\nActiveState=active",
                f"Id=das-auto-parts-{job}.service\nResult=success\nExecMainExitTimestamp=@900",
            )
        )
    checks = parse_units("\n\n".join(units), now=1000, watch_price=False)
    assert checks == {"backup": True, "offer-cleanup": True, "tbank-reconcile": True}
    state = tmp_path / "alerts.json"
    state.write_text(json.dumps({"open": ["daily-report", "import"], "failed_id": 7}))
    assert monitor.Alerts(state).open == {"import"}
