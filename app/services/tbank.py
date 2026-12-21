"""Одностадийная оплата через форму Т-Банка."""

import hashlib
import hmac
import json
import logging
import re
import ssl
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.models import OrderItem
from app.services.tbank_status import RANK, SETTLED

logger = logging.getLogger(__name__)

MAX_RECEIPT_LINES = 100
_API = "https://securepay.tinkoff.ru/v2"
_FORM_HOSTS = {
    "pay.tbank-online.com",  # Форма из ответа рабочего терминала на Init.
    "pay.tbank.ru",
    "securepayments.tinkoff.ru",
    "securepay.tinkoff.ru",
    "pay.linksecurepayment.com",  # Форма из ответа DEMO-терминала на Init.
}


class TBankError(Exception):
    """Безопасное для журналирования сообщение без данных терминала или платежной формы."""


class _OrderNotFound(TBankError):
    """CheckOrder вернул 335 именно для запрошенных рабочего терминала и заказа."""


class TBankInitNotSent(TBankError):
    """Init не был отправлен либо банк однозначно отклонил сам запрос."""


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


def _require_acquiring(settings: Settings) -> None:
    if not (settings.tbank_demo_enabled or settings.tbank_live_enabled):
        raise TBankError("Эквайринг выключен")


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
    fields: dict,
    order_id: str,
    terminal_key: str,
    *,
    payment_url: str | None = None,
    live: bool = False,
) -> BankPayment:
    amount = fields.get("Amount")
    status = fields.get("Status")
    success = fields.get("Success")
    # После полного возврата или отмены банк может передать текущий остаток.
    minimum = 0 if live and success is True and status in ("REFUNDED", "REVERSED") else 1
    if type(amount) is not int or not minimum <= amount <= 2**63 - 1:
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
    _require_acquiring(settings)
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
    if isinstance(amount, str) and re.fullmatch(r"0|[1-9][0-9]{0,18}", amount):
        fields["Amount"] = int(amount)
    return _payment(
        fields,
        _order_id(fields.get("OrderId")),
        settings.tbank_terminal_key,
        live=settings.tbank_live_enabled,
    )


def _receipt_contact(email: str | None, phone: str | None) -> dict[str, str]:
    email = (email or "").strip()
    if len(email) <= 64 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return {"Email": email}
    number = re.sub(r"[ ()-]", "", (phone or "").strip())
    if re.fullmatch(r"[78][0-9]{10}", number):
        number = "+7" + number[1:]
    if re.fullmatch(r"\+[1-9][0-9]{7,14}", number):
        return {"Phone": number}
    raise TBankInitNotSent("Для электронного чека требуется e-mail или телефон покупателя")


class TBankClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        _require_acquiring(settings)
        self.settings = settings
        self.transport = transport

    @property
    def terminal_key(self) -> str:
        return self.settings.tbank_terminal_key

    @property
    def is_live(self) -> bool:
        return self.settings.tbank_live_enabled

    def prepare_receipt(
        self,
        *,
        items: list[OrderItem],
        email: str | None,
        phone: str | None,
        amount: int,
        customer_name: str | None = None,
        customer_inn: str | None = None,
        single_receipt: bool = False,
    ) -> dict | None:
        """Снимок сохранённых цен после скидки. Округление скидки уже выполнено магазином."""
        if not self.is_live:
            raise TBankInitNotSent("Чек доступен только при боевом эквайринге")
        bank_receipt = self.settings.tbank_receipt_mode == "tbank"
        method = self.settings.tbank_receipt_payment_method
        if method == "full_payment_on_consent" and bank_receipt:
            if not single_receipt:
                raise TBankInitNotSent("Требуется согласие на чек полного расчёта")
            method = "full_payment"
        elif single_receipt:
            raise TBankInitNotSent("Выбранный способ выдачи чека недоступен")
        ffd = self.settings.tbank_receipt_ffd
        if not items or (bank_receipt and len(items) > MAX_RECEIPT_LINES):
            raise TBankInitNotSent("Недопустимое количество строк чека")
        total = 0
        lines = []
        for item in items:
            price = Decimal(str(item.price)) * 100
            qty = item.qty
            if (
                not price.is_finite()
                or price <= 0
                or price != price.to_integral_value()
                or type(qty) is not int
                or qty <= 0
                or (bank_receipt and qty > 99999)
            ):
                raise TBankInitNotSent("Недопустимая цена или количество товара")
            line_total = int(price) * qty
            total += line_total
            if bank_receipt:
                name = (item.name or "").strip() or " ".join(filter(None, (item.brand, item.code)))
                name = " ".join(name.split())[:128]
                if not name:
                    raise TBankInitNotSent("Для чека требуется наименование товара")
                line = {
                    "Name": name,
                    "Quantity": qty,
                    "Price": int(price),
                    "Amount": line_total,
                    "PaymentObject": "commodity",
                    "PaymentMethod": method,
                    "Tax": self.settings.tbank_receipt_tax,
                }
                if ffd == "1.2":
                    line["MeasurementUnit"] = "шт"
                lines.append(line)
        if type(amount) is not int or not 0 < amount <= 2**63 - 1 or total != amount:
            raise TBankInitNotSent("Стоимость товаров отличается от суммы оплаты")
        if not bank_receipt:
            return None
        receipt = {
            "Taxation": self.settings.tbank_receipt_taxation,
            "Items": lines,
            **_receipt_contact(email, phone),
        }
        if ffd != "1.2":
            return receipt
        receipt["FfdVersion"] = ffd
        if customer_inn:
            if not re.fullmatch(r"(?:[0-9]{10}|[0-9]{12})", customer_inn) or not customer_name:
                raise TBankInitNotSent("Проверьте реквизиты покупателя для чека")
            receipt.update(Customer=customer_name, CustomerInn=customer_inn)
        return receipt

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
        # 204/205/501 — ошибка аутентификации или терминал не найден; 308/309/310/329/334 — входные данные чека.
        # Сбой самой кассы (311/312) оставляет исход неизвестным.
        # https://developer.tbank.ru/eacq/intro/errors/error-codes
        code = str(result.get("ErrorCode"))
        has_payment = any(k in result for k in ("PaymentId", "PaymentURL", "Status"))
        if self.is_live and method == "CheckOrder" and result.get("Payments", []) == []:
            if has_payment:
                raise _invalid()
            if (
                result.get("Success") is False
                and code == "335"
                and result.get("TerminalKey") == self.terminal_key
                and result.get("OrderId") == fields["OrderId"]
                and "Amount" not in result
            ):
                raise _OrderNotFound()
        if method == "Init" and result.get("Success") is False:
            safe_code = code if re.fullmatch(r"[0-9]{1,6}", code) else "unknown"
            logger.warning("Т-Банк отклонил Init (ErrorCode=%s)", safe_code)
        receipt_rejected = self.is_live and (
            code == "309" or ("Receipt" in fields and code in {"308", "310", "329", "334"})
        )
        if (
            method == "Init"
            and result.get("Success") is False
            and (code in {"204", "205", "501"} or receipt_rejected)
            and result.get("TerminalKey", self.terminal_key) == self.terminal_key
            and result.get("OrderId", fields["OrderId"]) == fields["OrderId"]
            and (
                "Amount" not in result
                or (type(result["Amount"]) is int and result["Amount"] == fields["Amount"])
            )
            and not has_payment
        ):
            raise TBankInitNotSent("Т-Банк отклонил запрос Init")
        if result.get("Success") is not True or str(result.get("ErrorCode")) != "0":
            raise TBankError("Банк не подтвердил выполнение запроса")
        if result.get("TerminalKey") != self.settings.tbank_terminal_key:
            raise _invalid()
        return result

    async def init(
        self, order_id: str, amount: int, *, shop_order_id: int, receipt: dict | None = None
    ) -> BankPayment:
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
        if self.is_live and self.settings.tbank_receipt_mode == "tbank":
            if not receipt or sum(line["Amount"] for line in receipt["Items"]) != amount:
                raise TBankInitNotSent("Для оплаты требуется чек на всю сумму заказа")
            fields["Receipt"] = receipt
        elif receipt is not None:
            raise TBankInitNotSent("Чек не соответствует настройкам терминала")
        result = await self._post("Init", fields)
        if (
            result.get("OrderId") != order_id
            or result.get("Amount") != amount
            or result.get("Status") != "NEW"
        ):
            raise _invalid()
        try:
            form_url = validate_payment_url(result.get("PaymentURL"))
        except TBankError:
            logger.warning("Недопустимый адрес платёжной формы в ответе Init Т-Банка")
            raise
        return _payment(
            result,
            order_id,
            self.terminal_key,
            payment_url=form_url,
        )

    async def get_state(self, payment_id: str) -> BankPayment:
        payment_id = _payment_id(payment_id)
        result = await self._post("GetState", {"PaymentId": payment_id})
        payment = _payment(
            result, _order_id(result.get("OrderId")), self.terminal_key, live=self.is_live
        )
        if payment.payment_id != payment_id:
            raise _invalid()
        return payment

    async def check_order(self, order_id: str) -> list[BankPayment]:
        try:
            result = await self._post("CheckOrder", {"OrderId": _order_id(order_id)})
        except _OrderNotFound:
            return []
        entries = result.get("Payments")
        if result.get("OrderId") != order_id or not isinstance(entries, list):
            raise _invalid()
        for row in entries:
            if (
                not isinstance(row, dict)
                or row.get("OrderId", order_id) != order_id
                or row.get("TerminalKey", self.terminal_key) != self.terminal_key
            ):
                raise _invalid()
        if len(entries) == 1 and "Amount" not in entries[0]:
            # В CheckOrder сумма необязательна. GetState возвращает сумму и актуальное состояние.
            row = entries[0]
            status = row.get("Status")
            success = row.get("Success")
            if (
                not isinstance(status, str)
                or status not in RANK
                or (type(success) is not bool and success not in ("true", "false"))
            ):
                raise _invalid()
            payment = await self.get_state(_payment_id(row.get("PaymentId")))
            # Недостающая сумма не позволяет провести оплату из CheckOrder.
            # Если GetState противоречит расчёту, запрещаем повтор до новой сверки.
            if payment.order_id != order_id or (
                status in SETTLED and RANK.get(payment.status, -1) < RANK[status]
            ):
                raise _invalid()
            return [payment]
        payments = []
        for fields in entries:
            # В схеме CheckOrder поле строковое, в примере — булево.
            if fields.get("Success") in ("true", "false"):
                fields = {**fields, "Success": fields["Success"] == "true"}
            payments.append(_payment(fields, order_id, self.terminal_key, live=self.is_live))
        return payments
