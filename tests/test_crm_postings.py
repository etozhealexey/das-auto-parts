"""Регрессии проведения документов и взаиморасчётов с тестовым покупателем."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import Order, Payment
from crm.finance import supplier_statement
from crm.models import CashAccount, OrderMeta, PrintDocument, Product, ReturnCredit, Stock
from tests import test_crm as fixtures
from tests.test_crm import (
    form,
    line,
    make_order,
    pay,
    post,
    query,
    receipt,
    save,
    settings,
    version,
)

crm = fixtures.crm
client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def actual(crm, oid):
    assert (
        post(crm, f"/orders/{oid}/return", {"reason": "Возврат покупки", "qty_1": "2"}).status_code
        == 200
    )
    return "/crm/returns/1"


def test_actual_return_and_reversal_cross_ledgers(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, qty="2", price="50", warehouse_id="1").status_code == 200
    assert receipt(crm, qty=2).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert pay(crm, order_id=str(oid)).status_code == 200
    page = actual(crm, oid)
    path = page + "/receive"
    assert post(crm, path, {"qty_1": "1", "version": "0"}).status_code == 409
    assert post(crm, page, {"status": "approved"}).status_code == 200
    assert "Фактический возврат" in crm.get(page).text

    async def state(s):
        from app.services.settlements import statement

        st = await s.get(Stock, (1, 1))
        cash = await s.get(CashAccount, 1)
        return st.qty, cash.balance, (await statement(s, 1))["balance"]

    assert query(db_sessionmaker, state) == (0, 100, 0)
    data = {**form(crm), "qty_1": 1, "version": 0, "restock": "yes"}
    assert crm.post(path, data=data).status_code == 200
    assert crm.post(path, data=data).status_code == 200
    assert post(crm, path, {"qty_1": 1, "version": 0}).status_code == 409
    assert query(db_sessionmaker, state) == (1, 100, -50)
    assert post(crm, path, {"qty_1": 2, "version": 1}).status_code == 409
    assert (
        post(crm, page + "/credits/1/reverse", {"reason": "Ошибочная приёмка"}).status_code == 200
    )
    assert post(crm, page + "/credits/1/reverse", {"reason": "Повтор"}).status_code == 409
    assert query(db_sessionmaker, state) == (0, 100, 0)
    assert post(crm, path, {"qty_1": 2, "version": 2, "restock": "yes"}).status_code == 200
    assert pay(crm, reference="Refund", kind="expense", order_id=str(oid)).status_code == 200
    assert query(db_sessionmaker, state) == (2, 0, 0)
    assert "Фактический возврат" in crm.get("/settlements").text
    year = datetime.now(UTC).year
    export = crm.get(f"/crm/reports/export.csv?from={year}-01-01&to={year}-12-31").text
    assert "Возврат продажи" in export and "-100.00" in export
    assert "Сторно возврата" in export and "Текущий баланс;ООО «Тест»;;0.00" in export
    # Проверяем атомарность сторно, если товар уже израсходован.
    adjust = {
        "kind": "adjustment",
        "warehouse_id": "1",
        "reference": "A",
        "product_id": "1",
        "qty": "-2",
        "cost": "0",
        "comment": "Списание",
    }
    assert post(crm, "/crm/stock", adjust).status_code == 200
    assert post(crm, page + "/credits/3/reverse", {"reason": "Нет товара"}).status_code == 409
    assert query(db_sessionmaker, state) == (0, 0, 0)


def test_receipt_correction_uses_original_debt_and_stock_average(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    receipt(crm, qty=10, cost="100")
    receipt(crm, qty=2, cost="40")
    path = "/crm/stock/1/correct"
    data = {**form(crm), "qty_1": "9", "version": "0", "reason": "Получена одна штука"}
    assert crm.post(path, data=data).status_code == 200
    assert crm.post(path, data=data).status_code == 200
    assert post(crm, path, {"qty_1": 2, "version": 3, "reason": "Лишние"}).status_code == 409

    async def state(s):
        stock = await s.get(Stock, (1, 1))
        return stock.qty, stock.value, (await supplier_statement(s, 1))["supplier_balance"]

    assert query(db_sessionmaker, state) == (3, Decimal(270), Decimal(180))
    year = datetime.now(UTC).year
    export = crm.get(f"/crm/reports/export.csv?from={year}-01-01&to={year}-12-31").text
    assert "Долг поставщику;ООО «Тест»;;180.00" in export
    assert "Накладная №1" in crm.get("/crm/stock/3").text


def test_order_visibility_last_line_and_stale_print(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid).status_code == 200
    assert save(crm, oid).status_code == 200
    old = version(crm, oid)
    assert (
        post(crm, f"/crm/orders/{oid}/lines/1", {"version": old, "action": "delete"}).status_code
        == 409
    )
    assert save(crm, oid, discount="10").status_code == 200
    settings(crm)
    path = f"/crm/orders/{oid}/documents"
    assert post(crm, path, {"kind": "invoice", "version": old}).status_code == 409
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(PrintDocument.id)))) == 0
    assert post(crm, path, {"kind": "invoice", "version": version(crm, oid)}).status_code == 200
    assert pay(crm, amount="180.02", order_id=str(oid)).status_code == 200
    assert save(crm, oid, status="draft").status_code == 409
    assert crm.get(f"/orders/{oid}").status_code == 200
    assert "180.02" in crm.get("/settlements").text


@pytest.mark.parametrize("kind", ["income", "expense", "transfer"])
def test_settlement_requires_party_and_cash_kind(crm, db_sessionmaker, kind):
    assert (
        post(
            crm,
            "/crm/money",
            {
                "kind": kind,
                "account_id": 1,
                "target_id": 2,
                "amount": 17,
                "settlement": "yes",
                "article": "Учёт",
                "reference": "D1",
            },
        ).status_code
        == 422
    )
    assert query(db_sessionmaker, lambda s: s.scalar(select(func.count(Payment.id)))) == 0
    assert (
        query(
            db_sessionmaker,
            lambda s: s.scalar(select(CashAccount.balance).where(CashAccount.id == 1)),
        )
        == 0
    )


def test_stale_directory_cards_preserve_price_archive_and_contact(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    path = "/crm/products/1"
    assert 'name="version" value="1"' in crm.get(path).text
    assert (
        post(crm, path, {"version": 1, "price": 12, "cost": 4, "name": "Архив"}).status_code == 200
    )
    assert (
        post(
            crm, path, {"version": 1, "price": 9, "cost": 1, "name": "Устарело", "active": "yes"}
        ).status_code
        == 409
    )

    async def product(s):
        p = await s.get(Product, 1)
        return p.name, p.price, p.active

    assert query(db_sessionmaker, product) == ("Архив", 12, False)
    path = "/crm/customers/1"
    assert 'name="version" value="0"' in crm.get(path).text
    assert (
        post(crm, path, {"version": 0, "name": "Покупатель", "phone": "10001"}).status_code == 200
    )
    assert (
        post(crm, path, {"version": 0, "name": "Старое имя", "phone": "20002"}).status_code == 409
    )
    assert "10001" in crm.get(path).text


def test_report_and_search_order_snapshot(crm, db_sessionmaker):
    oid = make_order(crm)
    line(crm, oid)
    save(crm, oid, status="done", phone="441234567890", contact_name="SpecialContact")
    for key in ["441234567890", "SpecialContact"]:
        assert f"CRM-{10000 + oid}" in crm.get("/crm/orders", params={"q": key}).text

    async def date_sale(s):
        (await s.get(Order, oid)).created_at = datetime(2026, 10, 1, tzinfo=UTC)
        (await s.get(OrderMeta, oid)).completed_at = datetime(2026, 11, 7, 6, tzinfo=UTC)
        await s.commit()

    query(db_sessionmaker, date_sale)
    csv = crm.get("/crm/reports/export.csv?from=2026-11-01&to=2026-11-30").text
    assert f"Продажа;CRM-{10000 + oid};2026-11-07;200.02" in csv


def test_report_profit_with_missing_cost_discount_and_returns(crm):
    oid = make_order(crm)
    assert line(crm, oid, qty=2, price=100, cost=40).status_code == 200
    assert line(crm, oid, code="UNKNOWN", qty=2, price=50, cost=0).status_code == 200
    assert save(crm, oid, discount=10, status="done").status_code == 200
    assert (
        post(
            crm,
            f"/orders/{oid}/return",
            {
                "reason": "Возврат",
                "qty_1": 1,
                "qty_2": 1,
            },
        ).status_code
        == 200
    )
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    assert (
        post(
            crm,
            "/crm/returns/1/receive",
            {
                "qty_1": 1,
                "qty_2": 1,
                "version": 0,
            },
        ).status_code
        == 200
    )
    # Сторно принятой позиции с известной закупкой возвращает её маржу.
    assert post(crm, "/crm/returns/1/credits/1/reverse", {"reason": "Ошибка"}).status_code == 200

    html = crm.get("/crm/reports").text
    assert "<strong>100.00 ₽</strong>" in html
    assert "Частичный расчёт" in html and "Строк операций без закупки: 2" in html
    assert "<strong>225.00 ₽</strong>" in html and "45.00 ₽" in html
    csv = crm.get("/crm/reports/export.csv").text
    assert "Валовая прибыль;Частичный расчёт;;100.00" in csv
    assert "Реализация без данных о закупке;Строк операций без закупки: 2;;45.00" in csv


def test_report_profit_with_no_sales_or_only_unknown_costs(crm):
    assert "Валовая прибыль;Нет продаж и возвратов;;0.00" in crm.get("/crm/reports/export.csv").text
    oid = make_order(crm)
    assert line(crm, oid, qty=1, price=17, cost=0).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    html = crm.get("/crm/reports").text
    assert "<strong>—</strong>" in html and "Нет данных о закупке" in html
    csv = crm.get("/crm/reports/export.csv").text
    assert "Валовая прибыль;Нет данных о закупке;;\r\n" in csv
    assert "Реализация без данных о закупке;Строк операций без закупки: 1;;17.00" in csv


def test_only_linked_receipt_restores_old_sale_return_and_reversal(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, qty=2, price=100, cost=0).status_code == 200
    assert receipt(crm, qty=2, cost=37).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    page = "/crm/returns/1"
    assert post(crm, page, {"status": "approved"}).status_code == 200
    assert post(crm, page + "/receive", {"qty_1": 1, "version": 0}).status_code == 200
    assert post(crm, page + "/credits/1/reverse", {"reason": "Ошибка"}).status_code == 200
    assert "Нет данных о закупке" in crm.get("/crm/reports").text

    link = f"/crm/orders/{oid}/lines/1/receipt"
    assert post(crm, link, {"version": version(crm, oid), "movement_id": 1}).status_code == 200

    async def separate_days(s):
        (await s.get(OrderMeta, oid)).completed_at = datetime(2026, 11, 1, 12, tzinfo=UTC)
        for credit in await s.scalars(select(ReturnCredit)):
            assert credit.cost == 0
            credit.created_at = datetime(2026, 11, 1 + credit.id, 12, tzinfo=UTC)
        await s.commit()

    query(db_sessionmaker, separate_days)
    for day, expected in [(1, "126.00"), (2, "-63.00"), (3, "63.00")]:
        date = f"2026-11-{day:02d}"
        csv = crm.get("/crm/reports/export.csv", params={"from": date, "to": date}).text
        assert f"Валовая прибыль;По всем строкам;;{expected}" in csv


def test_stock_profit_allocates_exact_cost_across_mixed_returns_and_periods(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, qty=1, price=100, warehouse_id=1).status_code == 200
    assert line(crm, oid, qty=2, price=100, warehouse_id=1).status_code == 200
    assert receipt(crm, qty=1, cost="0.01").status_code == 200
    assert receipt(crm, qty=2, cost="0.02").status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert (
        post(
            crm,
            f"/orders/{oid}/return",
            {
                "reason": "Возврат",
                "qty_1": 1,
                "qty_2": 2,
            },
        ).status_code
        == 200
    )
    page = "/crm/returns/1"
    assert post(crm, page, {"status": "approved"}).status_code == 200
    assert post(crm, page + "/receive", {"qty_1": 1, "version": 0}).status_code == 200
    for v in (1, 2):
        assert (
            post(crm, page + "/receive", {"qty_2": 1, "version": v, "restock": "yes"}).status_code
            == 200
        )
    assert post(crm, page + "/credits/1/reverse", {"reason": "Ошибка"}).status_code == 200
    assert post(crm, page + "/receive", {"qty_1": 1, "version": 4}).status_code == 200

    async def separate_days(s):
        (await s.get(OrderMeta, oid)).completed_at = datetime(2026, 11, 1, 12, tzinfo=UTC)
        for credit in await s.scalars(select(ReturnCredit)):
            credit.created_at = datetime(2026, 11, 1 + credit.id, 12, tzinfo=UTC)
        await s.commit()

    query(db_sessionmaker, separate_days)
    # Списано 0,05. По дням возвращены 0,02 / 0,02 / 0,01.
    # Четвёртое событие сторнирует именно первые 0,02.
    for day, expected in enumerate(["299.95", "-99.98", "-99.98", "-99.99", "99.98", "-99.98"], 1):
        date = f"2026-11-{day:02d}"
        csv = crm.get("/crm/reports/export.csv", params={"from": date, "to": date}).text
        assert f"Валовая прибыль;По всем строкам;;{expected}" in csv
    csv = crm.get("/crm/reports/export.csv?from=2026-11-01&to=2026-11-06").text
    assert "Валовая прибыль;По всем строкам;;0.00" in csv


def test_return_to_stock_restores_fractional_issue_value(crm, db_sessionmaker):
    oid = make_order(crm)
    assert line(crm, oid, qty="3", warehouse_id="1").status_code == 200
    assert receipt(crm, qty=1, cost="0.01").status_code == 200
    assert receipt(crm, qty=2, cost="0.02").status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert "<strong>299.98 ₽</strong>" in crm.get("/crm/reports").text
    assert (
        post(crm, f"/orders/{oid}/return", {"reason": "Полный возврат", "qty_1": 3}).status_code
        == 200
    )
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    path = "/crm/returns/1/receive"
    assert post(crm, path, {"qty_1": 1, "version": 0, "restock": "yes"}).status_code == 200
    assert post(crm, path, {"qty_1": 2, "version": 1, "restock": "yes"}).status_code == 200

    async def stock_value(s):
        return (await s.get(Stock, (1, 1))).value

    assert query(db_sessionmaker, stock_value) == Decimal("0.05")


@pytest.mark.parametrize(
    "original_cost,new_qty,new_cost,consume,allowed",
    [
        (20, 1, 100, 0, True),  # другая партия дороже возврата
        (20, 1, 100, 1, False),  # нулевое количество оставило бы на складе 40 рублей
        (100, 2, 1, 1, False),  # стоимость остатка ниже стоимости принятой единицы
    ],
)
def test_return_reversal_preserves_original_stock_value(
    crm, db_sessionmaker, original_cost, new_qty, new_cost, consume, allowed
):
    from crm.models import ReturnCredit, StockDocument, StockMovement

    oid = make_order(crm)
    assert line(crm, oid, qty="1", warehouse_id="1").status_code == 200
    assert receipt(crm, qty=1, cost=str(original_cost)).status_code == 200
    assert save(crm, oid, status="done").status_code == 200
    assert receipt(crm, qty=new_qty, cost=str(new_cost)).status_code == 200
    assert post(crm, f"/orders/{oid}/return", {"reason": "Возврат", "qty_1": 1}).status_code == 200
    assert post(crm, "/crm/returns/1", {"status": "approved"}).status_code == 200
    assert (
        post(
            crm, "/crm/returns/1/receive", {"qty_1": 1, "version": 0, "restock": "yes"}
        ).status_code
        == 200
    )
    if consume:
        adjustment = {
            "kind": "adjustment",
            "warehouse_id": 1,
            "reference": "Инвентаризация",
            "product_id": 1,
            "qty": -consume,
            "cost": "0",
            "comment": "Списание",
        }
        assert post(crm, "/crm/stock", adjustment).status_code == 200

    async def ledger(s):
        stock = await s.get(Stock, (1, 1))
        docs = (
            await s.execute(
                select(StockDocument.kind, StockMovement.qty, StockMovement.value)
                .join(StockMovement, StockMovement.document_id == StockDocument.id)
                .order_by(StockDocument.id)
            )
        ).all()
        credits = (
            await s.execute(
                select(ReturnCredit.qty, ReturnCredit.stock_basis).order_by(ReturnCredit.id)
            )
        ).all()
        return stock.qty, stock.value, docs, credits

    before = query(db_sessionmaker, ledger)
    response = post(crm, "/crm/returns/1/credits/1/reverse", {"reason": "Ошибочная приёмка"})
    after = query(db_sessionmaker, ledger)
    if allowed:
        assert response.status_code == 200
        assert after == (
            new_qty,
            new_qty * new_cost,
            [*before[2], ("return_reversal", -1, -original_cost)],
            [(1, original_cost), (-1, -original_cost)],
        )
    else:
        assert response.status_code == 409
        assert after == before
