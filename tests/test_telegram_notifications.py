"""Оформление заказа и доставка уведомления через поддельный Telegram."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import IntegrityError

from app.config import Settings, get_settings
from app.models import Order, OrderItem, PriceOffer, TelegramOrderNotification
from app.services import telegram_notifications as telegram
from tests import test_acquiring_flow as bank
from tests import test_cart_flow as shop
from tests.helpers import shop_post

checkout_provider = shop.checkout_provider
client = shop.client
demo_bank = bank.demo_bank
db_sessionmaker = shop.db_sessionmaker


def test_new_checkout_queues_exactly_one_notification(client, db_sessionmaker, monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_order_notifications_enabled", True)
    shop.prepare_checkout(client, qty=2)
    response = shop_post(client, "/checkout", data=shop.CHECKOUT_FORM, follow_redirects=False)
    assert response.headers["location"] == "/orders/1?created=1"
    assert (
        shop_post(client, "/checkout", data=shop.CHECKOUT_FORM, follow_redirects=False).headers[
            "location"
        ]
        == "/cart"
    )

    async def snapshot():
        async with db_sessionmaker() as session:
            return (await session.scalars(select(TelegramOrderNotification))).one()

    row = asyncio.run(snapshot())
    assert (row.order_id, row.number, row.total, row.quantity, row.attempts) == (
        1,
        "DAP-10001",
        Decimal("4685.98"),
        2,
        0,
    )


def test_checkout_rollback_keeps_cart_and_drops_notification(client, db_sessionmaker, monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_order_notifications_enabled", True)
    shop.prepare_checkout(client)

    # Имитируем ошибку после записи уведомления до фиксации транзакции.
    def abort(*_):
        raise IntegrityError("synthetic failure", {}, Exception())

    event.listen(TelegramOrderNotification, "after_insert", abort)
    try:
        with pytest.raises(IntegrityError):
            shop_post(client, "/checkout", data=shop.CHECKOUT_FORM)
    finally:
        event.remove(TelegramOrderNotification, "after_insert", abort)
    assert client.get("/api/v1/cart/count").json()["count"] == 2
    assert shop.order_count(db_sessionmaker) == 0
    assert asyncio.run(notification_count(db_sessionmaker)) == 0


async def notification_count(factory):
    async with factory() as session:
        return await session.scalar(select(func.count(TelegramOrderNotification.order_id)))


def test_disabled_then_demo_and_price_review_have_no_notifications(
    client, db_sessionmaker, demo_bank, checkout_provider, monkeypatch
):
    shop.prepare_checkout(client)
    assert (
        shop_post(client, "/checkout", data=shop.CHECKOUT_FORM, follow_redirects=False).status_code
        == 303
    )
    monkeypatch.setattr(get_settings(), "telegram_order_notifications_enabled", True)
    shop.add(client)
    assert bank.demo_checkout(client).headers["location"].startswith("https://pay.tbank.ru/")
    shop.add(client)
    checkout_provider.offers[0].amount = 0
    assert shop_post(client, "/checkout", data=shop.CHECKOUT_FORM).status_code == 409
    assert shop.order_count(db_sessionmaker) == 2
    assert asyncio.run(notification_count(db_sessionmaker)) == 0


CONFIG = {
    "telegram_order_notifications_enabled": True,
    "telegram_bot_token": "123:test-fixture",
    "telegram_chat_id": "-100123",
    "telegram_public_origin": "https://shop.example.com/",
}


@pytest.mark.parametrize(
    "changes",
    [
        {"telegram_chat_id": ""},
        {"telegram_chat_id": "27"},
        {"telegram_chat_id": "@private"},
        {"telegram_chat_id": "-1001,-1002"},
        {"telegram_bot_token": ""},
        {"telegram_bot_token": "123:secret/example"},
        {"telegram_public_origin": "https://shop.example.com/path"},
        {"telegram_public_origin": "http://shop.example.com"},
        {"telegram_public_origin": "https://user@shop.example.com"},
    ],
)
def test_configuration_rejects_unusable_or_unsafe_target(changes):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **(CONFIG | changes))
    assert not Settings(_env_file=None).telegram_order_notifications_enabled


@pytest.fixture
def settings():
    return Settings(_env_file=None, **CONFIG)


async def seed_event(factory, items=None):
    if items is None:
        items = [
            OrderItem(
                provider="private-provider",
                supplier_price=20,
                brand="MANN-FILTER",
                code="HU-7",
                name="Фильтр\nмасляный 🔧",
                price=Decimal("35.55"),
                qty=2,
            ),
            OrderItem(
                provider="private-provider",
                supplier_price=10,
                brand="ACME",
                code="A-2",
                name=None,
                price=Decimal("43.90"),
                qty=1,
            ),
        ]
    total = sum(item.total for item in items)
    quantity = sum(item.qty for item in items)
    async with factory.begin() as session:
        session.add(
            Order(
                id=7,
                number="DAP-10007",
                customer_id=1,
                total=total,
                address="Приватный адрес",
                items=items,
            )
        )
        await session.flush()
        session.add(
            TelegramOrderNotification(
                order_id=7, number="DAP-10007", total=total, quantity=quantity
            )
        )


async def read_event(factory):
    async with factory() as session:
        return await session.get(TelegramOrderNotification, 7)


async def due_now(factory):
    async with factory.begin() as session:
        await session.execute(
            update(TelegramOrderNotification).values(
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)
            )
        )


def group_response():
    return httpx.Response(200, json={"ok": True, "result": {"type": "supergroup", "id": -100123}})


def test_checkout_notification_uses_only_its_saved_items(
    client, db_sessionmaker, settings, monkeypatch
):
    monkeypatch.setattr(get_settings(), "telegram_order_notifications_enabled", True)
    shop.prepare_checkout(client, qty=2)
    response = shop_post(client, "/checkout", data=shop.CHECKOUT_FORM, follow_redirects=False)
    assert response.headers["location"] == "/orders/1?created=1"
    texts = []

    def fake_send(request):
        if request.url.path.endswith("/getChat"):
            return group_response()
        texts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 8}})

    async def deliver():
        await seed_event(db_sessionmaker)  # Другой заказ в той же БД.
        async with db_sessionmaker.begin() as session:
            await session.execute(update(PriceOffer).values(name="Новое название", price=1))
        await telegram.deliver_next(db_sessionmaker, httpx.MockTransport(fake_send), settings)

    asyncio.run(deliver())
    assert texts == [
        (
            "Новый заказ DAP-10001\nСумма: 4 685,98 ₽\n\n"
            "1. TOYOTA 0446533471 — Колодки\n   2 шт. × 2 342,99 ₽ = 4 685,98 ₽\n\n"
            "https://shop.example.com/crm/orders/1"
        )
    ]


async def test_claim_excludes_concurrent_and_completed_sends(db_sessionmaker, settings):
    await seed_event(db_sessionmaker)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def fake_send(request):
        if request.url.path.endswith("/getChat"):
            return group_response()
        calls.append(request)
        started.set()
        await release.wait()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 234}})

    transport = httpx.MockTransport(fake_send)
    runner = asyncio.create_task(telegram.deliver_next(db_sessionmaker, transport, settings))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await telegram.deliver_next(db_sessionmaker, transport, settings)
    finally:
        release.set()
        await runner
    await telegram.deliver_next(db_sessionmaker, transport, settings)
    assert len(calls) == 1
    request = calls[0]
    assert (
        request.method == "POST"
        and str(request.url) == "https://api.telegram.org/bot123:test-fixture/sendMessage"
    )
    header = "Новый заказ DAP-10007\nСумма: 115,00 ₽"
    crm_link = "https://shop.example.com/crm/orders/7"
    listing = (
        "1. MANN-FILTER HU-7 — Фильтр масляный 🔧\n   2 шт. × 35,55 ₽ = 71,10 ₽\n"
        "2. ACME A-2 — Без названия\n   1 шт. × 43,90 ₽ = 43,90 ₽"
    )
    assert json.loads(request.content) == {
        "chat_id": "-100123",
        "text": f"{header}\n\n{listing}\n\n{crm_link}",
        "entities": [
            {
                "type": "pre",
                "offset": len(header) + 2,
                "length": len(listing.encode("utf-16-le")) // 2,
            }
        ],
        "link_preview_options": {"is_disabled": True},
    }
    row = await read_event(db_sessionmaker)
    assert row.sent_at and row.next_attempt_at is None and row.attempts == 1


@pytest.mark.parametrize(
    ("length", "expected_method"), [(4096, "sendMessage"), (4097, "sendDocument")]
)
def test_message_limit_counts_characters_and_entities_count_utf16(
    settings, length, expected_method
):
    event = TelegramOrderNotification(order_id=7, number="DAP-10007", total=20, quantity=20)
    items = [
        OrderItem(brand="ACME", code=str(n), name="🔧", qty=1, price=Decimal("1.00"))
        for n in range(20)
    ]
    header, listing, link = telegram.format_order_notification(
        event, items, settings.telegram_public_origin
    )
    base_length = len(f"{header}\n\n{listing}\n\n{link}")
    padding, remainder = divmod(length - base_length, len(items))
    for index, item in enumerate(items):
        item.name += "🔧" * (padding + (index < remainder))

    method, body = telegram._order_request(settings, event, items)
    assert method == expected_method
    if method == "sendMessage":
        message = body["json"]
        assert len(message["text"]) == length
        encoded = message["text"].encode("utf-16-le")
        (entity,) = message["entities"]
        start, stop = entity["offset"], entity["offset"] + entity["length"]
        assert encoded[: start * 2].decode("utf-16-le") == header + "\n\n"
        assert encoded[stop * 2 :].decode("utf-16-le") == "\n\n" + link
    else:
        assert len(body["files"]["document"][1].decode()) == length


async def test_long_order_retries_one_complete_utf8_document(db_sessionmaker, settings):
    items = [
        OrderItem(
            provider="private-provider",
            supplier_price=2,
            brand="ACME",
            code=f"A-{n:02d}",
            name="Фильтр " + "🔧" * 180,
            price=Decimal("9.99"),
            qty=3,
        )
        for n in range(20)
    ]
    await seed_event(db_sessionmaker, items)
    documents = []

    def fake_send(request):
        if request.url.path.endswith("/getChat"):
            return group_response()
        assert request.url.path.endswith("/sendDocument")
        mime = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode() + request.content
        )
        parts = {
            part.get_param("name", header="Content-Disposition"): part for part in mime.iter_parts()
        }
        assert parts["chat_id"].get_content() == "-100123"
        assert parts["document"].get_filename() == "DAP-10007.txt"
        assert parts["document"].get_content_type() == "text/plain"
        documents.append(
            (
                parts["caption"].get_payload(decode=True).decode(),
                parts["document"].get_payload(decode=True).decode(),
            )
        )
        if len(documents) == 1:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 35}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 15}})

    transport = httpx.MockTransport(fake_send)
    assert await telegram.deliver_next(db_sessionmaker, transport, settings) == 35
    assert (await read_event(db_sessionmaker)).sent_at is None
    await due_now(db_sessionmaker)
    await telegram.deliver_next(db_sessionmaker, transport, settings)
    assert len(documents) == 2 and documents[0] == documents[1]
    caption, document = documents[1]
    header = "Новый заказ DAP-10007\nСумма: 599,40 ₽"
    crm_link = "https://shop.example.com/crm/orders/7"
    assert caption == header + "\n\n" + crm_link
    expected_lines = [
        f"{n + 1}. ACME A-{n:02d} — Фильтр {'🔧' * 180}\n   3 шт. × 9,99 ₽ = 29,97 ₽"
        for n in range(20)
    ]
    assert document == "\n\n".join((header, "\n".join(expected_lines), crm_link))
    assert len(document) > 4096
    row = await read_event(db_sessionmaker)
    assert row.sent_at and row.attempts == 2 and row.next_attempt_at is None


@pytest.mark.parametrize("failure", ["timeout", "malformed", "rate-limit", "rejected", "redirect"])
async def test_delivery_failure_retries_and_keeps_secrets_out_of_logs(
    db_sessionmaker, settings, caplog, failure
):
    await seed_event(db_sessionmaker)
    calls = 0

    def fake_send(request):
        nonlocal calls
        if request.url.path.endswith("/getChat"):
            return group_response()
        calls += 1
        if calls > 1:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
        if failure == "timeout":
            raise httpx.ReadTimeout(str(request.url))
        if failure == "malformed":
            return httpx.Response(200, content=b"secret body")
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})
        if failure == "rate-limit":
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 35}})
        return httpx.Response(200, json={"ok": False, "description": "secret body"})

    caplog.set_level("DEBUG")
    transport = httpx.MockTransport(fake_send)
    before = datetime.now(UTC).replace(tzinfo=None)
    pause = await telegram.deliver_next(db_sessionmaker, transport, settings)
    row = await read_event(db_sessionmaker)
    delay = 35 if failure == "rate-limit" else 15
    assert row.sent_at is None and row.attempts == 1
    assert (row.next_attempt_at - before).total_seconds() >= delay
    assert pause == (35 if failure == "rate-limit" else telegram.POLL_SECONDS)
    await telegram.deliver_next(db_sessionmaker, transport, settings)
    assert calls == 1
    await due_now(db_sessionmaker)
    await telegram.deliver_next(db_sessionmaker, transport, settings)
    row = await read_event(db_sessionmaker)
    assert row.sent_at and row.attempts == 2 and calls == 2
    for private in ("test-fixture", "secret body", settings.telegram_chat_id):
        assert private not in caplog.text


async def test_crashed_worker_releases_claim_after_lease(db_sessionmaker, settings):
    await seed_event(db_sessionmaker)
    abandoned = await telegram._claim(db_sessionmaker)
    assert abandoned[0].attempts == 1 and await telegram._claim(db_sessionmaker) is None
    await due_now(db_sessionmaker)
    await telegram.deliver_next(
        db_sessionmaker,
        httpx.MockTransport(
            lambda request: (
                group_response()
                if request.url.path.endswith("/getChat")
                else httpx.Response(200, json={"ok": True, "result": {"message_id": 3}})
            )
        ),
        settings,
    )
    row = await read_event(db_sessionmaker)
    assert row.sent_at and row.attempts == 2


def test_migration_skips_existing_orders_and_preserves_pending_on_downgrade():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    revision = ScriptDirectory("alembic").get_revision("f02b30tg0101").module
    with create_engine("sqlite://").begin() as connection:
        connection.execute(text("CREATE TABLE orders (id integer primary key)"))
        connection.execute(text("INSERT INTO orders VALUES (1)"))
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
            assert connection.scalar(text("SELECT count(*) FROM telegram_order_notifications")) == 0
            connection.execute(
                text("""
                INSERT INTO telegram_order_notifications(order_id, number, total, quantity)
                VALUES (1, 'DAP-10001', 12.34, 1)
            """)
            )
            with pytest.raises(RuntimeError, match="неотправленные"):
                revision.downgrade()
            connection.execute(
                text(
                    "UPDATE telegram_order_notifications SET sent_at=CURRENT_TIMESTAMP, next_attempt_at=NULL"
                )
            )
            revision.downgrade()
            assert "telegram_order_notifications" not in inspect(connection).get_table_names()


@pytest.mark.parametrize(
    "chat",
    [
        {"id": -100123, "type": "channel"},
        {"id": -100123, "type": "supergroup", "username": "visible"},
        {"id": -100123, "type": "supergroup", "active_usernames": ["visible"]},
        {"id": -20, "type": "group"},
        {"id": 20, "type": "private"},
    ],
)
async def test_no_order_data_sent_to_wrong_or_public_chat(db_sessionmaker, settings, chat):
    await seed_event(db_sessionmaker)
    requests = []

    def fake(request):
        requests.append((request.url.path.rsplit("/", 1)[1], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": chat})

    await telegram.deliver_next(db_sessionmaker, httpx.MockTransport(fake), settings)
    assert requests == [("getChat", {"chat_id": settings.telegram_chat_id})]
    row = await read_event(db_sessionmaker)
    assert row.sent_at is None and row.next_attempt_at is not None


async def test_sensitive_redirect_headers_stay_out_of_httpcore_trace(
    db_sessionmaker, settings, caplog, monkeypatch
):
    import httpcore

    await seed_event(db_sessionmaker)
    raw = (
        b"HTTP/1.1 307 Temporary Redirect\r\n"
        b"Location: https://api.telegram.org/bot123:test-fixture/sendMessage/\r\n"
        b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
    )
    caplog.set_level("DEBUG")
    async with httpx.AsyncHTTPTransport() as transport:
        monkeypatch.setattr(transport._pool, "_network_backend", httpcore.AsyncMockBackend([raw]))
        await telegram.deliver_next(db_sessionmaker, transport, settings)
    assert "test-fixture" not in caplog.text
    assert (await read_event(db_sessionmaker)).sent_at is None
