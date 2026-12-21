"""Полнота оценки складских остатков, отгрузок и возвратов в CRM."""

import pytest

from tests import test_crm as fixtures
from tests.test_crm import line, make_order, post, receipt, save
from tests.test_crm_purchase_costs import add_product, choose, purchase_cell

crm = fixtures.crm
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def purchase(crm, cost, qty=1, **values):
    return post(
        crm,
        "/crm/stock",
        {
            "kind": "receipt",
            "warehouse_id": 1,
            "party_id": 1,
            "reference": "Поставка",
            "product_id": 1,
            "qty": qty,
            "cost": cost,
            "cost_input": "explicit",
            **values,
        },
    )


def sell(crm, qty=1):
    oid = make_order(crm)
    assert (
        line(crm, oid, product_id=1, qty=qty, price=100, cost=99, warehouse_id=1).status_code == 200
    )
    card = save(crm, oid, status="done")
    assert card.status_code == 200
    return oid, card


def report(crm):
    export = crm.get("/crm/reports/export.csv")
    assert export.status_code == 200
    return export.text


def test_new_stock_form_does_not_invent_zero_cost(crm):
    import re

    html = crm.get("/crm/stock/new?kind=receipt").text
    assert 'name="cost_input" value="explicit"' in html
    field = re.search(r'<input name="cost"[^>]+>', html)[0]
    assert 'value="0"' not in field and "required" not in field


@pytest.mark.parametrize("price", ["", "0"])
def test_free_and_unknown_costs_are_distinct_through_sale_return_and_reversal(crm, price):
    add_product(crm)
    incoming = purchase(crm, price)
    assert incoming.status_code == 200
    assert ("Закупка не указана" in incoming.text) == (price == "")
    assert ("Стоимость не определена" in crm.get("/crm/stock").text) == (price == "")
    oid, card = sell(crm)
    assert ("Не указана" in purchase_cell(card)) == (price == "")
    expected = "Нет данных о закупке;;" if price == "" else "По всем строкам;;100.00"
    assert f"Валовая прибыль;{expected}" in report(crm)
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    received = post(crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 0, "restock": "yes"})
    assert received.status_code == 200
    assert ("Стоимость не определена" in crm.get("/crm/stock").text) == (price == "")
    if price == "":
        assert "Строк операций без закупки: 2;;0.00" in report(crm)
    else:
        assert "Валовая прибыль;По всем строкам;;0.00" in report(crm)
    assert post(crm, "/crm/returns/1/credits/1/reverse", {"reason": "Ошибка"}).status_code == 200
    assert f"Валовая прибыль;{expected}" in report(crm)
    assert "Стоимость не определена" not in crm.get("/crm/stock").text


def test_legacy_zero_receipt_and_mixed_stock_do_not_create_fictitious_margin(crm):
    add_product(crm)
    assert receipt(crm, qty=1, cost="0").status_code == 200
    assert purchase(crm, "60", qty=2).status_code == 200
    assert "Стоимость не определена" in crm.get("/crm/reports").text
    _, card = sell(crm)
    assert "Не указана" in purchase_cell(card)
    assert "Нет данных о закупке" in report(crm)
    assert "Стоимость не определена" in crm.get("/crm/stock").text
    sell(crm, qty=2)
    assert "Строк операций без закупки: 2;;300.00" in report(crm)
    assert purchase(crm, "70").status_code == 200
    sell(crm)
    assert "Валовая прибыль;Частичный расчёт;;30.00" in report(crm)


def test_correcting_an_unknown_receipt_restores_only_known_stock_value(crm):
    add_product(crm)
    assert purchase(crm, "", qty=2).status_code == 200
    assert purchase(crm, "60", qty=2).status_code == 200
    assert purchase(crm, "0").status_code == 200
    path = "/crm/stock/1/correct"
    assert post(crm, path, {"qty_1": 1, "version": 0, "reason": "Ошибка"}).status_code == 200
    assert "Стоимость не определена" in crm.get("/crm/stock").text
    assert post(crm, path, {"qty_1": 1, "version": 4, "reason": "Ошибка"}).status_code == 200
    assert "Стоимость не определена" not in crm.get("/crm/stock").text
    sell(crm, qty=3)
    assert "Валовая прибыль;По всем строкам;;180.00" in report(crm)
    assert "Долг поставщику;ООО «Тест»;;120.00" in report(crm)


def test_explicit_free_receipt_can_supply_only_the_selected_order_line(crm):
    add_product(crm)
    assert purchase(crm, "").status_code == 200
    assert purchase(crm, "0").status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, cost="", price=100).status_code == 200
    assert choose(crm, oid, 1).status_code == 409
    assert choose(crm, oid, 2).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert "Валовая прибыль;По всем строкам;;200.00" in report(crm)
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    assert post(crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 0}).status_code == 200
    assert "Валовая прибыль;По всем строкам;;100.00" in report(crm)


def test_migration_preserves_money_and_tracks_mixed_legacy_movements():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    revision = ScriptDirectory("alembic").get_revision("f10costknown")
    assert revision is not None
    with create_engine("sqlite://").begin() as connection:
        connection.execute(
            text("""
            CREATE TABLE crm_stock_documents (
                id integer primary key, warehouse_id integer, kind text, order_id integer
            )
        """)
        )
        connection.execute(
            text("""
            CREATE TABLE crm_stock_movements (
                id integer primary key, document_id integer, product_id integer, qty integer, value numeric
            )
        """)
        )
        connection.execute(
            text("""
            CREATE TABLE crm_stock (
                warehouse_id integer, product_id integer, qty integer, value numeric,
                PRIMARY KEY (warehouse_id, product_id)
            )
        """)
        )
        connection.execute(
            text("""
            INSERT INTO crm_stock_documents VALUES
              (1,1,'receipt',NULL), (2,1,'receipt',NULL), (3,1,'issue',15),
              (4,1,'issue',16), (5,1,'receipt',NULL), (6,1,'return',15)
        """)
        )
        connection.execute(
            text("""
            INSERT INTO crm_stock_movements VALUES
              (1,1,1,1,0), (2,2,1,2,120), (3,3,1,-1,-40), (4,4,1,-2,-80),
              (5,5,1,1,60), (6,6,1,1,40), (7,1,2,2,0), (8,2,2,1,45),
              (9,1,3,3,57), (10,2,4,2,0), (11,4,4,-2,0), (12,5,4,2,30)
        """)
        )
        connection.execute(
            text("""
            INSERT INTO crm_stock VALUES (1,1,2,100), (1,2,3,45), (1,3,3,57), (1,4,2,30)
        """)
        )
        stock = text(
            "SELECT warehouse_id, product_id, qty, value FROM crm_stock ORDER BY product_id"
        )
        movements = text("SELECT id, qty, value FROM crm_stock_movements ORDER BY id")
        before = (connection.execute(stock).all(), connection.execute(movements).all())
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.upgrade()
            known = connection.scalars(
                text("SELECT id FROM crm_stock_movements WHERE cost_known ORDER BY id")
            ).all()
            assert known == [2, 5, 8, 9, 12]
            missing = connection.scalars(
                text("SELECT unpriced_qty FROM crm_stock ORDER BY product_id")
            ).all()
            assert missing == [None, 2, 0, 0]
            assert before == (connection.execute(stock).all(), connection.execute(movements).all())
            revision.module.downgrade()
            assert "unpriced_qty" not in {
                c["name"] for c in inspect(connection).get_columns("crm_stock")
            }
            assert "cost_known" not in {
                c["name"] for c in inspect(connection).get_columns("crm_stock_movements")
            }
            assert before == (connection.execute(stock).all(), connection.execute(movements).all())


def test_report_marks_missing_purchase_until_receipt_is_fully_corrected(crm):
    add_product(crm)
    assert purchase(crm, "", qty=2).status_code == 200
    assert purchase(crm, "0").status_code == 200
    assert purchase(crm, "50").status_code == 200
    notice = "В сумму вошли только закупки с известной ценой"
    assert "Долг поставщику;ООО «Тест»;;50.00" not in report(crm)
    assert "Долг поставщику (цена не указана);ООО «Тест»;;" in report(crm)
    assert "Закупки (только с известной ценой);;;50.00" in report(crm)
    assert "Долг поставщику не определён" in crm.get("/crm/customers/1").text
    assert notice in crm.get("/crm/reports").text
    correction = {"qty_1": 2, "version": 0, "reason": "Ошибка"}
    corrected = post(crm, "/crm/stock/1/correct", correction)
    assert corrected.status_code == 200
    assert "изменение расчётов с поставщиком не определено" in corrected.text
    assert notice not in crm.get("/crm/reports").text
    assert "Долг поставщику;ООО «Тест»;;50.00" in report(crm)
    assert "Долг поставщику не определён" not in crm.get("/crm/customers/1").text


def test_reversing_mixed_return_restores_preexisting_known_stock(crm):
    add_product(crm)
    assert purchase(crm, "").status_code == 200
    assert purchase(crm, "60").status_code == 200
    oid, _ = sell(crm, qty=2)
    assert purchase(crm, "70").status_code == 200
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    received = post(crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 0, "restock": "yes"})
    assert received.status_code == 200
    assert "Стоимость не определена" in crm.get("/crm/stock").text
    assert post(crm, "/crm/returns/1/credits/1/reverse", {"reason": "Ошибка"}).status_code == 200
    assert "Стоимость не определена" not in crm.get("/crm/stock").text
    sell(crm)
    assert "Валовая прибыль;Частичный расчёт;;30.00" in report(crm)
