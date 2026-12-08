"""Способ оплаты в карточке покупателя и в CRM после оформления на сайте."""

import pytest

from tests import test_cart_flow as cart
from tests import test_live_payment_flow as acquiring
from tests.helpers import shop_post
from tests.test_account import promote

client = cart.client
checkout_provider = cart.checkout_provider
db_sessionmaker = cart.db_sessionmaker
live_bank = acquiring.live_bank


@pytest.mark.parametrize(
    ("method", "label"),
    [
        ("cash_on_delivery", "Наличными при получении"),
        ("online_card", "Онлайн картой"),
        (None, None),  # старая форма без выбора
    ],
)
def test_order_shows_customers_payment_choice(client, live_bank, db_sessionmaker, method, label):
    cart.prepare_checkout(client)
    form = dict(cart.CHECKOUT_FORM)
    if method:
        form["payment_method"] = method
    placed = shop_post(client, "/checkout", data=form, follow_redirects=False)
    assert placed.status_code == 303
    detail = client.get(placed.headers["location"])
    assert detail.status_code == 200
    assert ("/orders/1/payments/tbank/start" in detail.text) == (method != "cash_on_delivery")
    assert not live_bank

    promote(db_sessionmaker)
    shop_post(client, "/login", data={"email": "demo@test.ru", "password": "demo1234"})
    crm = client.get("/crm/orders/1")
    assert crm.status_code == 200
    for page in [detail, crm]:
        assert ("Способ оплаты" in page.text) == bool(label)
        if label:
            assert label in page.text
    if method == "cash_on_delivery":
        assert "Оплата ещё не начата" not in crm.text
