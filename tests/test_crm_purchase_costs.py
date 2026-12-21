"""Закупка в строках ручного заказа через штатные формы CRM."""

import re
from decimal import Decimal

from sqlalchemy import select

from app.models import OrderItem
from crm.models import Stock
from tests import test_crm as fixtures
from tests.test_crm import line, make_order, post, query, receipt, save, version

crm = fixtures.crm
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def add_product(crm):
    result = post(
        crm,
        "/crm/products",
        {"code": "TEST-1", "brand": "TEST", "name": "Фильтр", "price": "120", "cost": "0"},
    )
    assert result.status_code == 200 and result.url.path == "/crm/products/1"


def purchase_cell(card):
    row = next(r for r in re.findall(r"<tr>(.*?)</tr>", card.text, re.DOTALL) if "TEST-1" in r)
    return re.findall(r"<td>(.*?)</td>", row, re.DOTALL)[2]


def test_receipt_supplies_order_line_without_consuming_stock(crm, db_sessionmaker):
    add_product(crm)
    assert receipt(crm, qty=4, cost="71.25").status_code == 200
    oid = make_order(crm)
    result = line(crm, oid, product_id="1", cost="0")
    assert result.status_code == 200
    assert "Не указана" in purchase_cell(result)
    path = f"/crm/orders/{oid}/lines/1/receipt"
    assert f'href="{path}"' in purchase_cell(result)
    options = crm.get(path)
    assert options.status_code == 200 and "Накладная-1" in options.text and "71.25" in options.text
    receipt_form = re.search(
        r'<form method="post" class="panel" action="([^"]+)">(.*?)</form>', options.text, re.DOTALL
    )
    assert receipt_form and receipt_form[1] == path
    fields = dict(re.findall(r'<input[^>]* name="([^"]+)"[^>]* value="([^"]*)"', receipt_form[2]))
    assert 'name="movement_id" required' in receipt_form[2]
    selected = re.search(r'<option value="(\d+)">[^<]*Накладная-1', receipt_form[2])
    assert selected
    result = crm.post(receipt_form[1], data={**fields, "movement_id": selected[1]})
    assert result.status_code == 200 and "71.25" in purchase_cell(result)
    assert save(crm, oid, status="done").status_code == 200

    async def state(session):
        item = await session.scalar(select(OrderItem).where(OrderItem.order_id == oid))
        return item.supplier_price, item.supplier, (await session.get(Stock, (1, 1))).qty

    assert query(db_sessionmaker, state) == (Decimal("71.25"), "Под заказ", 4)


def choose(crm, oid, movement_id, item_id=1):
    return post(
        crm,
        f"/crm/orders/{oid}/lines/{item_id}/receipt",
        {"movement_id": movement_id, "version": version(crm, oid)},
    )


def test_open_receipt_cancelled_before_sale_requires_another_choice(crm):
    add_product(crm)
    oid = make_order(crm)
    line(crm, oid, product_id="1", cost="0")
    assert receipt(crm, qty=4, cost="71.25").status_code == 200
    assert choose(crm, oid, 1).status_code == 200
    assert (
        post(
            crm, "/crm/stock/1/correct", {"qty_1": 4, "version": 0, "reason": "Ошибка"}
        ).status_code
        == 200
    )
    assert save(crm, oid, status="shipped").status_code == 409
    assert choose(crm, oid, 1).status_code == 409
    assert receipt(crm, qty=4, cost="61.25").status_code == 200
    path = f"/crm/orders/{oid}/lines/1/receipt"
    assert f'href="{path}">Изменить приход' in purchase_cell(crm.get(f"/crm/orders/{oid}"))
    options = crm.get(path).text
    assert "61.25" in options and "71.25" not in options
    assert choose(crm, oid, 3).status_code == 200
    result = save(crm, oid, status="shipped")
    assert result.status_code == 200 and "61.25" in purchase_cell(result)


def test_closed_order_binds_only_receipt_available_at_original_sale(crm, db_sessionmaker):
    from datetime import UTC, datetime, timedelta

    from crm.models import Audit, OrderLineMeta, OrderMeta, ReturnCredit, StockDocument
    from tests.test_crm import form

    add_product(crm)
    oid = make_order(crm)
    assert line(crm, oid, product_id="1", cost="0", price="115").status_code == 200
    receipt(crm, qty=4, cost="71.25")
    assert save(crm, oid, status="done").status_code == 200
    receipt(crm, qty=1, cost="99")
    assert (
        post(
            crm, "/crm/stock/1/correct", {"qty_1": 4, "version": 0, "reason": "Ошибка"}
        ).status_code
        == 200
    )
    # В другой период уже приняли одну единицу, пока закупка ещё не была связана.
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 2}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    assert post(crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 0}).status_code == 200

    async def set_dates(s):
        sale = datetime.now(UTC) - timedelta(days=7)
        (await s.get(OrderMeta, oid)).completed_at = sale
        (await s.get(StockDocument, 1)).created_at = sale - timedelta(days=1)
        await s.commit()

    query(db_sessionmaker, set_dates)
    path = f"/crm/orders/{oid}/lines/1/receipt"
    options = crm.get(path)
    assert options.status_code == 200 and "71.25" in options.text and "99.00" not in options.text
    assert choose(crm, oid, 2).status_code == 409
    assert choose(crm, oid, 3).status_code == 409
    data = {**form(crm), "movement_id": "1", "version": version(crm, oid)}
    linked = crm.post(path, data=data)
    assert linked.status_code == 200 and "71.25" in purchase_cell(linked)
    assert crm.post(path, data=data).status_code == 200
    assert choose(crm, oid, 1).status_code == 409
    assert post(crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 1}).status_code == 200

    async def state(s):
        item = await s.get(OrderItem, 1)
        line_meta = await s.get(OrderLineMeta, 1)
        credits = (await s.scalars(select(ReturnCredit.cost).order_by(ReturnCredit.id))).all()
        audit = (
            await s.scalars(select(Audit.details).where(Audit.action == "order.line.cost_receipt"))
        ).one()
        return (
            item.supplier_price,
            item.qty,
            item.price,
            line_meta.cost_receipt_movement_id,
            credits,
            audit,
        )

    assert query(db_sessionmaker, state) == (
        0,
        2,
        115,
        1,
        [0, Decimal("71.25")],
        {"item_id": 1, "receipt_id": 1, "movement_id": 1, "unit_cost": "71.25"},
    )


def test_order_requires_exact_product_and_manager_selected_receipt(crm):
    add_product(crm)
    post(crm, "/crm/products", {"code": "TEST-1", "brand": "OTHER", "name": "Иной фильтр"})
    oid = make_order(crm)
    line(crm, oid, product_id="1", cost="0")
    receipt(crm, product_id=2, cost="87")
    receipt(crm, cost="0")
    receipt(crm, cost="55")
    post(crm, "/crm/warehouses", {"name": "Магазин"})
    post(
        crm,
        "/crm/stock",
        {
            "kind": "receipt",
            "warehouse_id": 2,
            "party_id": 1,
            "reference": "ПМ-9",
            "product_id": 1,
            "qty": 2,
            "cost": "62",
        },
    )
    assert choose(crm, oid, 1).status_code == 409
    assert choose(crm, oid, 2).status_code == 409
    options = crm.get(f"/crm/orders/{oid}/lines/1/receipt").text
    assert "55.00" in options and "62.00" in options and "ПМ-9" in options and "Магазин" in options
    assert "0.00" not in options and "87.00" not in options
    result = choose(crm, oid, 4)
    assert result.status_code == 200 and "62.00" in purchase_cell(result)
    # Отдельная ручная закупка заменяет связь. Сохранение цен защищено обычной версией.
    path = f"/crm/orders/{oid}/lines/1"
    result = post(
        crm,
        path,
        {"line_action": "prices", "price": "120", "cost": "68", "version": version(crm, oid)},
    )
    assert result.status_code == 200 and "Приход" not in purchase_cell(result)
    assert choose(crm, oid, 3).status_code == 409
    assert "68.00" in purchase_cell(save(crm, oid, status="done"))
    assert choose(crm, oid, 4).status_code == 409


def test_receipt_posted_after_sale_cannot_complete_old_cost(crm):
    add_product(crm)
    oid = make_order(crm)
    line(crm, oid, product_id="1", cost="0")
    assert save(crm, oid, status="done").status_code == 200
    assert receipt(crm, cost="71.25").status_code == 200
    assert choose(crm, oid, 1).status_code == 409


def test_clearing_catalog_cost_allows_explicit_receipt_selection(crm):
    post(crm, "/crm/products", {"code": "TEST-1", "brand": "TEST", "name": "Фильтр", "cost": "100"})
    receipt(crm, cost="71.25")
    oid = make_order(crm)
    # Отсутствующее поле старого клиента по-прежнему берёт закупку карточки.
    path = f"/crm/orders/{oid}/lines"
    previous = post(
        crm, path, {"product_id": 1, "qty": 1, "price": 120, "version": version(crm, oid)}
    )
    assert previous.status_code == 200 and "100.00" in purchase_cell(previous)
    new_order = make_order(crm)
    cleared = line(crm, new_order, product_id="1", cost="")
    assert cleared.status_code == 200 and "100.00" not in purchase_cell(cleared)
    assert choose(crm, new_order, 1, item_id=2).status_code == 200


def test_stock_source_requires_explicit_detach_of_linked_cost(crm, db_sessionmaker):
    add_product(crm)
    assert receipt(crm, qty=2, cost="60").status_code == 200
    assert receipt(crm, qty=2, cost="80").status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id="1", cost="0", warehouse_id="").status_code == 200
    assert choose(crm, oid, 1).status_code == 200
    path = f"/crm/orders/{oid}/lines/1"
    change = {"line_action": "source", "version": version(crm, oid), "warehouse_id": "1"}
    assert post(crm, path, change).status_code == 409
    card = crm.get(f"/crm/orders/{oid}")
    assert "Приход №1" in purchase_cell(card) and "60.00" in purchase_cell(card)
    assert 'name="detach_receipt"' in card.text
    changed = post(crm, path, {**change, "detach_receipt": "yes"})
    assert changed.status_code == 200 and "Приход №1" not in purchase_cell(changed)
    assert "60.00" not in purchase_cell(changed)
    assert choose(crm, oid, 1).status_code == 409
    closed = save(crm, oid, status="done")
    assert closed.status_code == 200 and "70.00" in purchase_cell(closed)
    assert query(db_sessionmaker, lambda s: s.get(Stock, (1, 1))).qty == 2
    assert "Накладная-1" in crm.get("/crm/stock/1").text


def change_source(crm, oid, warehouse, **values):
    return post(
        crm,
        f"/crm/orders/{oid}/lines/1",
        {
            "line_action": "source",
            "version": version(crm, oid),
            "warehouse_id": warehouse,
            **values,
        },
    )


def test_detaching_cancelled_receipt_drops_only_copied_cost(crm):
    add_product(crm)
    assert receipt(crm, qty=2, cost=60).status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="", price=100).status_code == 200
    assert choose(crm, oid, 1).status_code == 200
    correction = {"qty_1": 2, "version": 0, "reason": "Ошибка"}
    assert post(crm, "/crm/stock/1/correct", correction).status_code == 200
    assert change_source(crm, oid, "1", detach_receipt="yes").status_code == 200
    back = change_source(crm, oid, "")
    assert "Не указана" in purchase_cell(back) and "60.00" not in purchase_cell(back)
    assert receipt(crm, qty=2, cost=75).status_code == 200
    assert choose(crm, oid, 3).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert "Валовая прибыль;По всем строкам;;50.00" in crm.get("/crm/reports/export.csv").text


def test_source_round_trip_preserves_manual_purchase(crm):
    oid = make_order(crm)
    assert line(crm, oid, cost=37).status_code == 200
    assert change_source(crm, oid, "1", detach_receipt="yes").status_code == 200
    assert "37.00" in purchase_cell(change_source(crm, oid, ""))


def test_rejected_return_locks_composition_but_allows_replacing_bad_purchase(crm):
    add_product(crm)
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="", price=100).status_code == 200
    assert receipt(crm, qty=2, cost=60).status_code == 200
    assert choose(crm, oid, 1).status_code == 200
    assert save(crm, oid, status="new").status_code == 200
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    rejection = {"status": "rejected", "manager_comment": "Отозвана покупателем"}
    assert post(crm, "/crm/returns/1", rejection).status_code == 200
    correction = {"qty_1": 2, "version": 0, "reason": "Ошибка"}
    assert post(crm, "/crm/stock/1/correct", correction).status_code == 200
    assert save(crm, oid, status="shipped").status_code == 409
    assert receipt(crm, qty=2, cost=75).status_code == 200
    path = f"/crm/orders/{oid}/lines/1"
    for action in ("quantity", "prices", "delete"):
        values = {
            "version": version(crm, oid),
            "line_action": action,
            "qty": 7,
            "price": 5,
            "cost": 2,
        }
        assert post(crm, path, values).status_code == 409
    assert change_source(crm, oid, "1", detach_receipt="yes").status_code == 409
    assert "Изменить приход" in purchase_cell(crm.get(f"/crm/orders/{oid}"))
    assert crm.get(f"{path}/receipt").status_code == 200
    assert choose(crm, oid, 3).status_code == 200
    closed = save(crm, oid, status="shipped")
    assert closed.status_code == 200 and "75.00" in purchase_cell(closed)
    assert receipt(crm, qty=2, cost=90).status_code == 200
    assert choose(crm, oid, 4).status_code == 409
    assert "Валовая прибыль;По всем строкам;;50.00" in crm.get("/crm/reports/export.csv").text


def test_detaching_preserves_manual_override_even_if_old_link_survives(crm, db_sessionmaker):
    add_product(crm)
    assert receipt(crm, qty=2, cost=60).status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="").status_code == 200
    assert choose(crm, oid, 1).status_code == 200

    async def override(session):
        item = await session.get(OrderItem, 1)
        item.supplier_price = Decimal("37.00")
        await session.commit()

    query(db_sessionmaker, override)
    assert change_source(crm, oid, "1", detach_receipt="yes").status_code == 409
    card = change_source(crm, oid, "1", detach_receipt="yes", detach_cost="manual")
    assert card.status_code == 200 and "Приход" not in purchase_cell(card)
    assert "37.00" in purchase_cell(change_source(crm, oid, ""))


def test_old_link_requires_choice_before_removing_matching_price(crm, db_sessionmaker):
    add_product(crm)
    assert receipt(crm, qty=2, cost=60).status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="").status_code == 200
    assert choose(crm, oid, 1).status_code == 200

    async def old_link(session):
        item = await session.get(OrderItem, 1)
        item.supplier_price = Decimal("60.00")
        await session.commit()

    query(db_sessionmaker, old_link)
    card = crm.get(f"/crm/orders/{oid}")
    assert 'name="detach_cost"' in card.text
    assert change_source(crm, oid, "1", detach_receipt="yes").status_code == 409
    assert (
        change_source(crm, oid, "1", detach_receipt="yes", detach_cost="manual").status_code == 200
    )
    assert "60.00" in purchase_cell(change_source(crm, oid, ""))


def test_open_receipt_is_not_copied_until_sale(crm, db_sessionmaker):
    add_product(crm)
    assert receipt(crm, qty=2, cost=60).status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="").status_code == 200
    assert choose(crm, oid, 1).status_code == 200
    path = f"/crm/orders/{oid}/lines/1"
    values = {"version": version(crm, oid), "line_action": "prices", "price": 105, "cost": 60}
    updated = post(crm, path, values)
    assert updated.status_code == 200 and "Приход №1" in purchase_cell(updated)
    assert query(db_sessionmaker, lambda s: s.get(OrderItem, 1)).supplier_price == 0
    assert save(crm, oid, status="shipped").status_code == 200
    assert query(db_sessionmaker, lambda s: s.get(OrderItem, 1)).supplier_price == 60


def test_detaching_replaced_legacy_receipt_cannot_revive_first_cost(crm, db_sessionmaker):
    add_product(crm)
    assert receipt(crm, qty=2, cost=60).status_code == 200
    assert receipt(crm, qty=2, cost=75).status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="", price=100).status_code == 200
    assert choose(crm, oid, 1).status_code == 200

    async def old_link(session):
        item = await session.get(OrderItem, 1)
        item.supplier_price = Decimal("60.00")
        await session.commit()

    query(db_sessionmaker, old_link)
    linked = choose(crm, oid, 2)
    assert "75.00" in purchase_cell(linked)
    assert 'name="detach_cost"' in linked.text and "60.00" in linked.text
    assert change_source(crm, oid, "1", detach_receipt="yes").status_code == 409
    changed = change_source(crm, oid, "1", detach_receipt="yes", detach_cost="remove")
    assert changed.status_code == 200
    back = change_source(crm, oid, "")
    assert "Не указана" in purchase_cell(back) and "60.00" not in purchase_cell(back)
    assert choose(crm, oid, 2).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert "Валовая прибыль;По всем строкам;;50.00" in crm.get("/crm/reports/export.csv").text
