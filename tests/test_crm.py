"""CRM and shop are separate applications behind an in-process reverse proxy.
All suppliers are fake. No production data, payments or supplier orders are touched.
"""

import asyncio
import re
import secrets
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import Customer, Order, Payment
from crm.models import (
    CashAccount,
    PrintDocument,
    Product,
    Stock,
    StockDocument,
    StockMovement,
)
from tests import test_cart_flow as fixtures
from tests.helpers import shop_post
from tests.test_account import promote

client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


@pytest.fixture
def crm(client, db_sessionmaker):
    promote(db_sessionmaker)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    return client


def form(c, path="/crm/settings"):
    r = c.get(path)
    assert r.status_code == 200, r.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text)[1]
    return {"csrf": csrf, "request_key": secrets.token_hex(16)}


def post(c, path, data, **kwargs):
    return c.post(path, data={**form(c), **data}, **kwargs)


def query(factory, fn):
    async def run():
        async with factory() as s:
            return await fn(s)

    return asyncio.run(run())


def make_order(c):
    r = post(
        c,
        "/crm/orders/new",
        {"customer_id": "1", "start": "2026-11-26T09:00", "end": "2026-11-26T18:00"},
    )
    assert r.status_code == 200, r.text
    return int(r.url.path.rsplit("/", 1)[1])


def version(c, oid):
    return re.search(r'name="version" value="([0-9]+)"', c.get(f"/crm/orders/{oid}").text)[1]


def save(c, oid, **data):
    return post(
        c,
        f"/crm/orders/{oid}",
        {
            "version": version(c, oid),
            "status": "new",
            "start": "2026-11-26T09:00",
            "end": "2026-11-26T18:00",
            **data,
        },
    )


def line(c, oid, **data):
    return post(
        c,
        f"/crm/orders/{oid}/lines",
        {
            "version": version(c, oid),
            "code": "TEST-1",
            "name": "Фильтр",
            "brand": "TEST",
            "qty": "2",
            "price": "100.01",
            "cost": "40.00",
            **data,
        },
    )


def rendered_line_form(html):
    form = re.search(r'<form method="post" action="([^"]+)"[^>]*>(.*?)</form>', html, re.DOTALL)
    assert form is not None and "<button" in form[2]
    # Older open tabs submit to form.action, which a named control would shadow.
    assert 'name="action"' not in form[2]
    fields = dict(re.findall(r'<input\b[^>]* name="([^"]+)"[^>]* value="([^"]*)"', form[2]))
    return form[1], fields


def receipt(c, product_id=1, qty=5, cost="40"):
    return post(
        c,
        "/crm/stock",
        {
            "kind": "receipt",
            "warehouse_id": "1",
            "party_id": "1",
            "reference": "Накладная-1",
            "product_id": str(product_id),
            "qty": str(qty),
            "cost": cost,
        },
    )


def pay(c, **data):
    return post(
        c,
        "/crm/customers/1/payments",
        {"amount": "100", "account_id": "1", "reference": "П-1", "article": "Оплата", **data},
    )


def test_access_shared_session_and_role_revocation(client, db_sessionmaker):
    assert (
        client.get("/crm/", follow_redirects=False).headers["location"].startswith("/login?next=")
    )
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert client.get("/crm/").status_code == 403
    assert client.get("/crm/products/search?q=A").status_code == 403
    assert ">СРМ<" not in client.get("/orders").text
    promote(db_sessionmaker)
    assert client.get("/crm/").status_code == 200
    assert 'href="/crm">СРМ</a>' in client.get("/orders").text
    assert "Кабинет менеджера" not in client.get("/orders").text
    assert client.get("/manager", follow_redirects=False).headers["location"] == "/crm"
    csrf = form(client)

    async def revoke(s):
        u = await s.get(Customer, 1)
        u.is_manager = False
        await s.commit()

    query(db_sessionmaker, revoke)
    assert client.get("/crm/").status_code == 403
    assert (
        client.post(
            "/crm/products", data={**csrf, "code": "A", "name": "A", "price": "1"}
        ).status_code
        == 403
    )


@pytest.mark.parametrize(
    "path",
    [
        "/crm/",
        "/crm/orders",
        "/crm/customers",
        "/crm/products",
        "/crm/stock",
        "/crm/money",
        "/crm/returns",
        "/crm/reports",
        "/crm/settings",
        "/crm/orders/new",
        "/crm/customers/new",
        "/crm/stock/new",
    ],
)
def test_pages_and_private_cache(crm, path):
    r = crm.get(path)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    assert "/login" not in r.url.path


def test_draft_visibility_quick_product_discount_and_dates(crm, db_sessionmaker):
    oid = make_order(crm)
    assert crm.get(f"/orders/{oid}").status_code == 404
    assert crm.get(f"/orders/{oid}/return").status_code == 404
    assert f"CRM-{10000 + oid}" not in crm.get("/orders").text
    assert line(crm, oid).status_code == 200
    assert "Фильтр" in crm.get("/crm/products").text
    assert save(crm, oid, discount="10").status_code == 200
    assert "180.02" in crm.get(f"/crm/orders/{oid}").text
    assert "В работе" in crm.get(f"/orders/{oid}").text
    calendar = crm.get("/crm/?date=2026-11-26").text
    assert f"CRM-{10000 + oid}" in calendar and "Юрий" in calendar
    assert save(crm, oid, end="2026-11-25T10:00").status_code == 422

    async def state(s):
        o = await s.get(Order, oid)
        return o.total, o.supplier_status, await s.scalar(select(func.count(Product.id)))

    assert query(db_sessionmaker, state) == (Decimal("180.02"), "disabled", 1)


def test_edit_quantity_in_order_row_and_prices_in_details(crm):
    oid = make_order(crm)
    assert line(crm, oid, qty="1").status_code == 200
    assert save(crm, oid, discount="10").status_code == 200
    path = f"/crm/orders/{oid}"
    card = crm.get(path, params={"dialog": "1"}).text
    row = next(row for row in re.findall(r"<tr>(.*?)</tr>", card, re.DOTALL) if "TEST-1" in row)
    qty_cell = re.findall(r"<td>(.*?)</td>", row, re.DOTALL)[4]
    target, fields = rendered_line_form(qty_cell)
    assert fields["qty"] == "1" and "price" not in fields and "cost" not in fields
    update = {**fields, "qty": "2"}
    saved = crm.post(target, data=update)
    assert saved.status_code == 200 and saved.url.path == path
    assert "Итого: 180.02" in saved.text
    assert crm.post(target, data=update).status_code == 200
    assert version(crm, oid) == str(int(fields["version"]) + 1)
    stale = {**update, "request_key": secrets.token_hex(16), "qty": "3"}
    assert crm.post(target, data=stale).status_code == 409

    editor = next(
        d
        for d in re.findall(r"<details>(.*?)</details>", saved.text, re.DOTALL)
        if 'name="price"' in d
    )
    price_target, prices = rendered_line_form(editor)
    assert prices["price"] == "100.01" and prices["cost"] == "40.00" and "qty" not in prices
    saved = crm.post(price_target, data={**prices, "price": "50", "cost": "25"})
    assert saved.status_code == 200 and saved.url.path == path
    assert "Итого: 90.00" in saved.text and 'value="25.00"' in saved.text


def test_legacy_line_save_and_delete(crm):
    oid = make_order(crm)
    assert line(crm, oid).status_code == 200
    path = f"/crm/orders/{oid}/lines/1"
    full = {"action": "save", "qty": "3", "price": "60", "cost": "20", "version": version(crm, oid)}
    saved = post(crm, path, full)
    assert saved.status_code == 200 and "Итого: 180.00" in saved.text
    deleted = post(crm, path, {"action": "delete", "version": version(crm, oid)})
    assert deleted.status_code == 200 and "TEST-1" not in deleted.text
    assert "Итого: 0.00" in deleted.text


def test_duplicate_order_and_stale_edit_are_safe(crm, db_sessionmaker):
    data = {**form(crm), "customer_id": "1", "start": "2026-11-26T09:00", "end": "2026-11-26T18:00"}
    r = crm.post("/crm/orders/new", data=data)
    assert r.status_code == 200
    assert crm.post("/crm/orders/new", data=data).url == r.url
    assert crm.post("/crm/orders/new", data={**data, "comment": "different"}).status_code == 409
    oid = int(r.url.path.rsplit("/", 1)[1])
    old = version(crm, oid)
    assert line(crm, oid).status_code == 200
    assert save(crm, oid, version=old).status_code == 409
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(Order.id)))) == 1


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1", "1.001", "10000000000"])
def test_order_money_validation(crm, bad):
    oid = make_order(crm)
    assert line(crm, oid, price=bad).status_code == 422


def test_csrf_and_mass_assignment(crm, db_sessionmaker):
    assert crm.post("/crm/customers/new", data={"name": "Bad"}).status_code == 403
    r = post(
        crm,
        "/crm/customers/new",
        {
            "name": "Новый",
            "contact_name": "Клиент",
            "kind": "customer",
            "email": "new@example.test",
            "is_manager": "true",
            "password": "hijack",
        },
    )
    assert r.status_code == 200, r.text

    async def state(s):
        c = await s.get(Customer, 2)
        return c.is_manager, c.email, c.password_hash

    assert query(db_sessionmaker, state) == (False, None, None)


def test_warehouse_receipt_shipping_and_no_oversell(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, warehouse_id="1").status_code == 200
    assert receipt(crm).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert save(crm, oid, status="done").status_code == 200

    async def stock(s):
        result = await s.get(Stock, (1, 1))
        return result.qty, result.value, await s.scalar(select(func.count(StockMovement.id)))

    assert query(db_sessionmaker, stock) == (3, Decimal("120.00"), 2)
    oid2 = make_order(crm)
    assert line(crm, oid2, warehouse_id="1", qty="4").status_code == 200
    assert save(crm, oid2, status="done").status_code == 409
    assert query(db_sessionmaker, stock) == (3, Decimal("120.00"), 2)
    assert save(crm, oid, status="cancelled").status_code == 409
    assert line(crm, oid).status_code == 409


@pytest.mark.parametrize("catalog", [True, False])
def test_quick_order_form_selects_single_stock_and_issues_once(crm, db_sessionmaker, catalog):
    product = {"code": "TEST-1", "brand": "TEST", "name": "Фильтр", "price": "120", "cost": "0"}
    assert post(crm, "/crm/products", product).status_code == 200
    assert receipt(crm, qty=4, cost="45").status_code == 200
    oid = make_order(crm)
    html = crm.get(f"/crm/orders/{oid}").text.split("<h2>Быстрый товар</h2>")[1]
    path, fields = rendered_line_form(html)
    source = re.search(r'<select name="warehouse_id"[^>]*>\s*<option value="([^"]*)"', html)
    assert source
    if catalog:
        product = crm.get("/crm/products/search?q=TEST-1").json()[0]
        product["product_id"] = product.pop("id")
    else:
        product["code"] = "test1"
    result = crm.post(path, data={**fields, **product, "warehouse_id": source[1], "qty": "2"})
    assert result.status_code == 200
    assert save(crm, oid, status="confirmed").status_code == 200
    assert query(db_sessionmaker, lambda s: s.get(Stock, (1, 1))).qty == 4
    assert save(crm, oid, status="done").status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert query(db_sessionmaker, lambda s: s.get(Stock, (1, 1))).qty == 2


def test_auto_source_needs_one_sufficient_stock_or_explicit_choice(crm, db_sessionmaker):
    oid = make_order(crm)
    result = line(crm, oid, warehouse_id="auto")
    assert result.status_code == 409 and "Под заказ" in result.text
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(Product.id)))) == 0
    assert line(crm, oid, warehouse_id="").status_code == 200
    assert receipt(crm, qty=3).status_code == 200
    assert line(crm, oid, warehouse_id="auto", qty=4).status_code == 409
    assert line(crm, oid, warehouse_id="auto", qty=2).status_code == 200
    assert line(crm, oid, warehouse_id="auto", qty=2).status_code == 409
    assert post(crm, "/crm/warehouses", {"name": "Резервный склад"}).status_code == 200
    second = {
        "kind": "receipt",
        "warehouse_id": "2",
        "party_id": "1",
        "reference": "Накладная-2",
        "product_id": "1",
        "qty": "4",
        "cost": "35",
    }
    assert post(crm, "/crm/stock", second).status_code == 200
    result = line(crm, oid, product_id=1, warehouse_id="auto")
    assert result.status_code == 409 and "Под заказ" in result.text
    assert line(crm, oid, product_id=1, warehouse_id="2").status_code == 200
    assert line(crm, oid, product_id=1, warehouse_id="").status_code == 200
    assert line(crm, oid, product_id=1).status_code == 200
    closed = save(crm, oid, status="done")
    assert closed.status_code == 200 and "Резервный склад" in closed.text
    assert query(db_sessionmaker, lambda s: s.get(Stock, (1, 1))).qty == 1
    assert query(db_sessionmaker, lambda s: s.get(Stock, (2, 1))).qty == 2


def test_save_form_shows_stock_coverage_for_open_manual_orders(crm, db_sessionmaker):
    oid = make_order(crm)
    # Старая строка добавлена без поля склада. Поступление само по себе её не меняет.
    old = line(crm, oid)
    assert "спишем со склада 0 из 1" in old.text.split("Сохранить заказ")[0]
    assert receipt(crm, qty=4).status_code == 200
    mixed = line(crm, oid, product_id=1, warehouse_id="auto")
    top = mixed.text.split("Сохранить заказ")[0]
    assert "спишем со склада 1 из 2" in top and "«Источник»" in top
    path, fields = rendered_line_form(mixed.text)
    closed = crm.post(path, data={**fields, "status": "done"})
    assert closed.status_code == 200 and "спишем со склада" not in closed.text
    assert query(db_sessionmaker, lambda s: s.get(Stock, (1, 1))).qty == 2


@pytest.mark.parametrize("first_status", ["shipped", "done"])
def test_correct_order_line_source_before_shipment(crm, db_sessionmaker, first_status):
    oid = make_order(crm)
    assert line(crm, oid, warehouse_id="", cost="17").status_code == 200
    assert receipt(crm, qty=5, cost="43").status_code == 200
    card = crm.get(f"/crm/orders/{oid}?dialog=1").text
    row = next(r for r in re.findall(r"<tr>(.*?)</tr>", card, re.DOTALL) if "TEST-1" in r)
    source = re.findall(r"<td>(.*?)</td>", row, re.DOTALL)[1]
    path, fields = rendered_line_form(source)
    assert fields["line_action"] == "source"
    assert 'name="warehouse_id"' in source and "Основной склад" in source
    update = {**fields, "warehouse_id": "1"}
    result = crm.post(path, data=update)
    assert result.status_code == 200 and "Итого: 200.02" in result.text
    assert "17.00" in result.text and "спишем со склада" not in result.text
    assert crm.post(path, data=update).status_code == 200
    assert post(crm, path, {**update, "request_key": secrets.token_hex(16)}).status_code == 409

    async def stock(s):
        result = await s.get(Stock, (1, 1))
        issues = await s.scalar(
            select(func.count(StockDocument.id)).where(StockDocument.kind == "issue")
        )
        return result.qty, result.value, issues

    assert query(db_sessionmaker, stock) == (5, 215, 0)
    assert save(crm, oid, status=first_status).status_code == 200
    closed = save(crm, oid, status="done")
    assert closed.status_code == 200 and "Основной склад" in closed.text
    assert "43.00" in closed.text and "Изменить источник" not in closed.text
    assert query(db_sessionmaker, stock) == (3, 129, 1)
    revert = {"line_action": "source", "warehouse_id": "", "version": version(crm, oid)}
    assert post(crm, path, revert).status_code == 409


def test_line_source_is_explicit_and_checks_stock_at_handover(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, warehouse_id="1").status_code == 200
    assert receipt(crm, qty=3).status_code == 200
    assert line(crm, oid, product_id=1, warehouse_id="").status_code == 200
    path = f"/crm/orders/{oid}/lines/2"
    source = {"line_action": "source", "version": version(crm, oid)}
    assert post(crm, path, source).status_code == 422
    assert post(crm, path, {**source, "warehouse_id": "999"}).status_code == 422
    assert post(crm, path, {**source, "warehouse_id": "1"}).status_code == 200
    assert save(crm, oid, status="done").status_code == 409

    async def state(s):
        order = await s.get(Order, oid)
        return (
            order.status,
            (await s.get(Stock, (1, 1))).qty,
            await s.scalar(select(func.count(StockMovement.id))),
        )

    assert query(db_sessionmaker, state) == ("draft", 3, 1)
    revert = {"line_action": "source", "warehouse_id": "", "version": version(crm, oid)}
    assert post(crm, path, revert).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert query(db_sessionmaker, state) == ("done", 1, 2)


def test_receipt_replay_and_adjustment_preserve_history(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    values = {
        **form(crm),
        "kind": "receipt",
        "warehouse_id": "1",
        "party_id": "1",
        "reference": "R-1",
        "product_id": "1",
        "qty": "5",
        "cost": "10.01",
    }
    assert crm.post("/crm/stock", data=values).status_code == 200
    assert crm.post("/crm/stock", data=values).status_code == 200
    assert (
        post(
            crm,
            "/crm/stock",
            {
                "kind": "adjustment",
                "warehouse_id": "1",
                "reference": "A-1",
                "product_id": "1",
                "qty": "-2",
                "cost": "0",
                "comment": "Пересчёт",
            },
        ).status_code
        == 200
    )

    async def result(s):
        st = await s.get(Stock, (1, 1))
        return st.qty, st.value, await s.scalar(select(func.count(StockDocument.id)))

    assert query(db_sessionmaker, result) == (3, Decimal("30.03"), 2)


def test_payments_duplicate_transfer_and_reversal(crm, db_sessionmaker):
    data = {**form(crm), "amount": "100", "account_id": "1", "reference": "P1", "article": "Оплата"}
    assert crm.post("/crm/customers/1/payments", data=data).status_code == 200
    assert crm.post("/crm/customers/1/payments", data=data).status_code == 200
    assert pay(crm, reference="P1").status_code == 409
    assert (
        post(
            crm,
            "/crm/money",
            {
                "kind": "transfer",
                "account_id": "1",
                "target_id": "2",
                "amount": "40",
                "article": "Перевод",
                "reference": "T1",
            },
        ).status_code
        == 200
    )

    async def balances(s):
        return [(await s.get(CashAccount, i)).balance for i in (1, 2)], await s.scalar(
            select(func.sum(Payment.amount))
        )

    assert query(db_sessionmaker, balances) == ([Decimal(60), Decimal(40)], Decimal(100))
    assert post(crm, "/crm/payments/1/reverse", {"reason": "Ошибка"}).status_code == 409
    assert post(crm, "/crm/money/2/reverse", {"reason": "Отмена перевода"}).status_code == 200
    assert post(crm, "/crm/payments/1/reverse", {"reason": "Ошибка"}).status_code == 200
    assert post(crm, "/crm/payments/1/reverse", {"reason": "Повтор"}).status_code == 409
    assert query(db_sessionmaker, balances) == ([Decimal(0), Decimal(0)], Decimal(0))


def test_customer_payment_cannot_target_another_order(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    save(crm, oid)
    post(crm, "/crm/customers/new", {"name": "Другой", "kind": "customer"})
    r = post(
        crm,
        "/crm/customers/2/payments",
        {
            "amount": "100",
            "account_id": "1",
            "reference": "P2",
            "article": "Оплата",
            "order_id": str(oid),
        },
    )
    assert r.status_code == 422
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(Payment.id)))) == 0


def settings(c):
    r = c.get("/crm/settings")
    v = re.search(r'name="version" value="([0-9]+)"', r.text)[1]
    return post(
        c,
        "/crm/settings",
        {
            "version": v,
            "legal_name": "ООО Тест",
            "inn": "7811000000",
            "address": "Санкт-Петербург",
            "bank": "Тест Банк",
            "bik": "044030000",
            "account": "40702810000000000001",
            "correspondent": "30101810000000000001",
            "signer": "Алексей Тестов",
            "position": "Директор",
            "tax_mode": "exempt",
            "tax_rate": "0",
        },
    )


def test_print_snapshot_qr_and_settings(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    save(crm, oid)
    assert (
        post(
            crm,
            f"/crm/orders/{oid}/documents",
            {"kind": "invoice_qr", "version": version(crm, oid)},
        ).status_code
        == 422
    )
    assert settings(crm).status_code == 200
    r = post(
        crm, f"/crm/orders/{oid}/documents", {"kind": "invoice_qr", "version": version(crm, oid)}
    )
    assert r.status_code == 200, r.text
    assert "200.02" in r.text and "ООО Тест" in r.text
    assert crm.get("/crm/documents/1/qr.svg").status_code == 200
    assert "svg" in crm.get("/crm/documents/1/qr.svg").text

    async def state(s):
        d = await s.get(PrintDocument, 1)
        from crm.documents import bank_payload

        return d.snapshot, bank_payload(d.snapshot)

    snapshot, payload = query(db_sessionmaker, state)
    assert payload.startswith("ST00012|") and "|Sum=20002" in payload
    assert snapshot["total"] == "200.02"
    assert "Подписант" not in snapshot["seller"]["signer"]


@pytest.mark.parametrize("kind", ["order", "invoice", "invoice_qr", "upd"])
def test_edit_order_after_print_preserves_issued_document(crm, kind):
    oid = make_order(crm)
    assert line(crm, oid).status_code == 200
    assert save(crm, oid).status_code == 200
    assert settings(crm).status_code == 200
    if kind == "upd":
        buyer = {
            "version": "0",
            "name": "Клиент",
            "address": "Адрес покупателя",
            "kind": "customer",
        }
        assert post(crm, "/crm/customers/1", buyer).status_code == 200

    order_path = f"/crm/orders/{oid}"
    issue_path = order_path + "/documents"
    first_form = {**form(crm), "kind": kind, "version": version(crm, oid)}
    first = crm.post(issue_path, data=first_form)
    assert first.status_code == 200
    assert "TEST-1" in first.text and "Итого к оплате: 200.02" in first.text
    if kind == "invoice_qr":
        old_qr = crm.get(first.url.path + "/qr.svg")
        assert old_qr.status_code == 200

    added = line(crm, oid, code="TEST-2", name="Колодки")
    assert added.status_code == 200, added.text
    edit = {"version": version(crm, oid), "qty": "3", "price": "50", "cost": "20"}
    assert post(crm, order_path + "/lines/2", edit).status_code == 200
    card = crm.get(order_path, params={"dialog": "1"}).text
    row = next(row for row in re.findall(r"<tr>(.*?)</tr>", card, re.DOTALL) if "TEST-1" in row)
    first_cell = re.findall(r"<td>(.*?)</td>", row, re.DOTALL)[0]
    assert ">Удалить</button>" in first_cell
    target, fields = rendered_line_form(first_cell)
    updated = crm.post(target, data=fields)
    assert updated.status_code == 200 and updated.url.path == order_path
    assert "TEST-1" not in updated.text and "TEST-2" in updated.text
    assert save(crm, oid, discount="10").status_code == 200

    second = post(crm, issue_path, {"kind": kind, "version": version(crm, oid)})
    assert second.status_code == 200 and second.url != first.url
    assert "TEST-2" in second.text and "TEST-1" not in second.text
    assert "Итого к оплате: 135.00" in second.text
    assert crm.get(first.url.path).content == first.content
    assert crm.post(issue_path, data=first_form).url == first.url
    history = re.findall(r'<a href="(/crm/documents/[0-9]+)">', crm.get(order_path).text)
    assert history == [second.url.path, first.url.path]
    if kind == "invoice_qr":
        assert crm.get(first.url.path + "/qr.svg").content == old_qr.content
        new_qr = crm.get(second.url.path + "/qr.svg")
        assert new_qr.status_code == 200 and new_qr.content != old_qr.content


def test_order_with_return_locks_line_deletion(crm):
    oid = make_order(crm)
    assert line(crm, oid).status_code == 200
    assert line(crm, oid, code="TEST-2", name="Колодки").status_code == 200
    assert save(crm, oid).status_code == 200
    assert (
        post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": "1"}).status_code == 200
    )
    order_path = f"/crm/orders/{oid}"
    assert ">Удалить</button>" not in crm.get(order_path).text
    delete = post(crm, order_path + "/lines/2", {"action": "delete", "version": version(crm, oid)})
    assert delete.status_code == 409 and "TEST-2" in crm.get(order_path).text


def test_report_sold_orders_cash_and_stock_are_distinct(crm):
    oid = make_order(crm)
    line(crm, oid)
    save(crm, oid, status="done")
    pay(crm)
    year = datetime.now(UTC).year
    r = crm.get(f"/crm/reports?from={year}-01-01&to={year}-12-31")
    assert r.status_code == 200 and "200.02" in r.text and "120.02" in r.text
    csv = crm.get(f"/crm/reports/export.csv?from={year}-01-01&to={year}-12-31")
    assert csv.status_code == 200 and "CRM-" in csv.text
    assert crm.get("/crm/reports?from=2020-01-01&to=2030-01-01").status_code == 422


def test_calendar_does_not_render_unsafe_color_or_html(crm):
    oid = make_order(crm)
    line(crm, oid)
    assert save(crm, oid, color="bad").status_code == 422
    assert save(crm, oid, comment="<script>alert(1)</script>").status_code == 200
    html = crm.get(f"/crm/orders/{oid}").text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def test_stock_replay_detects_reordered_quantities(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    line(crm, oid, code="TEST-2", name="Другой товар")
    values = {
        **form(crm),
        "kind": "receipt",
        "warehouse_id": "1",
        "party_id": "1",
        "reference": "Multi",
        "product_id": ["1", "2"],
        "qty": ["2", "5"],
        "cost": ["10", "20"],
    }
    assert crm.post("/crm/stock", data=values).status_code == 200
    assert crm.post("/crm/stock", data={**values, "qty": ["5", "2"]}).status_code == 409

    async def state(s):
        return (await s.get(Stock, (1, 1))).qty, (await s.get(Stock, (1, 2))).qty

    assert query(db_sessionmaker, state) == (2, 5)


def test_report_rejects_overflow_date_and_csv_escapes_formulas(crm):
    assert crm.get("/crm/reports?from=9999-12-31&to=9999-12-31").status_code == 422
    assert pay(crm, reference="=1+1").status_code == 200
    year = datetime.now(UTC).year
    r = crm.get(f"/crm/reports/export.csv?from={year}-01-01&to={year}-12-31")
    assert "'=1+1" in r.text


def test_invoice_snapshot_survives_settings_change_and_all_print_forms(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    save(crm, oid)
    settings(crm)
    post(
        crm,
        "/crm/customers/1",
        {
            "version": "0",
            "name": "Тестовый клиент",
            "address": "Адрес покупателя",
            "kind": "customer",
        },
    )
    for kind in ["invoice", "upd", "order"]:
        response = post(
            crm, f"/crm/orders/{oid}/documents", {"kind": kind, "version": version(crm, oid)}
        )
        assert response.status_code == 200, response.text
        assert "Фильтр" in response.text and "200.02" in response.text

    async def change(s):
        from crm.models import Organization

        item = await s.get(Organization, 1)
        item.data = {**item.data, "legal_name": "Новое наименование"}
        await s.commit()

    query(db_sessionmaker, change)
    assert "ООО Тест" in crm.get("/crm/documents/1").text
    assert "Новое наименование" not in crm.get("/crm/documents/1").text


def test_supplier_payments_do_not_change_customer_ledger(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    receipt(crm, qty=5, cost="40")
    assert (
        post(
            crm,
            "/crm/money",
            {
                "kind": "income",
                "account_id": "1",
                "amount": "500",
                "reference": "Opening",
                "article": "Начальный остаток",
            },
        ).status_code
        == 200
    )
    assert (
        post(
            crm,
            "/crm/money",
            {
                "kind": "expense",
                "account_id": "1",
                "amount": "100",
                "customer_id": "1",
                "reference": "Supplier-1",
                "article": "Оплата поставщику",
            },
        ).status_code
        == 200
    )
    from crm.finance import supplier_statement

    state = query(db_sessionmaker, lambda s: supplier_statement(s, 1))
    assert (
        state["supplier_charged"] == 200
        and state["supplier_paid"] == 100
        and state["supplier_balance"] == 100
    )
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(Payment.id)))) == 0
    assert "Расчёты с поставщиком" in crm.get("/crm/customers/1").text
    assert "Текущие расчёты с поставщиками" in crm.get("/crm/reports").text
