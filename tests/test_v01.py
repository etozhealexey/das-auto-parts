"""Контракт V01 по примерам /api/devinsight/documentation/, без обращений к поставщику."""

import asyncio
import logging
import traceback
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.services.pricing.base import OrderNotSubmitted, PriceProviderError, SupplierOrderItem
from app.services.pricing.v01 import V01Provider

LOGIN = "test+v01@example.invalid"
DIGEST = "0123456789abcdef" * 2
ARTICLE = {
    "brand": "INA",
    "number": "531 0273-30",
    "numberFix": "531027330",
    "description": "Ролик",
    "availability": "4.00",
    "packing": "2.00",
    "deliveryPeriod": 70,
    "deliveryPeriodMax": "97",
    "supplierCode": "12943",
    "supplierDescription": "12943 Н",
    "itemKey": "531027330",
    "price": 1634.89,
    "deliveryProbability": "50.91",
    "code": "12308462",
}


@pytest.fixture
async def api():
    requests = []
    replies = []

    def respond(request):
        requests.append(request)
        reply = replies.pop(0)
        if reply is None:
            raise httpx.ReadTimeout(str(request.url), request=request)
        return reply

    provider = V01Provider(LOGIN, DIGEST, transport=httpx.MockTransport(respond))
    try:
        yield provider, requests, replies
    finally:
        await provider.aclose()


async def test_brands_protocol_missing_number_and_duplicates(api, caplog):
    provider, requests, replies = api
    replies.append(
        httpx.Response(
            200,
            json=[
                {"brand": "INA", "availability": True, "number": None, "numberFix": ""},
                {"brand": " ina ", "number": "531 0273-30"},
                {"brand": "LUK", "number": "531-027-330", "description": "Ролик"},
                {"brand": " "},
            ],
        )
    )
    with caplog.at_level(logging.DEBUG):
        matches = await provider.search_brands("531027330")
    assert provider.name == "v01"
    assert [(b.brand, b.code, b.name) for b in matches] == [
        ("INA", "531027330", None),
        ("LUK", "531-027-330", "Ролик"),
    ]
    (request,) = requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == "https://v01.ru/api/devinsight/search/brands/"
    assert dict(request.url.params) == {
        "userlogin": LOGIN,
        "userpsw": DIGEST,
        "number": "531027330",
        "useOnlineStocks": "1",
    }
    assert request.extensions["timeout"]["read"] == 6.0
    assert "userlogin" not in caplog.text and DIGEST not in caplog.text


async def test_raw_offer_crosses_and_hourly_delivery(api):
    provider, requests, replies = api
    cross = dict(ARTICLE, brand="KYB", code=148100402, number="334420", numberFix="334420")
    other_number = dict(ARTICLE, code=2, number="111", numberFix="111")
    replies.extend(httpx.Response(200, json=[ARTICLE, cross, other_number]) for _ in range(2))
    before = datetime.now(UTC)
    original, alternative, same_brand = await provider.search_items("ina", "531027330")
    after = datetime.now(UTC)
    assert original.is_original_request and original.can_order
    assert not alternative.is_original_request and not same_brand.is_original_request
    assert (alternative.brand, alternative.code) == ("KYB", "334420")
    assert original.code == "531 0273-30"
    assert original.price == 1634.89 and original.supplier_price is None
    assert original.currency == "RUB" and original.name == "Ролик"
    assert original.amount == 4 and original.packing == 2
    assert original.warehouse == "12943 Н" and not original.is_stock
    assert original.rejects == pytest.approx(49.09)
    assert before <= original.delivery_time - timedelta(hours=70) <= after
    assert original.delivery_time_max - original.delivery_time == timedelta(hours=27)
    (exact,) = await provider.search_items("INA", "531027330", with_crosses=False)
    assert exact.offer_key == original.offer_key
    for request, flag in zip(requests, ("0", "1"), strict=True):
        assert request.url.path == "/api/devinsight/search/articles/"
        assert request.url.params["withOutAnalogs"] == flag
        assert request.url.params["brand"].upper() == "INA"
        assert request.url.params["number"] == "531027330"
        assert request.url.params["userlogin"] == LOGIN
        assert request.url.params["userpsw"] == DIGEST


async def test_key_identifies_part_and_supplier_across_rechecks(api):
    provider, _, replies = api
    replies.append(
        httpx.Response(
            200,
            json=[
                ARTICLE,
                dict(ARTICLE, supplierCode=12950),
                dict(ARTICLE, code="12549733"),
            ],
        )
    )
    rows = await provider.search_items("OTHER", "123")
    assert len({o.supplier for o in rows}) == 3
    assert "12943 Н" in rows[0].supplier
    keys = [o.offer_key for o in rows]
    assert len(set(keys)) == 3 and all(k.startswith("v01:") for k in keys)
    replies.append(
        httpx.Response(
            200,
            json=[
                dict(
                    ARTICLE,
                    price="112.50",
                    availability=3,
                    deliveryPeriod=1,
                    number="531027330",
                    code=12308462,
                    supplierCode=12943,
                )
            ],
        )
    )
    (again,) = await provider.search_items("INA", "531027330", with_crosses=False)
    assert again.offer_key == keys[0] and again.price == 112.5


async def test_bad_rows_do_not_poison_valid_offers_or_persist_raw_secrets(api):
    provider, _, replies = api
    replies.append(
        httpx.Response(
            200,
            json=[
                None,
                "invalid",
                {},
                dict(ARTICLE, price="NaN"),
                dict(ARTICLE, price=0),
                dict(ARTICLE, availability=-1),
                dict(ARTICLE, availability="0.00"),
                dict(ARTICLE, availability="inf"),
                dict(ARTICLE, packing=1.5),
                dict(ARTICLE, brand=None),
                dict(ARTICLE, number="", numberFix=""),
                dict(
                    ARTICLE,
                    code=None,
                    userlogin=LOGIN,
                    userpsw=DIGEST,
                    deliveryPeriod=-1,
                    deliveryPeriodMax="",
                    deliveryProbability="",
                    description="x" * 400,
                ),
            ],
        )
    )
    (offer,) = await provider.search_items("INA", "531027330")
    assert offer.can_order and offer.delivery_time is None and offer.delivery_time_max is None
    assert offer.rejects is None and len(offer.name) == 300
    assert LOGIN not in offer.model_dump_json() and DIGEST not in offer.model_dump_json()


@pytest.mark.parametrize(
    "reply",
    [
        None,
        httpx.Response(302, headers={"Location": f"/?userpsw={DIGEST}"}),
        httpx.Response(403, text=DIGEST),
        httpx.Response(200, text=LOGIN),
        httpx.Response(200, json={"errorMessage": DIGEST}),
        httpx.Response(200, json=[{"errorMessage": LOGIN}]),
    ],
)
async def test_failure_leaks_no_credentials_and_is_not_an_empty_search(api, caplog, reply):
    provider, requests, replies = api
    replies.append(reply)
    with caplog.at_level(logging.DEBUG), pytest.raises(PriceProviderError) as error:
        await provider.search_brands("531027330")
    output = caplog.text + "".join(traceback.format_exception(error.value))
    assert len(requests) == 1
    assert LOGIN not in output and DIGEST not in output and "userlogin=" not in output


async def test_empty_response_and_order_never_submitted(api):
    provider, requests, replies = api
    replies.extend(httpx.Response(200, json=[]) for _ in range(2))
    assert await provider.search_brands("531027330") == []
    assert await provider.search_items("INA", "531027330") == []
    for items in ([], [SupplierOrderItem(offer_key="v01:example", quantity=2)]):
        with pytest.raises(OrderNotSubmitted):
            await provider.create_order(items)
    assert len(requests) == 2


async def test_maximum_five_requests_in_flight_across_all_searches():
    active = peak = 0

    async def respond(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return httpx.Response(200, json=[])

    provider = V01Provider(LOGIN, DIGEST, transport=httpx.MockTransport(respond))
    try:
        results = await asyncio.gather(
            *(
                provider.search_brands(str(i)) if i % 2 else provider.search_items("INA", str(i))
                for i in range(16)
            )
        )
        assert results == [[]] * 16 and peak == 5
    finally:
        await provider.aclose()


async def test_zero_identifiers_do_not_create_offer_keys(api):
    provider, _, replies = api
    replies.append(
        httpx.Response(
            200,
            json=[
                dict(ARTICLE, code=0, supplierCode=0),
                dict(ARTICLE, code=None, supplierCode="0", distributorId=0),
                dict(ARTICLE, code="0", supplierCode=None),
                dict(ARTICLE, code="0", supplierCode=0, distributorId=12943),
                dict(ARTICLE, code=12308462, supplierCode=0),
            ],
        )
    )
    rows = await provider.search_items("INA", "531027330")
    assert len(rows) == 2 and rows[0].offer_key != rows[1].offer_key


@pytest.mark.parametrize("failure", [httpx.RemoteProtocolError, httpx.StreamError])
async def test_transport_error_cannot_expose_url_in_exception_chain(failure, caplog):
    def respond(request):
        raise failure(str(request.url))

    provider = V01Provider(LOGIN, DIGEST, transport=httpx.MockTransport(respond))
    try:
        with caplog.at_level(logging.DEBUG), pytest.raises(PriceProviderError) as error:
            await provider.search_items("INA", "531027330")
        assert error.value.__context__ is None and error.value.__cause__ is None
        assert DIGEST not in caplog.text + str(error.value)
    finally:
        await provider.aclose()


def test_v01_requires_live_provider_and_credentials():
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError, match="Автоевро"):
        Settings(_env_file=None, price_provider="demo", v01_enabled=True)
    with pytest.raises(ValidationError, match="V01_LOGIN"):
        Settings(_env_file=None, price_provider="autoeuro", v01_enabled=True)
    settings = Settings(
        _env_file=None, price_provider="autoeuro", v01_enabled=True, v01_login=LOGIN, v01_password_md5=DIGEST
    )
    assert DIGEST not in repr(settings) and LOGIN not in repr(settings)


async def test_brands_indexed_by_supplier_key(api):
    provider, requests, replies = api
    replies.append(httpx.Response(200, json={
        "VAG_5q0505311j": {
            "brand": "VAG", "number": "5q0505311j", "description": "Поперечный рычаг",
            "availability": True,
        }
    }))
    matches = await provider.search_brands("5Q0505311J")
    assert [(b.brand, b.code) for b in matches] == [("VAG", "5q0505311j")]
    replies.append(httpx.Response(200, json=[
        dict(ARTICLE, brand="VAG", number="5q0505311j", price=16870.41),
        dict(ARTICLE, brand="GSP", number="510346", price=1498.47),
    ]))
    items = await provider.search_items(matches[0].brand, matches[0].code)
    assert [(o.brand, o.is_original_request) for o in items] == [("VAG", True), ("GSP", False)]
    assert requests[1].url.params["withOutAnalogs"] == "0"


@pytest.mark.parametrize("payload", [
    {}, {"error": {"brand": "VAG"}}, {"data": {"number": "123"}},
    {"VAG_123": {"brand": "VAG", "availability": False, "errorMessage": "invalid"}},
])
async def test_invalid_brands_mapping_is_not_a_negative_cache_entry(api, payload):
    provider, _, replies = api
    replies.append(httpx.Response(200, json=payload))
    with pytest.raises(PriceProviderError):
        await provider.search_brands("123")
