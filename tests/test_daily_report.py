"""Дневные показатели, календарь и однократная отправка через поддельный Telegram."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.models import Order, OrderItem, Payment, ReturnLine, ReturnRequest
from app.services.telegram_notifications import DeliveryError
from crm.models import CashEntry, OrderMeta, ReturnCredit
from scripts import daily_report
from tests import test_cart_flow as fixtures
from tests import test_telegram_notifications as tg

db_sessionmaker = fixtures.db_sessionmaker
settings = tg.settings
DAY = date(2026, 11, 2)
START = datetime(2026, 11, 1, 21, tzinfo=UTC)
END = START + timedelta(days=1)
DUE = END + timedelta(hours=9)


def order(i, total, status="new", when=START, *, demo=False, qty=1, cost=0):
    return Order(
        id=i,
        customer_id=1,
        number=f"PRIVATE-{i}",
        status=status,
        total=total,
        phone="PRIVATE-phone",
        address="PRIVATE-address",
        tbank_demo=demo,
        created_at=when,
        items=[
            OrderItem(
                id=i,
                provider="crm",
                code="PRIVATE-code",
                brand="TEST",
                price=total // qty,
                qty=qty,
                supplier_price=cost,
            )
        ],
    )


def credit(session, i, order_id, amount, cost, when, reversal_of=None):
    if not reversal_of:
        session.add(
            ReturnRequest(
                id=i,
                order_id=order_id,
                customer_id=1,
                request_key=f"{i:032d}",
                reason="PRIVATE",
                status="approved",
                lines=[ReturnLine(id=i, order_item_id=order_id, qty=1)],
            )
        )
    session.add(
        ReturnCredit(
            id=i,
            return_line_id=reversal_of or i,
            qty=-1 if reversal_of else 1,
            price=amount,
            cost=cost,
            actor_id=1,
            created_at=when,
            reversal_of=reversal_of,
        )
    )


def payment(session, i, order_id, amount, when, *, settlement=True):
    session.add(
        CashEntry(
            kind="income" if amount > 0 else "expense",
            account_id=1,
            amount=abs(amount),
            article="PRIVATE",
            reference=str(i),
            order_id=order_id,
            customer_id=1,
            payment_id=i if settlement else None,
            created_at=when,
        )
    )
    if settlement:
        session.add(Payment(id=i, customer_id=1, amount=amount, reference=str(i), created_at=when))


async def test_daily_moscow_limits_unpaid_and_signed_partial_profit(db_sessionmaker):
    before = START - timedelta(seconds=1)
    async with db_sessionmaker.begin() as s:
        s.add_all(
            [
                order(1, 200, "shipped", qty=2, cost=40),
                order(2, 40),
                order(3, 30, "done", END - timedelta(seconds=1)),
                order(4, 400, "cancelled"),
                order(5, 500, "draft"),
                order(6, 600, "done", demo=True),
                order(7, 20, "done", before, cost=5),
                order(8, 800, "done", END),
                order(9, 70, "done", before, cost=35),
                OrderMeta(order_id=9, start=before, end=START, completed_at=START),
            ]
        )
        payment(s, 1, 1, 50, START)
        payment(s, 2, 1, -10, START)
        payment(s, 3, 1, 60, END)
        payment(s, 4, 2, 40, START)
        payment(s, 5, None, 1000, START)
        payment(s, 6, 3, 30, START, settlement=False)
        credit(s, 1, 1, 100, 40, START)
        credit(s, 2, 7, 20, 5, before)
        credit(s, 3, 7, 20, 5, START, reversal_of=2)
        credit(s, 4, 3, 30, 0, END)
        credit(s, 5, 6, 600, 0, START)

    async with db_sessionmaker() as s:
        message = await daily_report.daily_message(s, DAY)
    assert "02.11.2026 (МСК)" in message
    assert "Новых заказов — 3" in message
    assert "Осталось к оплате по новым заказам — 2 на 90,00 ₽" in message
    assert "Реализация за вычетом возвратов — 220,00 ₽" in message
    assert "Возвраты — 1 шт. на 100,00 ₽" in message
    assert "Сторно возвратов — 1 шт. на 20,00 ₽" in message
    assert "Себестоимость по известным позициям — 80,00 ₽" in message
    assert "Валовая прибыль по известным позициям — 110,00 ₽" in message
    assert "Без закупочной цены — 1 стр. на 30,00 ₽" in message
    assert "PRIVATE" not in message and "Юрий" not in message and "Тест" not in message


async def test_daily_unknown_cost_distinct_from_empty_day(db_sessionmaker):
    async with db_sessionmaker.begin() as s:
        s.add(order(1, 100, "shipped"))
        credit(s, 1, 1, 100, 0, END)
    async with db_sessionmaker() as s:
        for day, amount in [(DAY, "100,00"), (DAY + timedelta(days=1), "-100,00")]:
            message = await daily_report.daily_message(s, day)
            assert "Себестоимость — нет данных" in message
            assert "Валовая прибыль — нет данных" in message
            assert f"Без закупочной цены — 1 стр. на {amount} ₽" in message
        empty = await daily_report.daily_message(s, DAY - timedelta(days=1))
        assert "Себестоимость — 0,00 ₽" in empty and "Валовая прибыль — 0,00 ₽" in empty
        assert "Без закупочной цены" not in empty


async def test_only_confirmed_delivery_marks_date_and_checks_private_group(
    db_sessionmaker, settings, tmp_path
):
    calls = []
    private = False

    def fake(request):
        method = request.url.path.rsplit("/", 1)[-1]
        data = json.loads(request.content)
        assert data["chat_id"] == settings.telegram_chat_id
        calls.append(method)
        if method == "getChat":
            if private:
                return tg.group_response()
            return httpx.Response(200, json={"ok": True, "result": {"type": "channel"}})
        assert method == "sendMessage"
        assert data["link_preview_options"]["is_disabled"]
        assert "02.11.2026 (МСК)" in data["text"] or "03.11.2026 (МСК)" in data["text"]
        if calls.count(method) == 1:
            return httpx.Response(503, json={"ok": False})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.MockTransport(fake) as transport:

        async def send(now):
            return await daily_report.send_report(
                db_sessionmaker, transport, settings, tmp_path, now
            )

        assert not await send(DUE - timedelta(seconds=1)) and not calls
        with pytest.raises(DeliveryError):
            await send(DUE)
        assert calls == ["getChat"]
        private = True
        with pytest.raises(DeliveryError):
            await send(DUE)
        assert await send(DUE)
        assert not await send(DUE + timedelta(minutes=15))
        assert await send(DUE + timedelta(days=1))
        assert not await send(DUE)
    assert calls.count("getChat") == 4 and calls.count("sendMessage") == 3


async def test_concurrent_daily_runs_send_once(db_sessionmaker, settings, tmp_path):
    sent = []

    async def fake(request):
        if request.url.path.endswith("/getChat"):
            return tg.group_response()
        await asyncio.sleep(0)
        sent.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.MockTransport(fake) as transport:
        args = db_sessionmaker, transport, settings, tmp_path, DUE
        results = await asyncio.gather(
            daily_report.send_report(*args), daily_report.send_report(*args)
        )
    assert sorted(results) == [False, True] and len(sent) == 1


async def test_morning_order_edits_do_not_claim_a_midnight_snapshot(db_sessionmaker):
    async with db_sessionmaker.begin() as s:
        s.add_all([order(1, 100), order(2, 200)])
        payment(s, 1, 1, 100, END)
    async with db_sessionmaker.begin() as s:
        (await s.get(Order, 1)).total = 200
        (await s.get(OrderItem, 1)).qty = 2
        (await s.get(Order, 2)).status = "cancelled"
    async with db_sessionmaker() as s:
        message = await daily_report.daily_message(s, DAY)
    assert "Новых заказов — 1" in message
    assert "Осталось к оплате по новым заказам — 1 на 200,00 ₽" in message
    assert "по текущему составу и статусам, с оплатами и возвратами до конца дня" in message.lower()
    assert "на конец дня" not in message


@pytest.mark.parametrize("failure", ["disk", "timeout", "malformed", "bad-result", "bad-reply"])
async def test_uncertain_delivery_blocks_all_automatic_retries(
    db_sessionmaker, settings, tmp_path, monkeypatch, failure
):
    accepted = []

    def fake(request):
        if request.url.path.endswith("/getChat"):
            return tg.group_response()
        accepted.append(1)
        if failure == "timeout":
            raise httpx.ReadTimeout("Lost response")
        if failure == "malformed":
            return httpx.Response(502, text="gateway timeout")
        if failure == "bad-result":
            return httpx.Response(200, json={"ok": True, "result": {}})
        if failure == "bad-reply":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    if failure == "disk":
        touch = Path.touch

        def fail_touch(path, *args, **kwargs):
            if path.suffix == ".sent":
                raise OSError("disk full")
            return touch(path, *args, **kwargs)

        def fail_replace(path, target):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "touch", fail_touch)
        monkeypatch.setattr(Path, "replace", fail_replace)

    async with httpx.MockTransport(fake) as transport:
        for minute in (0, 15, 30):
            with pytest.raises((OSError, DeliveryError)):
                await daily_report.send_report(
                    db_sessionmaker, transport, settings, tmp_path, DUE + timedelta(minutes=minute)
                )
    assert len(accepted) == 1
    assert (tmp_path / f"{DAY}.sending").exists() and not (tmp_path / f"{DAY}.sent").exists()


@pytest.mark.parametrize("failure", ["getChat", "connect", "rejected"])
async def test_retry_after_preflight_network_failure_and_explicit_rejection(
    db_sessionmaker, settings, tmp_path, failure
):
    ready = False

    def fake(request):
        if request.url.path.endswith("/getChat"):
            if not ready and failure == "getChat":
                raise httpx.ReadTimeout("No response from getChat")
            return tg.group_response()
        if not ready:
            if failure == "connect":
                raise httpx.ConnectError("No connection")
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 15}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.MockTransport(fake) as transport:
        args = db_sessionmaker, transport, settings, tmp_path
        with pytest.raises(DeliveryError):
            await daily_report.send_report(*args, DUE)
        assert not (tmp_path / f"{DAY}.sending").exists()
        ready = True
        assert await daily_report.send_report(*args, DUE + timedelta(minutes=15))
        assert not await daily_report.send_report(*args, DUE + timedelta(minutes=30))
    assert (tmp_path / f"{DAY}.sent").exists() and not (tmp_path / f"{DAY}.sending").exists()


async def test_state_write_failure_prevents_sending(
    db_sessionmaker, settings, tmp_path, monkeypatch
):
    sends = []

    def fake(request):
        if request.url.path.endswith("/getChat"):
            return tg.group_response()
        sends.append(1)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    def no_space(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "touch", no_space)
    async with httpx.MockTransport(fake) as transport:
        with pytest.raises(OSError):
            await daily_report.send_report(db_sessionmaker, transport, settings, tmp_path, DUE)
    assert not sends
