"""Фабрики тестовых объектов."""

import re
from datetime import datetime, timedelta, timezone

from app.services.pricing.base import Offer

MSK = timezone(timedelta(hours=3))


def dt(day: int, hour: int = 9, month: int = 10, year: int = 2026, tz: timezone = MSK) -> datetime:
    return datetime(year, month, day, hour, 0, tzinfo=tz)


def make_offer(**overrides) -> Offer:
    base = {
        "brand": "TOYOTA",
        "code": "0446533471",
        "name": "Колодки торм.TOYOTA CAMRY (2006>)",
        "price": 1000.0,
        "amount": 1,
        "is_stock": False,
    }
    base.update(overrides)
    return Offer(**base)

def shop_post(client, path, *, data=None, json=None, headers=None, **kwargs):
    """Отправить форму или JSON из актуальной страницы магазина, как делает браузер."""
    page = path if path in ("/login", "/register", "/checkout") else "/cart"
    response = client.get(page)
    assert response.status_code == 200, response.text
    token = re.search(r'name="csrf-token" content="([^"]+)"', response.text)[1]
    if json is not None:
        return client.post(path, json=json, headers={"X-CSRF-Token": token, **(headers or {})}, **kwargs)
    fields = {"csrf": token, **(data or {})}
    if path == "/checkout" and "cart_version" not in fields:
        version = re.search(r'name="cart_version" value="([^"]+)"', response.text)
        if version:
            fields["cart_version"] = version[1]
    return client.post(path, data=fields, headers=headers, **kwargs)
