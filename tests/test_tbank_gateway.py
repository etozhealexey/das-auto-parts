import hashlib
import json
import ssl

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.tbank import TBankClient, TBankError, parse_notification


def config(**overrides):
    return Settings(
        _env_file=None,
        **(
            {
                "tbank_demo_enabled": True,
                "tbank_terminal_key": "testDEMO",
                "tbank_password": "unit-fixture",
                "tbank_public_origin": "http://localhost:8000",
            }
            | overrides
        ),
    )


BASE = {
    "TerminalKey": "testDEMO",
    "OrderId": "shop-1",
    "Amount": 1100,
    "Status": "NEW",
    "PaymentId": "82719",
    "Success": True,
    "ErrorCode": "0",
}
FORM = "https://pay.tbank.ru/new/test"


def fake(reply):
    def respond(request):
        return httpx.Response(200, json=reply)

    return TBankClient(config(), transport=httpx.MockTransport(respond))


def signed(body):
    # Independent test vector, including lowercase JSON booleans and optional data.
    fields = {k: v for k, v in body.items() if not isinstance(v, (list, dict))}
    fields["Password"] = "unit-fixture"
    values = [
        str(fields[k]).lower() if type(fields[k]) is bool else str(fields[k])
        for k in sorted(fields)
    ]
    return json.dumps(
        body | {"Token": hashlib.sha256("".join(values).encode()).hexdigest()}
    ).encode()


def test_default_off_and_masked_config():
    assert not Settings(_env_file=None).tbank_demo_enabled
    assert "unit-fixture" not in repr(config())
    assert "testDEMO" not in repr(config())
    with pytest.raises(TBankError):
        TBankClient(config(tbank_demo_enabled=False))


@pytest.mark.parametrize(
    "patch",
    [
        {
            "app_env": "production",
            "session_https_only": True,
            "secret_key": "x" * 40,
            "allowed_hosts": ["parts.example.org"],
        },
        {"supplier_orders_enabled": True},
        {"tbank_password": ""},
        {"tbank_terminal_key": "DEMO-live"},
        {"tbank_terminal_key": ""},
        {"tbank_public_origin": ""},
        {"tbank_public_origin": "http://parts.example.org"},
        {"tbank_public_origin": "https://user@parts.example.org"},
        {"tbank_public_origin": "https://parts.example.org/path"},
        {"tbank_notification_url": "https://localhost/payments/tbank/notification"},
        {"tbank_notification_url": "https://127.0.0.1/payments/tbank/notification"},
        {"tbank_notification_url": "https://127.1/payments/tbank/notification"},
        {"tbank_public_origin": "http://localhost:8000/#"},
        {"tbank_notification_url": "https://[::1]/hook"},
        {"tbank_notification_url": "https://test.localhost/hook"},
        {"tbank_notification_url": "http://hooks.example.org/hook"},
        {"tbank_notification_url": "https://hooks.example.org:8000/hook"},
    ],
)
def test_invalid_config_fails_without_secrets(patch):
    with pytest.raises(ValidationError) as exc:
        config(**patch)
    assert "unit-fixture" not in str(exc.value)
    assert "testDEMO" not in str(exc.value)


@pytest.mark.parametrize("callback", ["", "https://hooks.example.org/payments/tbank/notification"])
async def test_signed_init(callback):
    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://securepay.tinkoff.ru/v2/Init"
        body = json.loads(request.content)
        assert body.pop("Token") == json.loads(signed(body))["Token"]
        assert body == {
            "TerminalKey": "testDEMO",
            "Amount": 1100,
            "OrderId": "shop-1",
            "PayType": "O",
            "DATA": {"OperationInitiatorType": "0"},
            "SuccessURL": "http://localhost:8000/orders/17",
            "FailURL": "http://localhost:8000/orders/17",
        } | ({"NotificationURL": callback} if callback else {})
        return httpx.Response(200, json=BASE | {"PaymentURL": FORM})

    client = TBankClient(
        config(tbank_notification_url=callback), transport=httpx.MockTransport(respond)
    )
    result = await client.init("shop-1", 1100, shop_order_id=17)
    assert result.terminal_key == client.terminal_key == "testDEMO"
    assert "testDEMO" not in repr(result) and FORM not in repr(result)
    assert (result.payment_url, result.amount, result.payment_id) == (FORM, 1100, "82719")


async def test_state_and_check_order_include_correlation_and_all_attempts():
    def respond(request):
        body = json.loads(request.content)
        assert body.pop("Token") == json.loads(signed(body))["Token"]
        if request.url.path == "/v2/GetState":
            assert body == {"TerminalKey": "testDEMO", "PaymentId": "82719"}
            return httpx.Response(200, json=BASE | {"Status": "CONFIRMED"})
        assert request.url.path == "/v2/CheckOrder"
        assert body == {"TerminalKey": "testDEMO", "OrderId": "shop-1"}
        events = [
            {
                "PaymentId": 82719,
                "Status": "REJECTED",
                "Amount": 1100,
                "Success": False,
                "ErrorCode": 1051,
            },
            {
                "PaymentId": "82720",
                "Status": "CONFIRMED",
                "Amount": 1100,
                "Success": True,
                "ErrorCode": "0",
            },
        ]
        return httpx.Response(
            200, json=body | {"Success": True, "ErrorCode": "0", "Payments": events}
        )

    client = TBankClient(config(), transport=httpx.MockTransport(respond))
    state = await client.get_state("82719")
    assert state.terminal_key == "testDEMO"
    assert state.status == "CONFIRMED" and state.order_id == "shop-1"
    states = await client.check_order("shop-1")
    assert all(s.terminal_key == "testDEMO" for s in states)
    assert [(s.order_id, s.payment_id, s.status, s.success) for s in states] == [
        ("shop-1", "82719", "REJECTED", False),
        ("shop-1", "82720", "CONFIRMED", True),
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://pay.tbank.ru/form",
        "https://pay.tbank.ru.evil.example/form",
        "https://evil.example@pay.tbank.ru/form",
        "https://pay.tbank.ru:8443/form",
        "//pay.tbank.ru/form",
        "https://pay.tbank.ru\\@evil.example/form",
        "javascript:alert(1)",
        "https://pay.linksecurepayment.com.evil.example/form",
        "https://pay.linksecurepayment.com@evil.example/form",
        "https://evil.example@pay.linksecurepayment.com/form",
        "http://pay.linksecurepayment.com/form",
        "https://pay.linksecurepayment.com:8443/form",
    ],
)
async def test_init_requires_trusted_https_form(url):
    with pytest.raises(TBankError):
        await fake(BASE | {"PaymentURL": url}).init("shop-1", 1100, shop_order_id=17)


@pytest.mark.parametrize(
    "patch",
    [
        {"TerminalKey": "wrong"},
        {"OrderId": 19},
        {"OrderId": "wrong"},
        {"Amount": True},
        {"Amount": 1101},
        {"Status": "CONFIRMED"},
        {"PaymentId": {}},
        {"Success": "true"},
        {"Success": False, "Message": "unit-fixture"},
        {"ErrorCode": "123"},
        {"PaymentURL": None},
    ],
)
async def test_bad_init_response(patch):
    with pytest.raises(TBankError) as exc:
        await fake(BASE | {"PaymentURL": FORM} | patch).init("shop-1", 1100, shop_order_id=17)
    assert "unit-fixture" not in str(exc.value)


async def test_tls_verifies_host_and_bad_ca_cannot_fall_back(monkeypatch):
    captured = {}
    real_client = httpx.AsyncClient

    def record(**kwargs):
        captured.update(kwargs)
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", record)
    await fake(BASE).get_state("82719")
    ctx = captured["verify"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    assert not captured.get("follow_redirects") and not captured["trust_env"]
    with pytest.raises(TBankError):
        await TBankClient(config(tbank_ca_file="/missing/test-root.cer")).get_state("82719")


@pytest.mark.parametrize(
    "status,success,error_code",
    [
        ("CONFIRMED", True, "0"),
        ("REJECTED", False, "1051"),
    ],
)
def test_signed_notification_handles_status_amount_and_unsigned_nested_fields(
    status, success, error_code
):
    body = BASE | {
        "Status": status,
        "Success": success,
        "ErrorCode": error_code,
        "PaymentId": 82719,
        "Data": {"internal": "untrusted"},
        "List": [42],
    }
    event = parse_notification(signed(body), config())
    assert event.terminal_key == "testDEMO"
    assert (event.amount, event.payment_id, event.status, event.success) == (
        1100,
        "82719",
        status,
        success,
    )


@pytest.mark.parametrize(
    "alter",
    [
        lambda b: b.replace(b"1100", b"8100"),
        lambda b: b.replace(b'"Amount":', b'"Amount":100, "Amount":'),
        lambda b: b.replace(b'"Token":', b'"Token":"other", "Token":'),
        lambda b: b.replace(b'"Token":', b'"Password":"attacker", "Token":'),
        lambda b: b.replace(b'"Token":', b'"Token":"nonascii\\u0410","Removed":'),
        lambda b: b"[]",
        lambda b: b"not json",
        lambda b: signed(BASE | {"TerminalKey": "otherDEMO"}),
        lambda b: signed(BASE | {"Amount": True}),
        lambda b: signed(BASE | {"Success": "true"}),
        lambda b: signed(BASE | {"Status": ["CONFIRMED"]}),
    ],
)
def test_notification_refuses_tampering_and_bad_types(alter):
    with pytest.raises(TBankError):
        parse_notification(alter(signed(BASE)), config())


async def test_client_handles_mismatched_get_state_or_check_order():
    with pytest.raises(TBankError):
        await fake(BASE).get_state("82720")
    with pytest.raises(TBankError):
        await fake(BASE | {"Payments": []}).check_order("shop-2")
    with pytest.raises(TBankError):
        await fake(BASE | {"Payments": None}).check_order("shop-1")
    with pytest.raises(TBankError):
        await fake(BASE | {"Payments": [{"Status": "CONFIRMED"}]}).check_order("shop-1")
    with pytest.raises(TBankError):
        await fake(BASE | {"Payments": [{"PaymentId": 82719}]}).check_order("shop-1")
    assert await fake(BASE | {"Payments": []}).check_order("shop-1") == []


@pytest.mark.parametrize(
    "status,body",
    [
        (200, b"[]"),
        (200, b'{"Success":true,"Success":false}'),
        (500, b"unit-fixture"),
        (307, b"unit-fixture"),
        (200, bytes([255])),
        (200, b"not-json unit-fixture"),
    ],
)
async def test_http_failures_are_redacted(status, body):
    def response(request):
        return httpx.Response(status, content=body, headers={"Location": "https://invalid.example"})

    client = TBankClient(config(), transport=httpx.MockTransport(response))
    with pytest.raises(TBankError) as error:
        await client.get_state("82719")
    assert "unit-fixture" not in str(error.value)


async def test_network_timeout_does_not_expose_payload():
    def timeout(request):
        raise httpx.ReadTimeout("unit-fixture", request=request)

    client = TBankClient(config(), transport=httpx.MockTransport(timeout))
    with pytest.raises(TBankError) as error:
        await client.init("shop-1", 1100, shop_order_id=17)
    assert "unit-fixture" not in str(error.value)


def test_published_notification_signature_vector():
    # Контрольная подпись из документации Т-Банка «Уведомления», все значения учебные.
    body = {
        "TerminalKey": "1234567890DEMO",
        "OrderId": "000000",
        "Success": True,
        "Status": "AUTHORIZED",
        "PaymentId": "0000000",
        "ErrorCode": "0",
        "Amount": 1111,
        "CardId": "000000",
        "Pan": "200000******0000",
        "ExpDate": "1111",
        "RebillId": "000000",
        "Token": "1c0964277d0213349243065a0d5b838b8e90d2d25f740d0f2767836e710e80c8",
    }
    result = parse_notification(
        json.dumps(body).encode(),
        config(tbank_terminal_key=body["TerminalKey"], tbank_password="11111111111"),
    )
    assert result.status == "AUTHORIZED"


@pytest.mark.parametrize("amount", ["1111", "0", "01", "+1", "1.00", " 1", "١٢٣"])
def test_notification_accepts_only_canonical_kopeck_digit_string(amount):
    raw = signed(BASE | {"Amount": amount})
    if amount == "1111":
        assert parse_notification(raw, config()).amount == 1111
    else:
        with pytest.raises(TBankError):
            parse_notification(raw, config())


@pytest.mark.parametrize("returned_id", ["shop-1", "wrong"])
async def test_check_order_without_amount_uses_correlated_get_state(returned_id):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/CheckOrder"):
            return httpx.Response(
                200,
                json={
                    "TerminalKey": "testDEMO",
                    "OrderId": "shop-1",
                    "Success": True,
                    "ErrorCode": "0",
                    "Payments": [{"PaymentId": 82719, "Status": "NEW", "Success": "true"}],
                },
            )
        assert json.loads(request.content)["PaymentId"] == "82719"
        return httpx.Response(200, json=BASE | {"OrderId": returned_id, "Status": "CONFIRMED"})

    client = TBankClient(config(), transport=httpx.MockTransport(respond))
    if returned_id == "shop-1":
        payments = await client.check_order("shop-1")
        assert [(p.status, p.amount) for p in payments] == [("CONFIRMED", 1100)]
    else:
        with pytest.raises(TBankError):
            await client.check_order("shop-1")
    assert paths == ["/v2/CheckOrder", "/v2/GetState"]


@pytest.mark.parametrize(
    "failure,not_sent",
    [
        (httpx.ConnectError, True),
        (httpx.ConnectTimeout, True),
        (httpx.ReadTimeout, False),
        (httpx.WriteTimeout, False),
        (httpx.RemoteProtocolError, False),
    ],
)
async def test_init_separates_connection_failures_from_lost_reply(failure, not_sent):
    from app.services.tbank import TBankInitNotSent

    def fail(request):
        raise failure("private", request=request)

    client = TBankClient(config(), transport=httpx.MockTransport(fail))
    with pytest.raises(TBankError) as exc:
        await client.init("shop-1", 1100, shop_order_id=17)
    assert isinstance(exc.value, TBankInitNotSent) is not_sent
    assert "private" not in str(exc.value)
    with pytest.raises(TBankError) as state:
        await client.get_state("82719")
    assert not isinstance(state.value, TBankInitNotSent)


async def test_init_ca_file_error_precedes_transport(tmp_path):
    from app.services.tbank import TBankInitNotSent

    def unreachable(request):
        pytest.fail("CA error must be handled before sending Init")

    client = TBankClient(
        config(tbank_ca_file=str(tmp_path / "absent")), transport=httpx.MockTransport(unreachable)
    )
    with pytest.raises(TBankInitNotSent):
        await client.init("shop-1", 1100, shop_order_id=17)


@pytest.mark.parametrize(
    "patch,retryable",
    [
        ({"ErrorCode": "204"}, True),
        ({"ErrorCode": 205}, True),
        ({"ErrorCode": "501"}, True),
        ({"ErrorCode": "20"}, False),
        ({"ErrorCode": "3"}, False),
        ({"ErrorCode": "204", "PaymentId": "123"}, False),
        ({"ErrorCode": "204", "OrderId": "other"}, False),
        ({"ErrorCode": "205", "TerminalKey": "other"}, False),
    ],
)
async def test_only_unambiguous_init_authentication_refusal_allows_retry(patch, retryable):
    from app.services.tbank import TBankInitNotSent

    with pytest.raises(TBankError) as error:
        await fake({"Success": False, **patch}).init("shop-1", 1100, shop_order_id=17)
    assert isinstance(error.value, TBankInitNotSent) is retryable


async def test_init_accepts_host_returned_by_demo_terminal():
    url = "https://pay.linksecurepayment.com/test-form"
    payment = await fake(BASE | {"PaymentURL": url}).init("shop-1", 1100, shop_order_id=17)
    assert payment.payment_url == url


def live_config(**overrides):
    return config(
        **(
            {
                "app_env": "production",
                "session_https_only": True,
                "secret_key": "x" * 40,
                "allowed_hosts": ["parts.example.org"],
                "tbank_demo_enabled": False,
                "tbank_live_enabled": True,
                "tbank_terminal_key": "unit-terminal",
                "tbank_public_origin": "https://parts.example.org",
                "tbank_notification_url": "https://parts.example.org/payments/tbank/notification",
                "tbank_receipt_mode": "tbank",
                "tbank_receipt_taxation": "usn_income",
                "tbank_receipt_tax": "vat5",
                "tbank_receipt_payment_method": "full_prepayment",
                "tbank_receipt_ffd": "1.2",
            }
            | overrides
        )
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"app_env": "local"},
        {"tbank_terminal_key": ""},
        {"tbank_terminal_key": "123DEMO"},
        {"tbank_live_enabled": False, "tbank_terminal_key": "unitdemo"},
        {"tbank_demo_enabled": True},
        {"tbank_password": "  "},
        {"tbank_public_origin": "http://parts.example.org"},
        {"tbank_public_origin": "http://localhost"},
        {"allowed_hosts": ["other.example.org"]},
        {"tbank_notification_url": ""},
        {"tbank_notification_url": "https://other.example.org/payments/tbank/notification"},
        {"tbank_notification_url": "https://parts.example.org/unrelated"},
        {"tbank_receipt_mode": ""},
        {"tbank_receipt_mode": "false"},
        {"tbank_receipt_taxation": ""},
        {"tbank_receipt_tax": ""},
        {"tbank_receipt_tax": "vat999"},
        {"tbank_receipt_ffd": ""},
        {"tbank_receipt_payment_method": ""},
    ],
)
def test_live_configuration_fails_closed(patch):
    with pytest.raises(ValidationError) as error:
        live_config(**patch)
    assert "unit-fixture" not in str(error.value)


def part(name="Фильтр", price="3.23", qty=3):
    from decimal import Decimal

    from app.models import OrderItem

    return OrderItem(name=name, brand="MANN", code="A123", price=Decimal(price), qty=qty)


@pytest.mark.parametrize(
    ("ffd", "receipt_fields", "item_fields"),
    [
        ("1.2", {"FfdVersion": "1.2"}, {"MeasurementUnit": "шт"}),
        ("1.05", {}, {}),
    ],
)
@pytest.mark.parametrize("one_receipt", [False, True])
async def test_live_init_contains_all_discounted_goods_and_signed_total(
    ffd, receipt_fields, item_fields, one_receipt
):
    settings = live_config(
        tbank_receipt_ffd=ffd,
        tbank_receipt_payment_method="full_payment_on_consent"
        if one_receipt
        else "full_prepayment",
    )

    def respond(request):
        body = json.loads(request.content)
        assert body.pop("Token") == json.loads(signed(body))["Token"]
        assert body["Amount"] == 1100
        expected = {
            "PaymentObject": "commodity",
            "PaymentMethod": "full_payment" if one_receipt else "full_prepayment",
            "Tax": "vat5",
            **item_fields,
        }
        assert body["Receipt"] == {
            **receipt_fields,
            "Email": "buyer@example.org",
            "Taxation": "usn_income",
            "Items": [
                expected | {"Name": "Фильтр", "Quantity": 3, "Price": 323, "Amount": 969},
                expected | {"Name": "MANN A123", "Quantity": 1, "Price": 131, "Amount": 131},
            ],
        }
        assert body["NotificationURL"] == settings.tbank_notification_url
        assert body["SuccessURL"] == body["FailURL"] == "https://parts.example.org/orders/17"
        return httpx.Response(200, json=BASE | {"TerminalKey": "unit-terminal", "PaymentURL": FORM})

    client = TBankClient(settings, transport=httpx.MockTransport(respond))
    assert client.is_live
    fields = {
        "amount": 1100,
        "items": [part(), part("", "1.31", 1)],
        "email": "buyer@example.org",
        "phone": None,
    }
    if one_receipt:
        from app.services.tbank import TBankInitNotSent

        with pytest.raises(TBankInitNotSent):
            client.prepare_receipt(**fields)
    receipt = client.prepare_receipt(single_receipt=one_receipt, **fields)
    assert (
        await client.init("shop-1", 1100, shop_order_id=17, receipt=receipt)
    ).payment_url == FORM


@pytest.mark.parametrize(
    "patch",
    [
        {"amount": 970},
        {"items": []},
        {"items": [part(price="3.231")]},
        {"items": [part(price="-3.23")]},
        {"items": [part(qty=0)]},
        {"items": [part(qty=100000)]},
        {"items": [part()] * 101},
        {"email": None, "phone": "not a phone"},
    ],
)
def test_unrepresentable_receipt_refused_before_init(patch):
    from app.services.tbank import TBankInitNotSent

    client = TBankClient(live_config())
    with pytest.raises(TBankInitNotSent):
        client.prepare_receipt(
            **(
                {"items": [part()], "amount": 969, "email": "buyer@example.org", "phone": None}
                | patch
            )
        )


def test_receipt_can_use_checkout_phone_when_email_unusable():
    client = TBankClient(live_config())
    receipt = client.prepare_receipt(
        amount=969, items=[part()], email="bad", phone="8 (900) 123-45-67"
    )
    assert receipt["Phone"] == "+79001234567" and "Email" not in receipt


async def test_bank_receipt_mode_requires_receipt_before_sending():
    from app.services.tbank import TBankInitNotSent

    def unexpected(request):
        pytest.fail("Incomplete receipt reached HTTP transport")

    client = TBankClient(live_config(), transport=httpx.MockTransport(unexpected))
    with pytest.raises(TBankInitNotSent):
        await client.init("shop-1", 1100, shop_order_id=17)


async def test_external_fiscalization_explicitly_omits_bank_receipt():
    def respond(request):
        body = json.loads(request.content)
        assert "Receipt" not in body and body["Amount"] == 1100
        return httpx.Response(200, json=BASE | {"TerminalKey": "unit-terminal", "PaymentURL": FORM})

    settings = live_config(
        tbank_receipt_mode="external",
        tbank_receipt_tax="",
        tbank_receipt_ffd="",
        tbank_receipt_taxation="",
        tbank_receipt_payment_method="",
    )
    client = TBankClient(settings, transport=httpx.MockTransport(respond))
    assert (
        client.prepare_receipt(
            amount=1100, items=[part(price="11.00", qty=1)], email=None, phone=None
        )
        is None
    )
    with pytest.raises(TBankError):
        client.prepare_receipt(amount=100, items=[part()], email=None, phone=None)
    assert (await client.init("shop-1", 1100, shop_order_id=17, receipt=None)).payment_url == FORM


def test_live_notification_signed_by_correct_terminal_only():
    signed_live = signed(BASE | {"TerminalKey": "unit-terminal", "Status": "CONFIRMED"})
    assert parse_notification(signed_live, live_config()).status == "CONFIRMED"
    with pytest.raises(TBankError):
        parse_notification(signed(BASE), live_config())


@pytest.mark.parametrize(
    ("method", "allowed"),
    [
        ("full_prepayment", {"new", "confirmed"}),
        ("full_payment", {"shipped", "done"}),
        ("full_payment_on_consent", {"new", "confirmed"}),
    ],
)
def test_receipt_method_matches_order_stage(method, allowed):
    settings = live_config(tbank_receipt_payment_method=method)
    assert {
        status
        for status in ("new", "confirmed", "shipped", "done", "cancelled", "draft")
        if settings.tbank_can_issue_receipt(status)
    } == allowed


@pytest.mark.parametrize("ffd", ["1.05", "1.2"])
def test_company_details_for_compatible_fiscal_format(ffd):
    client = TBankClient(live_config(tbank_receipt_ffd=ffd))
    receipt = client.prepare_receipt(
        amount=969,
        items=[part()],
        email="buyer@example.org",
        phone=None,
        customer_name="ООО Покупатель",
        customer_inn="7800000000",
    )
    if ffd == "1.2":
        assert receipt["Customer"] == "ООО Покупатель"
        assert receipt["CustomerInn"] == "7800000000"
    else:
        assert "Customer" not in receipt and "CustomerInn" not in receipt


@pytest.mark.parametrize(
    ("code", "patch", "retryable"),
    [
        ("334", {}, True),
        (334, {"OrderId": "shop-1", "TerminalKey": "unit-terminal", "Amount": 1100}, True),
        ("308", {}, True),
        ("309", {}, True),
        ("310", {}, True),
        ("329", {}, True),
        ("334", {"OrderId": "other"}, False),
        ("334", {"Amount": 1099}, False),
        ("334", {"TerminalKey": "other"}, False),
        ("334", {"PaymentId": "123"}, False),
        ("334", {"PaymentURL": FORM}, False),
        ("334", {"Status": "NEW"}, False),
        ("311", {}, False),
        ("312", {}, False),
        ("3", {}, False),
    ],
)
async def test_live_receipt_input_refusal_distinct_from_unknown_init(code, patch, retryable):
    from app.services.tbank import TBankInitNotSent

    def fail(request):
        assert request.url.path == "/v2/Init" and "Receipt" in json.loads(request.content)
        return httpx.Response(200, json={"Success": False, "ErrorCode": code, **patch})

    client = TBankClient(live_config(), transport=httpx.MockTransport(fail))
    receipt = client.prepare_receipt(
        items=[part(price="11", qty=1)], amount=1100, email="buyer@example.org", phone=None
    )
    with pytest.raises(TBankError) as err:
        await client.init("shop-1", 1100, shop_order_id=17, receipt=receipt)
    assert isinstance(err.value, TBankInitNotSent) is retryable


async def test_demo_receipt_refusal_unexpected_without_receipt_is_not_retryable():
    from app.services.tbank import TBankInitNotSent

    with pytest.raises(TBankError) as err:
        await fake({"Success": False, "ErrorCode": "334"}).init("shop-1", 1100, shop_order_id=17)
    assert not isinstance(err.value, TBankInitNotSent)


@pytest.mark.parametrize(
    ("live", "status", "accepted"),
    [
        (True, "REFUNDED", True),
        (True, "REVERSED", True),
        (True, "CONFIRMED", False),
        (True, "PARTIAL_REFUNDED", False),
        (False, "REFUNDED", False),
    ],
)
async def test_zero_balance_only_for_full_live_refund_or_reversal(live, status, accepted):
    settings = live_config() if live else config()
    fields = BASE | {"TerminalKey": settings.tbank_terminal_key, "Amount": 0, "Status": status}
    client = TBankClient(
        settings, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=fields))
    )
    notice = signed(fields | {"Amount": "0"})
    if accepted:
        assert (await client.get_state("82719")).amount == 0
        assert parse_notification(notice, settings).amount == 0
    else:
        with pytest.raises(TBankError):
            await client.get_state("82719")
        with pytest.raises(TBankError):
            parse_notification(notice, settings)


async def test_missing_required_bank_receipt_in_external_mode_can_be_corrected():
    from app.services.tbank import TBankInitNotSent

    settings = live_config(
        tbank_receipt_mode="external",
        tbank_receipt_ffd="",
        tbank_receipt_tax="",
        tbank_receipt_taxation="",
        tbank_receipt_payment_method="",
    )

    def rejected(request):
        assert "Receipt" not in json.loads(request.content)
        return httpx.Response(200, json={"Success": False, "ErrorCode": "309"})

    client = TBankClient(settings, transport=httpx.MockTransport(rejected))
    with pytest.raises(TBankInitNotSent):
        await client.init("shop-1", 1100, shop_order_id=17)
    with pytest.raises(TBankError) as error:
        await client.get_state("82719")
    assert not isinstance(error.value, TBankInitNotSent)


@pytest.mark.parametrize(
    "host",
    [
        "pay.tbank-online.com",
        "pay.tbank-online.com.example.org",
        "extra.pay.tbank-online.com",
        "pay-tbank-online.com",
        "pay.tbank-online.com:444",
        "pay.tbank-online.com@example.org",
        "example.org@pay.tbank-online.com",
    ],
)
async def test_live_init_accepts_exact_bank_form_host(host):
    form = f"https://{host}/unit-form"
    amount = 12030
    settings = live_config(tbank_receipt_payment_method="full_payment_on_consent")

    def respond(request):
        body = json.loads(request.content)
        assert request.url.path == "/v2/Init"
        assert body["Receipt"]["CustomerInn"] == "7707083893"
        assert body["Receipt"]["Customer"] == "ООО Покупатель"
        assert body["Receipt"]["Items"][0]["PaymentMethod"] == "full_payment"
        return httpx.Response(
            200,
            json=BASE
            | {
                "TerminalKey": settings.tbank_terminal_key,
                "Amount": amount,
                "PaymentURL": form,
            },
        )

    client = TBankClient(settings, transport=httpx.MockTransport(respond))
    receipt = client.prepare_receipt(
        items=[part(price="120.30", qty=1)],
        email="buyer@example.org",
        phone=None,
        amount=amount,
        customer_inn="7707083893",
        customer_name="ООО Покупатель",
        single_receipt=True,
    )
    if host == "pay.tbank-online.com":
        assert (
            await client.init("shop-1", amount, shop_order_id=14, receipt=receipt)
        ).payment_url == form
    else:
        with pytest.raises(TBankError):
            await client.init("shop-1", amount, shop_order_id=14, receipt=receipt)


@pytest.mark.parametrize(("code", "logged"), [("309", "309"), ("private-message", "unknown")])
async def test_init_refusal_log_contains_only_safe_code(code, logged, caplog):
    with pytest.raises(TBankError):
        await fake({"ErrorCode": code, "Success": False, "Details": "private-message"}).init(
            "shop-1", 1100, shop_order_id=17
        )
    assert [r.getMessage() for r in caplog.records if r.name == "app.services.tbank"] == [
        f"Т-Банк отклонил Init (ErrorCode={logged})"
    ]
