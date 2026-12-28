"""HTTP-слой поиска без базы: /api/v1/search и страница /search с поддельным сервисом цен."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app.routers.api as api_module
import app.routers.pages as pages_module
from app.db import get_session
from app.deps import get_current_customer
from app.main import app
from app.services.pricing.base import PriceProviderError
from app.services.pricing.policy import PricePolicy
from app.services.pricing.service import PricingService
from tests.helpers import dt, make_offer
from tests.test_service import BRANDS, FakeProvider, FakeSession

TOYOTA_OFFERS = [
    make_offer(cross_type=None, offer_key="T1", price=2037.38, amount=8, delivery_time=dt(31),
               order_before=dt(27, 15), supplier="Партнёр Авто-Евро", rejects=23.41, raw={"ttl": 1}),
    make_offer(brand="SANGSIN", code="SP2080", name="Колодки TOYOTA CAMRY 06=>", cross_type=3,
               offer_key="S1", price=1395.47, is_stock=True, is_dealer=True, warehouse="Воронеж",
               supplier="Официальный дилер через Авто-Евро", amount=1),
]


def make_client(monkeypatch, items: dict) -> TestClient:
    service = PricingService(
        provider=FakeProvider(BRANDS, items), cache_ttl=timedelta(minutes=30), policy=PricePolicy()
    )
    monkeypatch.setattr(api_module, "get_pricing_service", lambda: service)
    monkeypatch.setattr(pages_module, "get_pricing_service", lambda: service)

    async def fake_session():
        yield FakeSession()

    app.dependency_overrides[get_session] = fake_session
    app.dependency_overrides[get_current_customer] = lambda: None
    return TestClient(app)


@pytest.fixture
def client(monkeypatch):
    yield make_client(monkeypatch, {"TOYOTA": TOYOTA_OFFERS, "DAIHATSU": []})
    app.dependency_overrides.clear()


@pytest.fixture
def failing_client(monkeypatch):
    error = PriceProviderError("autoeuro: Превышен лимит запросов", code=429)
    yield make_client(monkeypatch, {"TOYOTA": error, "DAIHATSU": error})
    app.dependency_overrides.clear()


def test_api_search_returns_client_prices_without_supplier_fields(client):
    response = client.get("/api/v1/search", params={"code": "04465-33471"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert [o["offer_key"] for o in data] == ["T1", "S1"]

    original = data[0]
    assert original["price"] == 2444.86
    assert "supplier_price" not in original
    assert "raw" not in original
    assert original["delivery_time"] == "2026-10-31T09:00:00+03:00"
    assert original["order_before"] == "2026-10-27T15:00:00+03:00"  # не сдвигается
    assert original["supplier"] == "Партнёр Авто-Евро"
    assert original["cross_type"] is None
    assert original["currency"] == "RUB"

    analog = data[1]
    assert analog["price"] == 1674.56
    assert analog["cross_type"] == 3
    assert analog["is_dealer"] is True


def test_api_search_validates_code_length(client):
    assert client.get("/api/v1/search", params={"code": "1"}).status_code == 422
    assert client.get("/api/v1/search").status_code == 422


def test_api_search_provider_error_is_502(failing_client):
    response = failing_client.get("/api/v1/search", params={"code": "0446533471"})
    assert response.status_code == 502
    assert response.json()["detail"] == "autoeuro: Превышен лимит запросов"


def test_search_page_renders_originals_and_analogs_with_markup(client):
    response = client.get("/search", params={"q": "0446533471", "mode": "article"})
    assert response.status_code == 200
    html = response.text
    assert "Искомая деталь" in html
    assert "Аналоги и замены" in html
    # фильтр money разделяет тысячи узким неразрывным пробелом (U+202F)
    assert "2\u202f444.86 ₽" in html  # 2037.38 + 20 %
    assert "1\u202f674.56 ₽" in html  # 1395.47 + 20 %
    assert "2\u202f037" not in html  # цена поставщика не показывается
    assert "31.10" in html
    assert "заказ до 27.10 15:00" in html
    assert "Партнёр Авто-Евро" not in html
    assert "Официальный дилер через Авто-Евро" not in html
    assert "Поставщик" not in html and "отказы" not in html
    assert 'class="cart-control"' in html
    assert 'data-offer-key="T1"' in html and 'data-offer-key="S1"' in html
    assert 'class="cart-minus"' in html and 'class="cart-plus"' in html
    assert "SANGSIN" in html and "SP2080" in html
    assert "аналоги: 1 позиций, 1 предложений" in html
    assert "источник: демо-данные" in html  # провайдер в тесте не autoeuro


def test_analog_row_matches_orderable_price_and_its_delivery_range(monkeypatch):
    offers = [
        make_offer(cross_type=0, offer_key="pack", price=500, amount=1, packing=2,
                   is_stock=True, delivery_time=dt(25)),
        make_offer(cross_type=0, offer_key="cheap", price=650,
                   delivery_time=dt(28), delivery_time_max=dt(31)),
        make_offer(cross_type=0, offer_key="fast", price=700, is_stock=True, delivery_time=dt(26)),
    ]
    client = make_client(monkeypatch, {"TOYOTA": offers, "DAIHATSU": []})
    try:
        html = client.get("/search?q=0446533471").text
        row, details = html.split('class="analog-row"', 1)[1].split('</tr>', 1)
        assert "780.00 ₽" in row and "Под заказ" in row and "28.10 – 31.10" in row
        assert 'data-label="Срок поставки"' in row and "Ближайший срок" not in html
        assert "600.00 ₽" in details and "Недоступно" in details
        assert 'data-offer-key="cheap"' in details and 'data-offer-key="fast"' in details
        assert 'data-offer-key="pack"' not in details
    finally:
        app.dependency_overrides.clear()


def test_unavailable_analog_row_keeps_details_without_promising_price_or_delivery(monkeypatch):
    offer = make_offer(cross_type=0, offer_key="empty", amount=0, price=500, delivery_time=dt(25))
    client = make_client(monkeypatch, {"TOYOTA": [offer], "DAIHATSU": []})
    try:
        html = client.get("/search?q=0446533471").text
        row, details = html.split('class="analog-row"', 1)[1].split('</tr>', 1)
        assert "Недоступно" in row and "Под заказ" not in row and "В наличии" not in row
        assert "₽" not in row and "25.10" not in row
        assert "600.00 ₽" in details and "25.10" in details and "Недоступно" in details
        assert 'data-offer-key="empty"' not in details
    finally:
        app.dependency_overrides.clear()


def test_search_page_shows_provider_error(failing_client):
    response = failing_client.get("/search", params={"q": "0446533471"})
    assert response.status_code == 200
    assert "Не удалось получить предложения" in response.text
    assert "autoeuro: Превышен лимит запросов" not in response.text
    assert "Искомая деталь" not in response.text


def test_search_page_without_query(client):
    response = client.get("/search")
    assert response.status_code == 200
    assert "Введите артикул" in response.text


def test_search_page_vin_mode_is_stub(client):
    response = client.get("/search", params={"q": "XW8ZZZ61ZEG000000", "mode": "vin"})
    assert response.status_code == 200
    assert "будет подключён на следующем этапе" in response.text


def test_original_offer_highlights_and_accessible_expansion(monkeypatch):
    offers = [
        make_offer(offer_key="fast", price=300, delivery_time=dt(28), is_stock=False),
        make_offer(offer_key="cheap", price=100, delivery_time=dt(31), is_stock=False),
        make_offer(offer_key="middle", price=200, delivery_time=dt(29), is_stock=True),
    ]
    client = make_client(monkeypatch, {"TOYOTA": offers, "DAIHATSU": []})
    try:
        html = client.get("/search?q=0446533471").text
        assert html.index("Самая быстрая доставка") < html.index("Самая низкая цена")
        assert 'data-offer-toggle="original-1" aria-expanded="false"' in html
        assert 'id="original-1" class="offer-details" hidden' in html
        assert 'Все предложения (3)' in html
        summary, full = html.split('id="original-1" class="offer-details" hidden', 1)
        assert summary.index('data-offer-key="fast"') < summary.index('data-offer-key="cheap"')
        assert 'data-offer-key="middle"' not in summary
        assert all(f'data-offer-key="{key}"' in full for key in ('fast', 'cheap', 'middle'))
    finally:
        app.dependency_overrides.clear()


def test_public_refresh_budget_is_shared_between_html_and_json(client, monkeypatch):
    from app.rate_limit import RateLimit

    limit = RateLimit(2, 60)
    monkeypatch.setattr(api_module, "refresh_limit", limit)
    monkeypatch.setattr(pages_module, "refresh_limit", limit)
    assert client.get("/search?q=ONE&refresh=1").status_code == 200
    assert client.get("/api/v1/search?code=TWO&refresh=1").status_code == 200
    blocked = client.get("/search?q=THREE&refresh=1")
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
    assert client.get("/search?q=THREE").status_code == 200


def test_foreign_currency_is_displayed_and_cannot_be_added(monkeypatch):
    eur = make_offer(offer_key="EUR-key", price=100, currency="EUR", amount=5, cross_type=2)
    client = make_client(monkeypatch, {"TOYOTA": [eur], "DAIHATSU": []})
    try:
        html = client.get("/search?q=ABC").text
        assert "120.00 EUR" in html and "120.00 ₽" not in html
        assert 'data-offer-key="EUR-key"' not in html
    finally:
        app.dependency_overrides.clear()


def test_v01_source_in_cart_button_and_api(client, monkeypatch):
    secondary = FakeProvider([], {"TOYOTA": [make_offer(offer_key="T1", supplier="М-Партс")], "DAIHATSU": []})
    secondary.name = "v01"
    primary = FakeProvider(BRANDS, {"TOYOTA": TOYOTA_OFFERS, "DAIHATSU": []})
    service = PricingService(primary, timedelta(minutes=30), PricePolicy(), additional_providers=(secondary,))
    monkeypatch.setattr(api_module, "get_pricing_service", lambda: service)
    monkeypatch.setattr(pages_module, "get_pricing_service", lambda: service)
    html = client.get("/search?q=0446533471").text
    assert 'data-provider="v01" data-offer-key="T1"' in html
    assert 'data-provider="fake" data-offer-key="T1"' in html
    assert "М-Партс" not in html
    rows = client.get("/api/v1/search?code=0446533471").json()
    assert {row["provider"] for row in rows if row["offer_key"] == "T1"} == {"fake", "v01"}


@pytest.mark.parametrize(("hour", "expected"), [(20, "30.12 – 31.12"), (22, "31.12")])
def test_delivery_range_uses_store_timezone_before_comparing_dates(monkeypatch, hour, expected):
    start = datetime(2026, 12, 30, hour, tzinfo=UTC)
    offer = make_offer(offer_key="T", delivery_time=start, delivery_time_max=start + timedelta(hours=2))
    client = make_client(monkeypatch, {"TOYOTA": [offer], "DAIHATSU": []})
    try:
        html = client.get("/search?q=0446533471").text
        cell = html.split('class="num offer-delivery"', 1)[1].split(">", 1)[1].split("<", 1)[0]
        assert cell.strip() == expected
    finally:
        app.dependency_overrides.clear()
