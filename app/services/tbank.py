"""Одностадийная оплата через форму Т-Банка с локального DEMO-терминала."""

import hashlib
import hmac
import json
import re
import ssl
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from app.config import Settings

_API = "https://securepay.tinkoff.ru/v2"
_FORM_HOSTS = {
    "pay.tbank.ru",
    "securepayments.tinkoff.ru",
    "securepay.tinkoff.ru",
    "pay.linksecurepayment.com",  # Форма из ответа DEMO-терминала на Init.
}


class TBankError(Exception):
    """Безопасное для журналирования сообщение без данных терминала или платежной формы."""


class TBankInitNotSent(TBankError):
    """Соединение до Init не установлено либо банк отклонил аутентификацию Init."""


@dataclass(frozen=True)
class BankPayment:
    order_id: str
    payment_id: str
    amount: int
    status: str
    success: bool
    payment_url: str | None = field(default=None, repr=False)
    terminal_key: str = field(kw_only=True, repr=False)


def _invalid() -> TBankError:
    return TBankError("Некорректные данные платежа Т-Банка")


def _require_demo(settings: Settings) -> None:
    if not settings.tbank_demo_enabled:
        raise TBankError("Тестовый эквайринг выключен")


def _read_json(body: bytes) -> dict:
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise _invalid()
        return result

    try:
        result = json.loads(body, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise _invalid() from None
    if not isinstance(result, dict):
        raise _invalid()
    return result


def _token(fields: dict, settings: Settings) -> str:
    if "Password" in fields:
        raise _invalid()
    values = {"Password": settings.tbank_password.get_secret_value()}
    for key, value in fields.items():
        if key == "Token" or value is None or isinstance(value, (dict, list)):
            continue
        if isinstance(value, bool):
            values[key] = "true" if value else "false"
        elif isinstance(value, (int, str)):
            values[key] = str(value)
        else:
            raise _invalid()
    try:
        encoded = "".join(values[key] for key in sorted(values)).encode("utf-8")
    except UnicodeError:
        raise _invalid() from None
    return hashlib.sha256(encoded).hexdigest()


def _order_id(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 50:
        raise _invalid()
    return value


def _payment_id(value: object) -> str:
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]{1,20}", str(value)):
        raise _invalid()
    return str(value)


def _payment(
    fields: dict, order_id: str, terminal_key: str, *, payment_url: str | None = None
) -> BankPayment:
    amount = fields.get("Amount")
    status = fields.get("Status")
    success = fields.get("Success")
    if type(amount) is not int or not 0 < amount <= 2**63 - 1:
        raise _invalid()
    if not isinstance(status, str) or not re.fullmatch(r"[A-Z0-9_]{1,20}", status):
        raise _invalid()
    if type(success) is not bool:
        raise _invalid()
    if success and str(fields.get("ErrorCode", 0)) != "0":
        raise _invalid()
    return BankPayment(
        order_id,
        _payment_id(fields.get("PaymentId")),
        amount,
        status,
        success,
        payment_url,
        terminal_key=terminal_key,
    )


def validate_payment_url(value: object) -> str:
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or c == "\\" for c in value):
        raise _invalid()
    try:
        url = urlsplit(value)
        valid = (
            url.scheme == "https"
            and url.hostname in _FORM_HOSTS
            and url.username is None
            and url.password is None
            and url.port in (None, 443)
            and bool(url.path.strip("/"))
        )
    except ValueError:
        valid = False
    if not valid:
        raise _invalid()
    return value


def parse_notification(body: bytes, settings: Settings) -> BankPayment:
    _require_demo(settings)
    fields = _read_json(body)
    provided = fields.get("Token")
    if (
        fields.get("TerminalKey") != settings.tbank_terminal_key
        or not isinstance(provided, str)
        or not re.fullmatch(r"[0-9a-f]{64}", provided)
        or not hmac.compare_digest(_token(fields, settings), provided)
    ):
        raise TBankError("Не удалось проверить уведомление Т-Банка")
    if not re.fullmatch(r"[0-9]{1,20}", str(fields.get("ErrorCode"))):
        raise _invalid()
    # Уведомления допускают сумму строкой. Сначала проверяем подпись исходных полей.
    amount = fields.get("Amount")
    if isinstance(amount, str) and re.fullmatch(r"[1-9][0-9]{0,18}", amount):
        fields["Amount"] = int(amount)
    return _payment(fields, _order_id(fields.get("OrderId")), settings.tbank_terminal_key)


class TBankClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        _require_demo(settings)
        self.settings = settings
        self.transport = transport

    @property
    def terminal_key(self) -> str:
        return self.settings.tbank_terminal_key

    async def _post(self, method: str, fields: dict) -> dict:
        body = {"TerminalKey": self.settings.tbank_terminal_key, **fields}
        body["Token"] = _token(body, self.settings)
        connection_error = TBankInitNotSent if method == "Init" else TBankError
        try:
            tls = ssl.create_default_context()
            if self.settings.tbank_ca_file:
                tls.load_verify_locations(cafile=self.settings.tbank_ca_file)
        except (OSError, ValueError):
            raise connection_error(
                "Не удалось подготовить защищённое соединение с Т-Банком"
            ) from None
        try:
            async with httpx.AsyncClient(
                verify=tls,
                transport=self.transport,
                timeout=10,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = await client.post(f"{_API}/{method}", json=body)
                response.raise_for_status()
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise connection_error("Не удалось установить соединение с Т-Банком") from None
        except (OSError, httpx.HTTPError):
            raise TBankError("Не удалось связаться с Т-Банком") from None
        result = _read_json(response.content)
        # Т-Банк: 204/205 — запрос отклонён при проверке учетных данных терминала.
        # https://developer.tbank.ru/eacq/intro/errors/error-codes
        if (
            method == "Init"
            and result.get("Success") is False
            and str(result.get("ErrorCode")) in {"204", "205"}
            and result.get("TerminalKey", self.terminal_key) == self.terminal_key
            and result.get("OrderId", fields["OrderId"]) == fields["OrderId"]
            and not any(k in result for k in ("PaymentId", "PaymentURL", "Status"))
        ):
            raise TBankInitNotSent("Т-Банк отклонил авторизацию запроса Init")
        if result.get("Success") is not True or str(result.get("ErrorCode")) != "0":
            raise TBankError("Банк не подтвердил выполнение запроса")
        if result.get("TerminalKey") != self.settings.tbank_terminal_key:
            raise _invalid()
        return result

    async def init(self, order_id: str, amount: int, *, shop_order_id: int) -> BankPayment:
        if (
            type(amount) is not int
            or not 0 < amount <= 2**63 - 1
            or type(shop_order_id) is not int
            or shop_order_id <= 0
        ):
            raise _invalid()
        target = f"{self.settings.tbank_public_origin.rstrip('/')}/orders/{shop_order_id}"
        fields = {
            "OrderId": _order_id(order_id),
            "Amount": amount,
            "PayType": "O",
            "DATA": {"OperationInitiatorType": "0"},
            "SuccessURL": target,
            "FailURL": target,
        }
        if self.settings.tbank_notification_url:
            fields["NotificationURL"] = self.settings.tbank_notification_url
        result = await self._post("Init", fields)
        if (
            result.get("OrderId") != order_id
            or result.get("Amount") != amount
            or result.get("Status") != "NEW"
        ):
            raise _invalid()
        return _payment(
            result,
            order_id,
            self.terminal_key,
            payment_url=validate_payment_url(result.get("PaymentURL")),
        )

    async def get_state(self, payment_id: str) -> BankPayment:
        payment_id = _payment_id(payment_id)
        result = await self._post("GetState", {"PaymentId": payment_id})
        payment = _payment(result, _order_id(result.get("OrderId")), self.terminal_key)
        if payment.payment_id != payment_id:
            raise _invalid()
        return payment

    async def check_order(self, order_id: str) -> list[BankPayment]:
        result = await self._post("CheckOrder", {"OrderId": _order_id(order_id)})
        entries = result.get("Payments")
        if result.get("OrderId") != order_id or not isinstance(entries, list):
            raise _invalid()
        if len(entries) == 1 and isinstance(entries[0], dict) and "Amount" not in entries[0]:
            # В CheckOrder сумма необязательна. GetState возвращает сумму и актуальное состояние.
            row = entries[0]
            if "Status" not in row or "Success" not in row:
                raise _invalid()
            payment = await self.get_state(_payment_id(row.get("PaymentId")))
            if payment.order_id != order_id:
                raise _invalid()
            return [payment]
        payments = []
        for fields in entries:
            if not isinstance(fields, dict):
                raise _invalid()
            # В схеме CheckOrder поле строковое, в примере — булево.
            if fields.get("Success") in ("true", "false"):
                fields = {**fields, "Success": fields["Success"] == "true"}
            payments.append(_payment(fields, order_id, self.terminal_key))
        return payments
