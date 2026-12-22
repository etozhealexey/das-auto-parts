"""Личный список артикулов хранит только номера, повторный поиск получает актуальные цены."""

import asyncio

from app.models import Customer
from tests import test_cart_flow as fixtures
from tests.helpers import shop_post

client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def login(client):
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})


def test_save_search_and_clear_history(client, monkeypatch):
    from app.routers import cart

    monkeypatch.setattr("app.routers.pages.get_pricing_service", cart.get_pricing_service)
    login(client)
    for code in ("04465-33471", "0446533471"):
        page = client.get("/search", params={"q": code})
        assert page.status_code == 200 and "В избранное" in page.text
    assert client.get("/my-parts").text.count('href="/search?q=0446533471') == 1
    for code in ("04465-33471", "0446533471"):
        assert (
            shop_post(client, "/my-parts", data={"action": "add", "code": code}).status_code == 200
        )
    parts = shop_post(client, "/my-parts", data={"action": "clear"})
    assert parts.text.count('href="/search?q=0446533471') == 1
    assert "Недавних поисков пока нет" in parts.text
    assert "В избранном" in client.get("/search?q=0446533471").text
    shop_post(client, "/my-parts", data={"action": "clear"})
    parts = shop_post(client, "/my-parts", data={"action": "remove", "code": "04465-33471"})
    assert 'href="/search?q=0446533471' not in parts.text


def test_private_parts_and_csrf(client, db_sessionmaker):
    assert client.get("/my-parts", follow_redirects=False).status_code == 303
    login(client)
    assert client.post("/my-parts", data={"action": "add", "code": "TEST"}).status_code == 403
    for value in ("---", " ", "2" * 101):
        assert (
            shop_post(client, "/my-parts", data={"action": "add", "code": value}).status_code == 422
        )
    shop_post(client, "/my-parts", data={"action": "add", "code": "AB1234"})
    assert "AB1234" in client.get("/my-parts").text
    shop_post(client, "/logout")

    async def other():
        async with db_sessionmaker.begin() as s:
            first = await s.get(Customer, 1)
            s.add(
                Customer(
                    name="Другая",
                    initials="Д",
                    email="other@test.ru",
                    password_hash=first.password_hash,
                )
            )

    asyncio.run(other())
    shop_post(client, "/login", data={"email": "other@test.ru", "password": "demo1234"})
    page = client.get("/my-parts")
    assert page.status_code == 200 and "AB1234" not in page.text
    client.get("/search?q=VINTEST&mode=vin")
    assert "VINTEST" not in client.get("/my-parts").text


def test_empty_result_can_be_saved_but_provider_failure_is_not_saved(client, monkeypatch):
    from app.routers import cart
    from app.services.pricing.base import PriceProviderError

    service = cart.get_pricing_service()

    async def lookup(session, code, force_refresh=False):
        if code == "DOWN001":
            raise PriceProviderError("unavailable")
        return []

    monkeypatch.setattr("app.routers.pages.get_pricing_service", lambda: service)
    monkeypatch.setattr(service, "search_by_code", lookup)
    login(client)
    assert "В избранное" in client.get("/search?q=NONE001").text
    assert "В избранное" not in client.get("/search?q=DOWN001").text
    html = client.get("/my-parts").text
    assert "NONE001" in html and "DOWN001" not in html
