"""Регистрация, вход, корзина и оформление заказа через HTTP на SQLite в памяти."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db import Base, get_session
from app.main import app
from app.models import CartItem, Customer, Order, PriceOffer
from app.rate_limit import RateLimit
from app.services import supplier_orders
from app.services.auth import hash_password
from app.services.pricing.base import Offer, PriceProviderError
from app.services.pricing.policy import PricePolicy
from app.services.pricing.service import PricingService
from crm.main import app as crm_app
from crm.models import CashAccount, Organization, Warehouse
from tests.helpers import shop_post

OFFER_KEY = "offer-toyota-1"
SUPPLIER_PRICE = Decimal("2037.38")


@pytest.fixture
def db_sessionmaker():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def prepare():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            session.add_all([Warehouse(id=1,name="Основной склад"), CashAccount(id=1,name="Наличные",balance=0), CashAccount(id=2,name="Карта",balance=0), CashAccount(id=3,name="Банк",balance=0), Organization(id=1,data={},version=1)])
            session.add(
                Customer(
                    name="ООО «Тест»", initials="ТС", email="demo@test.ru", password_hash=hash_password("demo1234"),
                    contact_name="Юрий", phone="+79001234567", inn="7811000000",
                )
            )
            session.add(
                PriceOffer(
                    provider="demo", query_code="0446533471", brand="TOYOTA", code="0446533471",
                    name="Колодки", price=SUPPLIER_PRICE, currency="RUB", amount=8, is_stock=False,
                    supplier="Партнёр Авто-Евро", offer_key=OFFER_KEY,
                    delivery_time=datetime(2026, 10, 31, 9, 0, tzinfo=UTC), fetched_at=datetime.now(UTC),
                )
            )
            await session.commit()

    try:
        asyncio.run(prepare())
        yield factory
    finally:
        asyncio.run(engine.dispose())


@pytest.fixture
def checkout_provider():
    class Provider:
        name = "demo"

        def __init__(self):
            self.calls = []
            self.error = False
            self.offers = [Offer(
                brand="TOYOTA", code="0446533471", price=float(SUPPLIER_PRICE),
                amount=8, offer_key=OFFER_KEY,
                delivery_time=datetime(2026, 10, 31, 9, 0, tzinfo=UTC),
            )]

        async def search_items(self, brand, code, with_crosses=True):
            self.calls.append((brand, code, with_crosses))
            if self.error:
                raise PriceProviderError("private supplier error")
            return self.offers

    return Provider()


@pytest.fixture
def client(db_sessionmaker, monkeypatch, checkout_provider):
    async def override_session():
        async with db_sessionmaker() as session:
            yield session

    monkeypatch.setattr("app.routers.auth.auth_attempts", RateLimit(10, 60))
    app.dependency_overrides[get_session] = override_session
    crm_app.dependency_overrides[get_session] = override_session
    pricing = PricingService(checkout_provider, timedelta(minutes=30), PricePolicy())
    monkeypatch.setattr("app.routers.cart.get_pricing_service", lambda: pricing)
    # фоновая отправка поставщику открывает свою сессию — направляем её в ту же тестовую базу
    monkeypatch.setattr(supplier_orders, "SessionLocal", db_sessionmaker)
    async def gateway(scope, receive, send):
        target = crm_app if scope.get("path", "").startswith("/crm") else app
        await target(scope, receive, send)

    with TestClient(gateway) as c:
        yield c
    app.dependency_overrides.clear()
    crm_app.dependency_overrides.clear()


def add(client, key=OFFER_KEY, qty=1, provider="demo"):
    return shop_post(
        client, "/cart/add", json={"provider": provider, "offer_key": key, "qty": qty},
        headers={"Accept": "application/json"},
    )


def test_anonymous_cart_add_count_and_markup(client):
    assert client.get("/api/v1/cart/count").json() == {"count": 0}
    r = add(client, qty=2)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["count"] == 2
    assert r.json()["items"][0]["qty"] == 2
    r = add(client, qty=1)  # то же предложение — количество складывается
    assert r.json()["count"] == 3
    page = client.get("/cart")
    assert page.status_code == 200
    assert "2 342.99 ₽" in page.text  # 2037.38 × 1.15 = 2342.99, копейки видны
    assert "7 028.97 ₽" in page.text  # 3 шт.
    assert "Поставщик" not in page.text and "Партнёр Авто-Евро" not in page.text


def test_add_unknown_offer_is_409(client):
    r = add(client, key="nope")
    assert r.status_code == 409
    assert "устарело" in r.json()["detail"]


def test_add_rejects_bad_qty(client):
    assert add(client, qty=0).status_code == 422
    assert add(client, qty=1000).status_code == 422


def test_checkout_requires_login_and_keeps_cart_after_login(client, db_sessionmaker):
    add(client, qty=2)
    r = client.get("/checkout", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=%2Fcheckout")

    r = shop_post(client, "/login", data={"email": "DEMO@test.ru", "password": "wrong", "next": "/checkout"})
    assert r.status_code == 401

    r = shop_post(
        client, "/login", data={"email": "DEMO@test.ru", "password": "demo1234", "next": "/checkout"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/checkout"
    assert client.get("/api/v1/cart/count").json() == {"count": 2}  # корзина переехала к клиенту

    r = shop_post(
        client, "/checkout",
        data={"delivery_method": "delivery", "address": "", "contact_name": "Юрий", "phone": "+79001234567"},
    )
    assert r.status_code == 400 and "Укажите адрес доставки" in r.text

    r = shop_post(
        client, "/checkout",
        data={"delivery_method": "delivery", "address": "Санкт-Петербург, Тестовая улица, 1", "contact_name": "Юрий", "phone": "+79001234567", "comment": "срочно"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("/orders/") and location.endswith("?created=1")

    detail = client.get(location)
    assert detail.status_code == 200
    assert "DAP-10001" in detail.text and "В работе" in detail.text
    # фоновая отправка поставщику отработала после ответа; локально выключена настройкой
    assert "В работе" in detail.text and "SUPPLIER_ORDERS_ENABLED" not in detail.text
    assert "4 685.98 ₽" in detail.text  # 2 × 2342.99 = 4685.98
    assert "Поставщик" not in detail.text and "Партнёр Авто-Евро" not in detail.text
    assert client.get("/api/v1/cart/count").json() == {"count": 0}
    assert client.get("/checkout", follow_redirects=False).headers["location"] == "/cart"

    async def supplier_status():
        async with db_sessionmaker() as session:
            order = await session.get(Order, int(location.split("/")[2].split("?")[0]))
            return order.supplier_status, order.supplier_message

    status, message = asyncio.run(supplier_status())
    assert status == "disabled" and "SUPPLIER_ORDERS_ENABLED" in message


def test_register_logs_in_and_rejects_duplicate_email(client):
    form = {
        "company": "ООО «Новый сервис»", "inn": "7800000001", "contact_name": "Анна", "email": "new@test.ru",
        "phone": "+7 (900) 000-00-00", "password": "password1", "password2": "password1", "next": "/garage",
    }
    r = shop_post(client, "/register", data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/garage"
    assert client.get("/garage").status_code == 200  # уже залогинен
    header = client.get("/").text
    assert "Анна" in header and "Выйти" in header

    shop_post(client, "/logout")
    r = shop_post(client, "/register", data=form)
    assert r.status_code == 400 and "уже зарегистрирован" in r.text


def test_order_detail_is_private(client, db_sessionmaker):
    import asyncio

    async def make_other_order():
        async with db_sessionmaker() as session:
            other = Customer(name="Чужой", initials="ЧЖ", email="other@test.ru", password_hash=hash_password("x" * 8))
            session.add(other)
            await session.flush()
            session.add(Order(customer_id=other.id, number="DAP-99999", status="new", total=1))
            await session.commit()

    asyncio.run(make_other_order())
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert client.get("/orders/1").status_code == 404


def test_protected_pages_redirect_to_login(client):
    for path in ("/garage", "/estimates", "/orders"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login?next="), path


def test_login_next_only_internal(client):
    r = shop_post(
        client, "/login", data={"email": "demo@test.ru", "password": "demo1234", "next": "https://evil.example"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/"


CHECKOUT_FORM = {"delivery_method": "delivery", "address": "Санкт-Петербург, Тестовая улица, 1", "contact_name": "Юрий", "phone": "+79001234567"}


def prepare_checkout(client, qty=2):
    add(client, qty=qty)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})


def order_count(factory):
    from sqlalchemy import func, select

    async def count():
        async with factory() as session:
            return await session.scalar(select(func.count(Order.id)))
    return asyncio.run(count())


def test_checkout_price_change_requires_new_confirmation(client, checkout_provider, db_sessionmaker):
    prepare_checkout(client)
    checkout_provider.offers[0].price = 2100.01
    response = shop_post(client, "/checkout", data={**CHECKOUT_FORM, "comment": "Сохранить комментарий"})
    assert response.status_code == 409
    assert "2342.99 ₽ на 2415.01 ₽" in response.text
    assert "4830.02 ₽" in response.text
    assert "Сохранить комментарий" in response.text
    assert order_count(db_sessionmaker) == 0
    assert client.get("/api/v1/cart/count").json()["count"] == 2
    response = shop_post(client, "/checkout", data=CHECKOUT_FORM, follow_redirects=False)
    assert response.status_code == 303
    assert len(checkout_provider.calls) == 2
    assert all(call[2] is False for call in checkout_provider.calls)

    async def amounts():
        from sqlalchemy import select
        async with db_sessionmaker() as session:
            order = await session.scalar(select(Order))
            return order.total
    assert asyncio.run(amounts()) == Decimal("4830.02")


@pytest.mark.parametrize("kind", ["shortage", "missing", "packing", "currency", "error", "wrong_brand"])
def test_checkout_blocks_invalid_offers(client, checkout_provider, db_sessionmaker, kind):
    prepare_checkout(client)
    if kind == "shortage":
        checkout_provider.offers[0].amount = 1
    elif kind == "missing":
        checkout_provider.offers[0].offer_key = "different-warehouse"
    elif kind == "packing":
        checkout_provider.offers[0].packing = 3
    elif kind == "currency":
        checkout_provider.offers[0].currency = "USD"
    elif kind == "wrong_brand":
        checkout_provider.offers[0].brand = "OTHER"
    else:
        checkout_provider.error = True
    response = shop_post(client, "/checkout", data=CHECKOUT_FORM)
    assert response.status_code == (503 if kind == "error" else 409)
    assert "Заказ пока не оформлен" in response.text
    assert "private supplier error" not in response.text
    assert order_count(db_sessionmaker) == 0
    assert client.get("/api/v1/cart/count").json()["count"] == 2


def test_checkout_delivery_change_requires_confirmation(client, checkout_provider, db_sessionmaker):
    prepare_checkout(client)
    checkout_provider.offers[0].delivery_time += timedelta(days=2)
    response = shop_post(client, "/checkout", data=CHECKOUT_FORM)
    assert response.status_code == 409
    assert "новый срок поставки" in response.text
    assert order_count(db_sessionmaker) == 0
    assert shop_post(client, "/checkout", data=CHECKOUT_FORM, follow_redirects=False).status_code == 303


def test_checkout_changed_provider_is_blocked(client, checkout_provider, db_sessionmaker):
    prepare_checkout(client)
    checkout_provider.name = "other"
    assert shop_post(client, "/checkout", data=CHECKOUT_FORM).status_code == 409
    assert checkout_provider.calls == []
    assert order_count(db_sessionmaker) == 0


def test_checkout_error_keeps_original_cart_prices(client, checkout_provider, db_sessionmaker):
    prepare_checkout(client)
    checkout_provider.error = True
    assert shop_post(client, "/checkout", data=CHECKOUT_FORM).status_code == 503

    async def price():
        from sqlalchemy import select
        async with db_sessionmaker() as session:
            item = await session.scalar(select(CartItem))
            return item.price
    assert asyncio.run(price()) == Decimal("2342.99")
    checkout_provider.error = False
    assert shop_post(client, "/checkout", data=CHECKOUT_FORM, follow_redirects=False).status_code == 303


def test_cart_state_and_json_quantity_changes(client):
    response = client.get("/api/v1/cart")
    assert response.json() == {"count": 0, "items": []}
    assert response.headers["cache-control"] == "private, no-store"
    item = add(client, qty=2).json()["items"][0]
    assert item == {"id": item["id"], "provider": "demo", "offer_key": OFFER_KEY, "qty": 2}
    assert client.get("/api/v1/cart").json() == {"count": 2, "items": [item]}
    response = shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 4})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "count": 4, "items": [{**item, "qty": 4}]}
    assert client.get("/api/v1/cart").json()["items"][0]["qty"] == 4
    response = shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": 0})
    assert response.json() == {"ok": True, "count": 0, "items": []}
    assert client.get("/api/v1/cart").json() == {"count": 0, "items": []}
    assert add(client).json()["items"][0]["qty"] == 1


@pytest.mark.parametrize("qty", [-1, 1000, "bad", 1.5, None])
def test_json_quantity_rejects_invalid_value_without_changing_cart(client, qty):
    item = add(client, qty=2).json()["items"][0]
    response = shop_post(client, "/cart/update", json={"item_id": item["id"], "qty": qty})
    assert response.status_code == 422
    assert client.get("/api/v1/cart").json()["items"] == [item]


def test_quantity_form_still_redirects_to_cart(client):
    item = add(client).json()["items"][0]
    response = shop_post(client, "/cart/update", data={"item_id": item["id"], "qty": 3}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/cart"
    assert client.get("/api/v1/cart").json()["items"][0]["qty"] == 3


def test_cart_state_and_quantity_are_private_between_anonymous_sessions(client):
    item = add(client, qty=2).json()["items"][0]
    with TestClient(app) as other:
        assert other.get("/api/v1/cart").json() == {"count": 0, "items": []}
        for qty in (0, 4):
            assert shop_post(other, "/cart/update", json={"item_id": item["id"], "qty": qty}).status_code == 404
    assert client.get("/api/v1/cart").json()["items"] == [item]


def test_cart_state_follows_login_merge_and_logout(client):
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    own = add(client, qty=2).json()["items"][0]
    shop_post(client, "/logout")
    assert client.get("/api/v1/cart").json()["items"] == []
    assert shop_post(client, "/cart/update", json={"item_id": own["id"], "qty": 0}).status_code == 404
    add(client, qty=3)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    assert client.get("/api/v1/cart").json()["items"] == [{**own, "qty": 5}]


def test_missing_guest_token_cannot_change_registered_customer_cart(client, db_sessionmaker):
    from app.services.cart import CartError, set_qty

    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    item = add(client, qty=2).json()["items"][0]

    async def attempt():
        async with db_sessionmaker() as session:
            with pytest.raises(CartError, match="Позиция не найдена"):
                await set_qty(session, None, None, item["id"], 0)
    asyncio.run(attempt())
    assert client.get("/api/v1/cart").json()["items"] == [item]


def test_add_uses_latest_exact_offer_and_provider(client, db_sessionmaker):
    async def prepare():
        async with db_sessionmaker() as session:
            now = datetime.now(UTC)
            for provider, key, price, delta in [
                ("demo", OFFER_KEY, Decimal(3000), 1),
                ("demo", OFFER_KEY + "-different", Decimal(1), 1),
                ("other", OFFER_KEY, Decimal(2), 3),
            ]:
                session.add(PriceOffer(
                    provider=provider, query_code="OTHER-QUERY", brand="TOYOTA", code="0446533471",
                    price=price, currency="RUB", amount=8, offer_key=key,
                    fetched_at=now + timedelta(minutes=delta),
                ))
            await session.commit()
    asyncio.run(prepare())
    assert add(client).status_code == 200
    async def check():
        from sqlalchemy import select
        async with db_sessionmaker() as session:
            item = await session.scalar(select(CartItem))
            assert item.price == Decimal("3450.00")
            assert item.offer_key == OFFER_KEY and item.provider == "demo"
    asyncio.run(check())


def test_checkout_only_delivery_and_address_is_required(client, db_sessionmaker):
    prepare_checkout(client)
    html = client.get("/checkout").text
    assert "Самовывоз" not in html and 'value="pickup"' not in html
    assert 'name="address"' in html and 'name="delivery_method" value="delivery"' in html
    for changes in ({"delivery_method": "pickup"}, {"address": ""}, {"address": "    "}):
        response = shop_post(client, "/checkout", data={**CHECKOUT_FORM, **changes})
        assert response.status_code == 400
    assert order_count(db_sessionmaker) == 0
    assert client.get("/api/v1/cart").json()["count"] == 2


def test_missing_offer_has_direct_link_without_changing_cart(client, checkout_provider, db_sessionmaker):
    prepare_checkout(client)
    checkout_provider.offers.clear()
    response = shop_post(client, "/checkout", data={**CHECKOUT_FORM, "comment": "Не терять"})
    assert response.status_code == 409
    assert 'href="/search?q=0446533471&amp;mode=article&amp;refresh=1"' in response.text
    assert "К предложениям: TOYOTA 0446533471" in response.text
    assert "Не терять" in response.text
    assert order_count(db_sessionmaker) == 0
    assert client.get("/api/v1/cart").json()["count"] == 2


def test_contacts_and_header_have_no_pickup_or_shipping_schedule(client):
    html = client.get("/contacts").text
    for removed in ("График отгрузок", "Пункт выдачи", "пункт выдачи", "пунктов выдачи", "Заказы до 15:00", "Вт, Чт", "contacts#schedule", "contacts#pickup"):
        assert removed not in html
    assert 'id="delivery"' in html


def test_new_order_page_has_no_invoice_promise(client):
    prepare_checkout(client)
    response = shop_post(client, "/checkout", data=CHECKOUT_FORM)
    assert response.status_code == 200
    assert "выставит счёт" not in response.text and "Менеджер подтвердит наличие" not in response.text
    assert "В работе" in response.text


def test_old_checkout_can_never_confirm_new_conditions(client, checkout_provider, db_sessionmaker):
    import re

    prepare_checkout(client)
    page = client.get("/checkout")
    def version(page):
        return re.search(r'name="cart_version" value="([^"]+)"', page.text).group(1)
    original = version(page)
    checkout_provider.offers[0].price = 3000
    stale = {**CHECKOUT_FORM, "cart_version": original}
    for _ in range(2):
        response = shop_post(client, "/checkout", data=stale, follow_redirects=False)
        assert response.status_code == 409
    assert order_count(db_sessionmaker) == 0
    approved = {**CHECKOUT_FORM, "cart_version": version(response)}
    assert shop_post(client, "/checkout", data=approved, follow_redirects=False).status_code == 303


@pytest.mark.parametrize("field,length", [("contact_name", 151), ("phone", 51)])
def test_checkout_field_limits(client, field, length):
    prepare_checkout(client)
    response = shop_post(client, "/checkout", data={**CHECKOUT_FORM, field: "1" * length})
    assert response.status_code == 400


def test_checkout_persists_and_shows_both_delivery_dates(client, checkout_provider):
    prepare_checkout(client)
    checkout_provider.offers[0].delivery_time_max = datetime(2026, 11, 3, 19, 0, tzinfo=UTC)
    changed = shop_post(client, "/checkout", data=CHECKOUT_FORM)
    assert changed.status_code == 409
    dates = "01.11.2026 – 04.11.2026"
    assert dates in changed.text
    assert dates in client.get("/cart").text
    detail = shop_post(client, "/checkout", data=CHECKOUT_FORM)
    assert detail.status_code == 200 and "/orders/" in detail.url.path
    assert dates in detail.text


def test_checkout_snapshot_rejects_cart_modified_in_another_tab(client, db_sessionmaker):
    import re

    prepare_checkout(client)
    version = re.search(r'name="cart_version" value="([^"]+)"', client.get("/checkout").text)[1]
    assert add(client, qty=1).status_code == 200
    assert shop_post(client, "/checkout", data={**CHECKOUT_FORM, "cart_version": version}).status_code == 409
    assert shop_post(client, "/checkout", data={**CHECKOUT_FORM, "cart_version": ""}).status_code == 409
    assert order_count(db_sessionmaker) == 0


@pytest.mark.parametrize("currency", ["EUR", "RUB"])
def test_add_rejects_foreign_currency_and_withdrawn_offer(client, db_sessionmaker, currency):
    from sqlalchemy import select

    async def change():
        async with db_sessionmaker() as session:
            row = await session.scalar(select(PriceOffer).where(PriceOffer.offer_key == OFFER_KEY))
            if currency == "EUR":
                row.currency = currency
            else:
                session.add(PriceOffer(provider="demo", query_code=row.query_code, brand="TOYOTA",
                                       code=row.code, price=200, amount=8, offer_key="replacement",
                                       fetched_at=datetime.now(UTC) + timedelta(seconds=1)))
            await session.commit()
    asyncio.run(change())
    assert add(client).status_code == 409
    assert client.get("/api/v1/cart").json()["count"] == 0


def test_disabled_dispatch_is_final_in_checkout_transaction(client, db_sessionmaker, monkeypatch):
    from sqlalchemy import select

    calls = []
    async def background_job(order_id):
        calls.append(order_id)
    monkeypatch.setattr("app.routers.cart.send_order_by_id", background_job)
    prepare_checkout(client)
    assert shop_post(client, "/checkout", data=CHECKOUT_FORM, follow_redirects=False).status_code == 303

    async def state():
        async with db_sessionmaker() as session:
            return await session.scalar(select(Order.supplier_status))
    assert asyncio.run(state()) == "disabled"
    assert calls == []


@pytest.mark.parametrize("method", ["online_card", "cash_on_delivery"])
def test_checkout_keeps_chosen_payment_method(
    client, db_sessionmaker, checkout_provider, monkeypatch, method
):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_live_enabled", True)
    monkeypatch.setattr(settings, "tbank_receipt_mode", "tbank")
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_payment_on_consent")
    prepare_checkout(client)
    page = client.get("/checkout").text
    assert "Онлайн картой" in page and "Наличными при получении" in page
    assert 'value="online_card" checked' in page

    fields = {**CHECKOUT_FORM, "payment_method": method, "receipt_consent_version": "single-v2"}
    invalid = shop_post(client, "/checkout", data={**fields, "address": ""})
    assert invalid.status_code == 400
    assert f'value="{method}" checked' in invalid.text
    checkout_provider.offers[0].price = 2100.01
    review = shop_post(client, "/checkout", data=fields)
    assert review.status_code == 409
    assert f'value="{method}" checked' in review.text
    assert order_count(db_sessionmaker) == 0
    placed = shop_post(client, "/checkout", data=fields, follow_redirects=False)
    assert placed.headers["location"] == "/orders/1?created=1"

    async def verify():
        async with db_sessionmaker() as session:
            order = await session.get(Order, 1)
            assert order.payment_method == method
            assert order.total == Decimal("4830.02")
            assert order.address == CHECKOUT_FORM["address"]
            assert order.receipt_consent_version == ("single-v2" if method == "online_card" else None)
            assert (order.receipt_consented_at is not None) == (method == "online_card")
            assert (order.receipt_consent_text is not None) == (method == "online_card")

    asyncio.run(verify())


@pytest.mark.parametrize("live,accept_new", [(False, True), (True, False)])
def test_checkout_offers_cash_while_card_payments_unavailable(
    client, db_sessionmaker, monkeypatch, live, accept_new
):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_live_enabled", live)
    monkeypatch.setattr(settings, "tbank_accept_new_payments", accept_new)
    prepare_checkout(client)
    page = client.get("/checkout").text
    assert 'value="cash_on_delivery" checked' in page
    assert "Онлайн картой" not in page
    forged = shop_post(client, "/checkout", data={**CHECKOUT_FORM, "payment_method": "online_card"})
    assert forged.status_code == 400
    assert order_count(db_sessionmaker) == 0
    cash = shop_post(
        client, "/checkout", data={**CHECKOUT_FORM, "payment_method": "cash_on_delivery"},
        follow_redirects=False,
    )
    assert cash.headers["location"] == "/orders/1?created=1"


@pytest.mark.parametrize(
    "invalid", ["", ["cash_on_delivery", "cash_on_delivery"], ["online_card", "cash_on_delivery"]]
)
def test_checkout_rejects_empty_or_multiple_payment_methods(
    client, db_sessionmaker, monkeypatch, invalid
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "tbank_live_enabled", True)
    prepare_checkout(client)
    response = shop_post(client, "/checkout", data={**CHECKOUT_FORM, "payment_method": invalid})
    assert response.status_code == 400
    assert "Выберите доступный способ" in response.text
    assert client.get("/api/v1/cart/count").json()["count"] == 2
    assert order_count(db_sessionmaker) == 0


@pytest.mark.parametrize(
    ("enabled", "method", "submitted", "accepted"),
    [
        (True, None, "single-v2", True),
        (True, "standard", "single-v2", True),
        (True, None, None, False),
        (True, "online_card", None, False),
        (True, None, "single-v1", False),
        (True, None, ["single-v2", "single-v2"], False),
        (False, None, "single-v2", False),
    ],
)
def test_checkout_records_only_presented_receipt_terms(
    client, db_sessionmaker, monkeypatch, enabled, method, submitted, accepted
):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "tbank_live_enabled", enabled)
    monkeypatch.setattr(settings, "tbank_receipt_mode", "tbank")
    monkeypatch.setattr(settings, "tbank_receipt_payment_method", "full_payment_on_consent")
    prepare_checkout(client)
    notice = "При оплате картой я соглашаюсь получить один чек полного расчёта."
    page = client.get("/checkout").text
    assert (notice in page) == enabled
    assert ('name="receipt_consent_version" value="single-v2"' in page) == enabled

    fields = CHECKOUT_FORM.copy()
    if method is not None:
        fields["payment_method"] = method
    if submitted is not None:
        fields["receipt_consent_version"] = submitted
    placed = shop_post(client, "/checkout", data=fields, follow_redirects=False)
    assert placed.headers["location"] == "/orders/1?created=1"

    async def evidence():
        async with db_sessionmaker() as session:
            order = await session.get(Order, 1)
            assert order.payment_method == ("online_card" if method == "online_card" else None)
            return order.receipt_consent_text, order.receipt_consented_at, order.receipt_consent_version

    consent, timestamp, version = asyncio.run(evidence())
    assert version == ("single-v2" if accepted else None)
    assert consent == (notice if accepted else None)
    assert (timestamp is not None) == accepted
