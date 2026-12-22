"""Резервы открытых ручных заказов в штатных формах CRM."""

import re

from sqlalchemy import func, select

from app.models import Order
from crm.models import OrderLineMeta, OrderMeta, ReturnCredit, Stock, StockDocument, StockMovement
from tests import test_crm as fixtures
from tests.test_crm import line, make_order, post, query, receipt, save, version

crm = fixtures.crm
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def edit(crm, oid, item, action, **data):
    return post(
        crm,
        f"/crm/orders/{oid}/lines/{item}",
        {"version": version(crm, oid), "line_action": action, **data},
    )


def balances(crm):
    page = crm.get("/crm/stock", params={"q": "TEST-1"})
    assert page.status_code == 200
    table = page.text.split("</table>")[0]
    assert all(label in table for label in ("На складе", "В открытых заказах", "Свободно"))
    result = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.DOTALL):
        if "TEST-1" in row:
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            result[cells[1].strip()] = tuple(int(re.search(r"-?\d+", c)[0]) for c in cells[2:5])
    return result


async def ledger(s):
    stock = await s.get(Stock, (1, 1))
    documents = await s.scalar(select(func.count(StockDocument.id)))
    movements = await s.scalar(select(func.count(StockMovement.id)))
    return stock.qty, stock.value, documents, movements


def test_reservations_follow_status_and_sum_repeated_lines(crm, db_sessionmaker):
    a, b = make_order(crm), make_order(crm)
    assert line(crm, a, warehouse_id=1, qty=1).status_code == 200
    assert line(crm, a, warehouse_id=1, qty=2).status_code == 200
    assert line(crm, a, warehouse_id="", qty=20).status_code == 200
    assert line(crm, b, warehouse_id=1, qty=1).status_code == 200
    assert receipt(crm, qty=4).status_code == 200
    assert balances(crm) == {"Основной склад": (4, 0, 4)}
    for status in ("new", "waiting", "confirmed"):
        assert save(crm, a, status=status).status_code == 200
        assert balances(crm) == {"Основной склад": (4, 3, 1)}
    assert save(crm, b).status_code == 200
    assert balances(crm) == {"Основной склад": (4, 4, 0)}
    assert query(db_sessionmaker, ledger) == (4, 160, 1, 1)
    assert save(crm, a, status="shipped").status_code == 200
    assert save(crm, a, status="done").status_code == 200
    assert balances(crm) == {"Основной склад": (1, 1, 0)}
    assert query(db_sessionmaker, ledger) == (1, 40, 2, 3)
    assert save(crm, b, status="cancelled").status_code == 200
    assert balances(crm) == {"Основной склад": (1, 0, 1)}


def test_draft_cannot_reserve_or_ship_another_orders_stock(crm, db_sessionmaker):
    a, b = make_order(crm), make_order(crm)
    assert line(crm, a, warehouse_id=1, qty=2).status_code == 200
    assert receipt(crm, qty=3).status_code == 200
    assert save(crm, a).status_code == 200
    assert line(crm, b, warehouse_id="auto", qty=2).status_code == 409
    assert line(crm, b, warehouse_id=1, qty=1).status_code == 200
    assert line(crm, b, warehouse_id=1, qty=1).status_code == 200
    before = version(crm, b)
    for status in ("new", "waiting", "confirmed", "shipped", "done"):
        result = save(crm, b, status=status)
        assert result.status_code == 409 and "TEST-1" in result.text
        assert version(crm, b) == before
    assert query(db_sessionmaker, ledger) == (3, 120, 1, 1)
    assert save(crm, a, status="cancelled").status_code == 200
    assert save(crm, b).status_code == 200
    assert save(crm, b, status="done").status_code == 200
    assert query(db_sessionmaker, ledger) == (1, 40, 2, 3)


def test_open_order_edits_protect_stock_and_release_quantities(crm):
    a, b = make_order(crm), make_order(crm)
    assert line(crm, a, warehouse_id=1, qty=2).status_code == 200
    assert receipt(crm, qty=4).status_code == 200
    assert save(crm, a).status_code == 200
    assert line(crm, b, warehouse_id=1, qty=1).status_code == 200
    assert line(crm, b, warehouse_id="", qty=2).status_code == 200
    assert save(crm, b).status_code == 200
    before = version(crm, b)
    assert line(crm, b, warehouse_id=1, qty=2).status_code == 409
    assert edit(crm, b, 2, "quantity", qty=3).status_code == 409
    assert edit(crm, b, 2, "save", qty=3, price=10, cost=5).status_code == 409
    assert edit(crm, b, 3, "source", warehouse_id=1).status_code == 409
    assert version(crm, b) == before
    assert edit(crm, b, 2, "quantity", qty=2).status_code == 200
    assert balances(crm) == {"Основной склад": (4, 4, 0)}
    assert edit(crm, a, 1, "source", warehouse_id="").status_code == 200
    assert edit(crm, b, 3, "source", warehouse_id=1).status_code == 200
    assert edit(crm, b, 2, "delete").status_code == 200
    assert balances(crm) == {"Основной склад": (4, 2, 2)}
    assert line(crm, a, warehouse_id="auto", qty=2).status_code == 200
    assert balances(crm) == {"Основной склад": (4, 4, 0)}


def test_old_shortage_with_no_stock_row_can_be_reduced_or_cancelled(crm, db_sessionmaker):
    assert post(crm, "/crm/warehouses", {"name": "Второй склад"}).status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, warehouse_id=2, qty=5).status_code == 200
    assert receipt(crm, qty=4).status_code == 200
    assert save(crm, oid).status_code == 409

    async def legacy(s):
        (await s.get(Order, oid)).status = "new"
        await s.commit()

    query(db_sessionmaker, legacy)
    assert balances(crm) == {"Основной склад": (4, 0, 4), "Второй склад": (0, 5, -5)}
    assert "Дефицит" in crm.get("/crm/stock").text
    assert "TEST-1" not in crm.get("/crm/stock?q=OTHER").text
    assert edit(crm, oid, 1, "quantity", qty=6).status_code == 409
    assert edit(crm, oid, 1, "quantity", qty=3).status_code == 200
    assert edit(crm, oid, 1, "prices", price=120, cost=40).status_code == 200
    assert line(crm, oid, warehouse_id=1, qty=1).status_code == 200
    assert save(crm, oid, status="waiting").status_code == 200
    assert balances(crm) == {"Основной склад": (4, 1, 3), "Второй склад": (0, 3, -3)}
    assert save(crm, oid, status="cancelled").status_code == 200
    assert balances(crm) == {"Основной склад": (4, 0, 4)}


def test_reservations_ignore_site_demo_and_already_issued_items(crm, db_sessionmaker):
    site, demo, issued, active = [make_order(crm) for _ in range(4)]
    for oid in (site, demo, issued, active):
        assert line(crm, oid, warehouse_id=1, qty=2).status_code == 200
    assert receipt(crm, qty=2).status_code == 200

    async def legacy(s):
        for oid in (site, demo, issued):
            (await s.get(Order, oid)).status = "new"
        (await s.get(OrderMeta, site)).manual = False
        (await s.get(Order, demo)).tbank_demo = True
        (await s.get(OrderLineMeta, 3)).issued = True
        await s.commit()

    query(db_sessionmaker, legacy)
    assert save(crm, active).status_code == 200
    assert balances(crm) == {"Основной склад": (2, 2, 0)}
    assert save(crm, active, status="done").status_code == 200
    assert balances(crm) == {"Основной склад": (0, 0, 0)}


def test_adjustment_and_receipt_correction_can_only_take_free_stock(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, warehouse_id=1, qty=2).status_code == 200
    assert receipt(crm, qty=3).status_code == 200
    assert save(crm, oid).status_code == 200
    adjustment = {
        "kind": "adjustment",
        "warehouse_id": 1,
        "reference": "А-1",
        "product_id": 1,
        "qty": -2,
        "cost": 0,
        "comment": "Пересчёт",
    }
    assert post(crm, "/crm/stock", adjustment).status_code == 409
    path = "/crm/stock/1/correct"
    correction = {"qty_1": 2, "version": 0, "reason": "Недостача"}
    assert post(crm, path, correction).status_code == 409
    assert query(db_sessionmaker, ledger) == (3, 120, 1, 1)
    assert post(crm, path, {**correction, "qty_1": 1}).status_code == 200
    assert query(db_sessionmaker, ledger) == (2, 80, 2, 2)
    assert save(crm, oid, status="done").status_code == 200


def test_reserved_return_cannot_be_reversed_until_released(crm, db_sessionmaker):
    sold, active = make_order(crm), make_order(crm)
    assert line(crm, sold, warehouse_id=1, qty=1).status_code == 200
    assert receipt(crm, qty=1).status_code == 200
    assert save(crm, sold, status="done").status_code == 200
    assert post(crm, f"/orders/{sold}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    data = {"qty_1": 1, "version": 0, "restock": "yes"}
    assert post(crm, "/crm/returns/1/receive", data).status_code == 200
    assert line(crm, active, warehouse_id=1, qty=1).status_code == 200
    assert save(crm, active).status_code == 200
    path = "/crm/returns/1/credits/1/reverse"
    assert post(crm, path, {"reason": "Ошибка"}).status_code == 409
    assert query(db_sessionmaker, ledger) == (1, 40, 3, 3)
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(ReturnCredit.id)))) == 1
    assert save(crm, active, status="cancelled").status_code == 200
    assert post(crm, path, {"reason": "Ошибка"}).status_code == 200
    assert query(db_sessionmaker, ledger) == (0, 0, 4, 4)


def test_auto_selection_skips_fully_reserved_warehouse_and_product_shows_both(crm):
    assert post(crm, "/crm/warehouses", {"name": "Второй склад"}).status_code == 200
    a, b = make_order(crm), make_order(crm)
    assert line(crm, a, warehouse_id=1, qty=2).status_code == 200
    assert receipt(crm, qty=2).status_code == 200
    assert save(crm, a).status_code == 200
    second = {
        "kind": "receipt",
        "warehouse_id": 2,
        "party_id": 1,
        "reference": "Поставка",
        "product_id": 1,
        "qty": 4,
        "cost": 45,
    }
    assert post(crm, "/crm/stock", second).status_code == 200
    assert line(crm, b, warehouse_id="auto", qty=3).status_code == 200
    assert save(crm, b, status="confirmed").status_code == 200
    assert edit(crm, b, 2, "source", warehouse_id=1).status_code == 409
    assert balances(crm) == {"Основной склад": (2, 2, 0), "Второй склад": (4, 3, 1)}
    product = crm.get("/crm/products/1")
    assert product.status_code == 200
    assert "В открытых заказах" in product.text and "Свободно" in product.text
    row = next(
        r for r in re.findall(r"<tr>(.*?)</tr>", product.text, re.DOTALL) if "Второй склад" in r
    )
    assert re.findall(r"<td[^>]*>\s*(\d+)\s*</td>", row) == ["4", "3", "1"]
    # Сам заказ уже занял весь запас первого склада. Добавить можно только со второго.
    assert line(crm, a, warehouse_id="auto", qty=1).status_code == 200
    assert balances(crm) == {"Основной склад": (2, 2, 0), "Второй склад": (4, 4, 0)}
    assert save(crm, a, status="cancelled").status_code == 200
    draft = make_order(crm)
    assert line(crm, draft, warehouse_id=1, qty=2).status_code == 200
    assert line(crm, draft, warehouse_id="auto", qty=1).status_code == 200
    assert balances(crm) == {"Основной склад": (2, 0, 2), "Второй склад": (4, 3, 1)}
    assert save(crm, draft).status_code == 200
    assert balances(crm) == {"Основной склад": (2, 2, 0), "Второй склад": (4, 4, 0)}
