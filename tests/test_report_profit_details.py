"""Расшифровка неполной валовой прибыли через формы и экспорт CRM."""

import csv
from datetime import UTC, datetime

from sqlalchemy import select

from app.models import Order, OrderItem
from crm.models import OrderMeta, ReturnCredit
from tests import test_crm as fixtures
from tests.test_crm import line, make_order, post, query, save
from tests.test_crm_purchase_costs import add_product, choose
from tests.test_crm_stock_costs import purchase, sell

crm = fixtures.crm
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def test_unpriced_sale_return_reversal_and_explicit_free_receipt(crm, db_sessionmaker):
    add_product(crm)
    assert purchase(crm, "0").status_code == 200
    oid = make_order(crm)
    assert line(crm, oid, product_id=1, price=95, cost="").status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert post(crm, f"/orders/{oid}/return", {"reason": "Брак", "qty_1": 1}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    assert post(crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 0}).status_code == 200
    assert post(crm, "/crm/returns/1/credits/1/reverse", {"reason": "Ошибка"}).status_code == 200

    async def separate_days(session):
        from crm.models import StockDocument

        (await session.get(StockDocument, 1)).created_at = datetime(2026, 11, 1, tzinfo=UTC)
        (await session.get(OrderMeta, oid)).completed_at = datetime(2026, 11, 1, 21, tzinfo=UTC)
        for credit in await session.scalars(select(ReturnCredit)):
            credit.created_at = datetime(2026, 11, 1 + credit.id, 21, tzinfo=UTC)
        await session.commit()
        return (await session.get(Order, oid)).number

    number = query(db_sessionmaker, separate_days)
    for day, kind, amount in [
        (2, "Продажа", "190.00"),
        (3, "Возврат", "-95.00"),
        (4, "Сторно возврата", "95.00"),
    ]:
        params = {"from": f"2026-11-0{day}", "to": f"2026-11-0{day}"}
        html = crm.get("/crm/reports", params=params).text
        assert 'id="missing-costs"' in html
        assert f'href="/crm/orders/{oid}">{number}</a>' in html
        assert "TEST-1" in html and f"0{day}.11.2026" in html and kind in html
        assert "Не выбран приход" in html and f"{amount} ₽" in html
        export = crm.get("/crm/reports/export.csv", params=params).text
        rows = [
            r
            for r in csv.reader(export.splitlines(), delimiter=";")
            if r[0].startswith("Без закупки")
        ]
        assert len(rows) == 1 and rows[0][0] == f"Без закупки · {kind}"
        assert number in rows[0][1] and "TEST-1" in rows[0][1] and "Не выбран приход" in rows[0][1]
        assert rows[0][2:] == [params["from"], amount]

    # Совпадения артикула мало. После выбора бесплатного прихода все три строки известны.
    assert choose(crm, oid, 1).status_code == 200
    params = {"from": "2026-11-02", "to": "2026-11-04"}
    assert 'id="missing-costs"' not in crm.get("/crm/reports", params=params).text
    export = crm.get("/crm/reports/export.csv", params=params).text
    assert "Валовая прибыль;По всем строкам;;190.00" in export
    assert "Без закупки ·" not in export


def test_unknown_issue_has_distinct_reason_and_known_free_issue_is_hidden(crm):
    add_product(crm)
    assert purchase(crm, "").status_code == 200
    unpriced, _ = sell(crm)
    assert purchase(crm, "0").status_code == 200
    free, _ = sell(crm)
    html = crm.get("/crm/reports").text
    assert "Не определена себестоимость складского списания" in html
    assert f'href="/crm/orders/{unpriced}"' in html and f'href="/crm/orders/{free}"' not in html
    assert "Не выбран приход" not in html


def test_unpriced_rows_paged_and_escaped_with_full_csv(crm, db_sessionmaker):
    async def populate(session):
        session.add(
            Order(
                customer_id=1,
                number="DAP-1",
                status="shipped",
                total=101,
                created_at=datetime(2026, 11, 1, 9, tzinfo=UTC),
                items=[
                    OrderItem(
                        provider="demo",
                        brand="TEST",
                        code=f"<code>{i}",
                        supplier_price=0,
                        price=1,
                        qty=1,
                    )
                    for i in range(101)
                ],
            )
        )
        await session.commit()

    query(db_sessionmaker, populate)
    dates = "?from=2026-11-01&to=2026-11-01"
    page = crm.get("/crm/reports" + dates).text
    assert "Строк операций без закупки: 101" in page
    assert page.count('href="/crm/orders/1"') == 100
    assert "Не указана закупочная цена" in page
    assert "<code>" not in page and "&lt;code&gt;0" in page and "page=2" in page
    other = crm.get("/crm/reports" + dates + "&page=2").text
    assert other.count('href="/crm/orders/1"') == 1 and "&lt;code&gt;100" in other
    export = crm.get("/crm/reports/export.csv" + dates).text
    assert export.count("Без закупки · Продажа") == 101
