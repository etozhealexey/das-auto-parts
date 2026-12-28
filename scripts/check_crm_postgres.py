"""Opt-in isolated PostgreSQL migration/concurrency check. Never runs against production."""

import asyncio
import json
import os
import re
import secrets
import uuid

os.environ["SUPPLIER_ORDERS_ENABLED"] = "false"
os.environ["PRICE_PROVIDER"] = "demo"
os.environ["V01_ENABLED"] = "false"
os.environ["PRICE_LIST_URL"] = ""
os.environ["APP_ENV"] = "local"
os.environ["ALLOWED_HOSTS"] = '["*"]'

import httpx
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.requests import Request

from alembic import command
from app.db import get_session
from app.main import app as shop
from app.models import Customer, Order, OrderItem, Payment, ReturnLine, ReturnRequest
from app.services.auth import hash_password
from crm import web_directory, web_orders
from crm.main import app as crm
from crm.models import (
    CashAccount,
    CashEntry,
    OrderLineMeta,
    ReturnCredit,
    Stock,
    StockMovement,
    Warehouse,
)


async def check_form_snapshots(factory, order_id, customer_id):
    # Вызывается с тестовой фабрикой, внутри временной схемы check_crm_postgres.
    for model, row_id, detail, section in [
        (Order, order_id, web_orders.detail, "orders"),
        (Customer, customer_id, web_directory.customer_detail, "customers"),
    ]:
        path = f"/crm/{section}/{row_id}"
        request = Request(
            {"type": "http", "path": path, "query_string": b"", "headers": [], "session": {}}
        )
        async with factory() as reader, factory() as writer:
            select_row = select(model).where(model.id == row_id)
            manager = await reader.get(Customer, 1)
            response = await detail(row_id, request, manager, reader)
            assert response.status_code == 200
            assert b'name="version"' in response.body
            # Второй менеджер может читать карточку, пока первый читает её дочерние строки.
            assert await writer.scalar(select_row.with_for_update(read=True, nowait=True))
            try:
                await writer.scalar(select_row.with_for_update(nowait=True))
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "55P03":
                    raise
            else:
                raise AssertionError(
                    f"Пока собирается {path}, другой менеджер может изменить поля и версию"
                )
            await writer.rollback()
            await reader.rollback()
            assert await writer.scalar(select_row.with_for_update(nowait=True))


async def race_for_last_unit(factory, *requests):
    # Обе транзакции должны дойти до блокировки склада. В том числе после того,
    # как при смене источника обе получили KEY SHARE на склад через внешний ключ.
    waiters = text("""
        SELECT count(DISTINCT blocked.pid)
        FROM pg_locks blocked JOIN pg_locks warehouses USING (pid)
        WHERE NOT blocked.granted AND warehouses.relation = 'crm_warehouses'::regclass
    """)
    async with factory() as holder:
        await holder.scalar(
            select(Warehouse.id).where(Warehouse.id == 1).with_for_update(key_share=True)
        )
        pending = asyncio.gather(*requests)
        try:
            async with asyncio.timeout(10):
                while not pending.done() and await holder.scalar(waiters) < 2:
                    await asyncio.sleep(0.01)
        finally:
            await holder.rollback()
            responses = await pending
    codes = [response.status_code for response in responses]
    assert sorted(codes) == [303, 409], codes
    return codes


async def main():
    configured = os.environ.get("CRM_TEST_DATABASE_URL")
    if not configured:
        raise SystemExit("Set CRM_TEST_DATABASE_URL to an isolated local PostgreSQL instance")
    url = make_url(configured)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("localhost", "127.0.0.1", "::1")
        or {"host", "hostaddr", "service"}.intersection(url.query)
    ):
        raise SystemExit("Only local PostgreSQL is allowed")
    schema = "crm_check_" + uuid.uuid4().hex[:12]
    engine = create_async_engine(
        url, poolclass=NullPool, connect_args={"server_settings": {"search_path": schema}}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    config = Config("alembic.ini")
    report = {}
    schema_created = False
    clients = []

    async def migrate(action, revision):
        # The autocommit block for the concurrent index needs a connection it owns.
        async with engine.connect() as conn:

            def run(sync_conn):
                config.attributes["connection"] = sync_conn
                action(config, revision)

            await conn.run_sync(run)

    async def override():
        async with factory() as session:
            yield session

    shop.dependency_overrides[get_session] = override
    crm.dependency_overrides[get_session] = override

    async def client(email):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=shop), base_url="http://testserver"
        ) as login:
            page = await login.get("/login")
            token = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
            r = await login.post(
                "/login",
                data={"email": email, "password": "Local-CRM-check-2026", "csrf": token},
            )
            assert r.status_code == 303, r.text
            c = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=crm),
                base_url="http://testserver",
                cookies=login.cookies,
            )
        clients.append(c)
        r = await c.get("/crm/settings")
        csrf = re.search(r'name="csrf" value="([^"]+)"', r.text)[1]
        return c, csrf

    async def post(pair, path, data, key=None):
        c, csrf = pair
        return await c.post(
            path, data={"csrf": csrf, "request_key": key or secrets.token_hex(16), **data}
        )

    async def order(pair, customer_id=3, qty=2, warehouse_id="1"):
        r = await post(
            pair,
            "/crm/orders/new",
            {
                "customer_id": str(customer_id),
                "start": "2026-11-26T09:00",
                "end": "2026-11-26T18:00",
            },
        )
        assert r.status_code == 303, r.text
        oid = int(r.headers["location"].rsplit("/", 1)[1])
        r = await post(
            pair,
            f"/crm/orders/{oid}/lines",
            {
                "version": "1",
                "code": "PG-1",
                "name": "Тестовая деталь",
                "qty": str(qty),
                "price": "20.00",
                "cost": "10",
                "warehouse_id": warehouse_id,
            },
        )
        assert r.status_code == 303, r.text
        return oid

    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA " + schema))
            schema_created = True
        previous = "c83a41e9f7b2"
        await migrate(command.upgrade, previous)
        # Insert using the previous schema, before the current ORM's columns exist.
        password = hash_password("Local-CRM-check-2026")
        async with engine.begin() as conn:
            for name, email, role in [
                ("Manager One", "m1@example.test", True),
                ("Manager Two", "m2@example.test", True),
                ("Legacy customer", "buyer@example.test", False),
            ]:
                await conn.execute(
                    text(
                        "INSERT INTO customers (name, initials, email, is_manager, password_hash) "
                        "VALUES (:name, 'QA', :email, :role, :password)"
                    ),
                    {"name": name, "email": email, "role": role, "password": password},
                )
            await conn.execute(
                text(
                    "INSERT INTO orders (customer_id, number, status, total, delivery_method, "
                    "supplier_status) VALUES (3, 'LEGACY-KEEP', 'new', 123, 'pickup', 'disabled')"
                )
            )
        await migrate(command.upgrade, "head")
        await migrate(command.downgrade, previous)
        await migrate(command.upgrade, "head")
        async with factory() as s:
            old = await s.scalar(select(Order).where(Order.number == "LEGACY-KEEP"))
            assert old.total == 123 and old.delivery_method == "pickup"
            assert not (await s.get(Customer, 3)).is_manager
        report["migration_roundtrip_and_legacy_preservation"] = True

        async def register():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=shop), base_url="http://testserver"
            ) as browser:
                page = await browser.get("/register")
                csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
                return await browser.post(
                    "/register",
                    data={
                        "csrf": csrf,
                        "company": "PG duplicate",
                        "email": "pg-register@example.test",
                        "contact_name": "Тест",
                        "phone": "+79000000001",
                        "password": "Local-test-password",
                        "password2": "Local-test-password",
                    },
                )

        registrations = await asyncio.gather(register(), register())
        assert sorted(r.status_code for r in registrations) == [303, 400]
        async with factory() as s:
            count = await s.scalar(
                select(func.count(Customer.id)).where(Customer.email == "pg-register@example.test")
            )
            assert count == 1
        report["concurrent_registration_one_customer"] = True
        a, b = await client("m1@example.test"), await client("m2@example.test")
        oa, ob = await order(a), await order(b)
        r = await post(
            a,
            "/crm/stock",
            {
                "kind": "receipt",
                "warehouse_id": "1",
                "party_id": "3",
                "reference": "Receipt-PG",
                "product_id": "1",
                "qty": "3",
                "cost": "10",
            },
        )
        assert r.status_code == 303, r.text
        payload = {
            "version": "2",
            "status": "done",
            "start": "2026-11-26T09:00",
            "end": "2026-11-26T18:00",
        }
        results = await asyncio.gather(
            post(a, f"/crm/orders/{oa}", payload), post(b, f"/crm/orders/{ob}", payload)
        )
        assert sorted(r.status_code for r in results) == [303, 409], [r.text for r in results]
        async with factory() as s:
            stock = await s.get(Stock, (1, 1))
            assert stock.qty == 1 and stock.value == 10
            assert await s.scalar(select(func.count(StockMovement.id))) == 2
        report["concurrent_shipping_no_oversell"] = [r.status_code for r in results]
        payment = {
            "amount": "100",
            "account_id": "1",
            "reference": "Concurrent-1",
            "article": "Оплата",
        }
        key = secrets.token_hex(16)
        results = await asyncio.gather(
            post(a, "/crm/customers/3/payments", payment, key),
            post(a, "/crm/customers/3/payments", payment, key),
        )
        assert [r.status_code for r in results] == [303, 303], [r.text for r in results]
        async with factory() as s:
            assert await s.scalar(select(func.count(Payment.id))) == 1
            assert (await s.get(CashAccount, 1)).balance == 100
        report["concurrent_payment_replay_single_entry"] = True
        expense = {
            "kind": "expense",
            "account_id": "1",
            "amount": "80",
            "article": "Расход",
            "reference": "Expense-PG",
        }
        results = await asyncio.gather(
            post(a, "/crm/money", expense), post(b, "/crm/money", expense)
        )
        assert sorted(r.status_code for r in results) == [303, 409], [r.text for r in results]
        async with factory() as s:
            assert (await s.get(CashAccount, 1)).balance == 20
            assert await s.scalar(select(func.count(CashEntry.id))) == 2
        report["concurrent_cash_no_negative_balance"] = True

        # Two different managers act on the same approved return or supplier receipt.
        # Both have the same initial document version and independent operation keys.
        async with factory.begin() as s:
            item = await s.scalar(
                select(OrderItem).join(Order).where(Order.id.in_([oa, ob]), Order.status == "done")
            )
            request = ReturnRequest(
                order_id=item.order_id,
                customer_id=3,
                reason="Тест приёмки",
                status="approved",
                request_key=secrets.token_hex(16),
            )
            s.add(request)
            await s.flush()
            line = ReturnLine(return_id=request.id, order_item_id=item.id, qty=1)
            s.add(line)
            await s.flush()
            receive_path = f"/crm/returns/{request.id}/receive"
            receive_data = {f"qty_{line.id}": "1", "version": "0", "restock": "yes"}
        received = await asyncio.gather(
            post(a, receive_path, receive_data), post(b, receive_path, receive_data)
        )
        assert sorted(r.status_code for r in received) == [303, 409], [r.text for r in received]
        async with factory() as s:
            assert await s.scalar(select(func.count(ReturnCredit.id))) == 1
            stock = await s.get(Stock, (1, 1))
            assert (stock.qty, stock.value) == (2, 20)
            move_id = await s.scalar(select(StockMovement.id).where(StockMovement.document_id == 1))
        correction = {f"qty_{move_id}": "1", "version": "0", "reason": "Тест исправления"}
        corrected = await asyncio.gather(
            post(a, "/crm/stock/1/correct", correction), post(b, "/crm/stock/1/correct", correction)
        )
        assert sorted(r.status_code for r in corrected) == [303, 409], [r.text for r in corrected]
        async with factory() as s:
            stock = await s.get(Stock, (1, 1))
            assert (stock.qty, stock.value) == (1, 10)
            assert await s.scalar(select(func.sum(StockMovement.supplier_amount))) == -10
        report["concurrent_return_and_receipt_correction_single_postings"] = True
        # Разные покупатели не делят блокировку взаиморасчётов. Оба менеджера
        # пытаются перевести черновики в работу на одну и ту же последнюю деталь.
        async with factory() as s:
            other = await s.scalar(
                select(Customer.id).where(Customer.email == "pg-register@example.test")
            )
        first = await order(a, qty=1, warehouse_id="auto")
        second = await order(b, customer_id=other, qty=1, warehouse_id="auto")
        reserve = {**payload, "status": "confirmed"}
        codes = await race_for_last_unit(
            factory,
            post(a, f"/crm/orders/{first}", reserve),
            post(b, f"/crm/orders/{second}", reserve),
        )
        async with factory() as s:
            statuses = await s.scalars(select(Order.status).where(Order.id.in_([first, second])))
            assert sorted(statuses) == ["confirmed", "draft"]
            stock = await s.get(Stock, (1, 1))
            assert (stock.qty, stock.value) == (1, 10)
        report["concurrent_reservation_last_unit"] = codes

        # Освобождаем деталь и переводим оба заказа на «Под заказ».
        paths = []
        for pair, oid, code in zip((a, b), (first, second), codes, strict=True):
            async with factory() as s:
                item_id = await s.scalar(select(OrderItem.id).where(OrderItem.order_id == oid))
            path = f"/crm/orders/{oid}/lines/{item_id}"
            source = {
                "line_action": "source",
                "warehouse_id": "",
                "version": 3 if code == 303 else 2,
            }
            assert (await post(pair, path, source)).status_code == 303
            if code == 409:
                confirm = await post(pair, f"/crm/orders/{oid}", {**reserve, "version": 3})
                assert confirm.status_code == 303
            paths.append(path)
        source = {"line_action": "source", "warehouse_id": 1, "version": 4}
        codes = await race_for_last_unit(
            factory, post(a, paths[0], source), post(b, paths[1], source)
        )
        async with factory() as s:
            sources = await s.scalars(
                select(OrderLineMeta.warehouse_id)
                .join(OrderItem, OrderItem.id == OrderLineMeta.item_id)
                .where(OrderItem.order_id.in_([first, second]))
                .order_by(OrderItem.order_id)
            )
            assert sources.all() == [1 if code == 303 else None for code in codes]
            stock = await s.get(Stock, (1, 1))
            assert (stock.qty, stock.value) == (1, 10)
        report["concurrent_source_last_unit"] = codes
        await check_form_snapshots(factory, oa, 3)
        report["consistent_order_and_customer_forms"] = True
        for path in (
            "/crm/",
            "/crm/orders",
            "/crm/customers",
            "/crm/customers/3",
            "/crm/products",
            "/crm/products/1",
            "/crm/stock",
            "/crm/money",
            "/crm/reports",
            "/crm/reports/export.csv",
        ):
            response = await a[0].get(path)
            assert response.status_code == 200, (path, response.text)
        report["postgres_pages_and_supplier_reports"] = True
    finally:
        for c in clients:
            await c.aclose()
        shop.dependency_overrides.clear()
        crm.dependency_overrides.clear()
        if schema_created:
            async with engine.begin() as conn:
                await conn.execute(text("SET search_path TO public"))
                await conn.execute(text("DROP SCHEMA IF EXISTS " + schema + " CASCADE"))
        await engine.dispose()
        report["temporary_schema_removed"] = schema_created
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
