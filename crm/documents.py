import io
import re
from datetime import datetime
from decimal import Decimal

import qrcode
import qrcode.image.svg
from fastapi import HTTPException

from crm.common import TZ, money, rounded, text
from crm.models import Organization, Party, PrintDocument

KINDS = {
    "invoice": "Счёт на оплату",
    "invoice_qr": "Счёт на оплату с QR",
    "upd": "Универсальный передаточный документ",
    "order": "Заказ-наряд",
}
FIELDS = {
    "legal_name": "Наименование ИП / организации",
    "inn": "ИНН",
    "kpp": "КПП",
    "address": "Адрес продавца",
    "bank": "Банк",
    "bik": "БИК",
    "account": "Расчётный счёт",
    "correspondent": "Корреспондентский счёт",
    "signer": "ФИО подписанта",
    "position": "Должность подписанта",
}


def organization_values(data):
    result = {key: text(data, key, 300) for key in FIELDS}
    for key, lengths in {
        "inn": (10, 12),
        "kpp": (9,),
        "bik": (9,),
        "account": (20,),
        "correspondent": (20,),
    }.items():
        v = result[key]
        if v and (not re.fullmatch(r"[0-9]+", v) or len(v) not in lengths):
            raise HTTPException(422, f"Проверьте поле {FIELDS[key]}: требуется цифр {lengths}")
    if any("|" in v or "\n" in v or "\r" in v for v in result.values()):
        raise HTTPException(422, "В реквизитах нельзя использовать переносы строк и символ |")
    result["tax_mode"] = text(data, "tax_mode", 20) or "exempt"
    if result["tax_mode"] not in ("exempt", "included"):
        raise HTTPException(422, "Выберите режим НДС")
    result["tax_rate"] = str(money(data.get("tax_rate", 0) or 0, maximum=Decimal(100)))
    if result["tax_mode"] == "included" and Decimal(result["tax_rate"]) <= 0:
        raise HTTPException(422, "Укажите ставку НДС, включённого в цену")
    return result


def bank_payload(snapshot):
    seller = snapshot["seller"]
    fields = {
        "Name": seller["legal_name"],
        "PersonalAcc": seller["account"],
        "BankName": seller["bank"],
        "BIC": seller["bik"],
        "CorrespAcc": seller["correspondent"],
        "PayeeINN": seller["inn"],
        "Sum": str(int(Decimal(snapshot["total"]) * 100)),
        "Purpose": f"Оплата по счёту {snapshot['number']} от {snapshot['date']}",
    }
    if seller.get("kpp"):
        fields["KPP"] = seller["kpp"]
    return "ST00012|" + "|".join(f"{k}={v}" for k, v in fields.items())


def qr_svg(snapshot):
    image = qrcode.make(
        bank_payload(snapshot), image_factory=qrcode.image.svg.SvgPathImage, border=4
    )
    out = io.BytesIO()
    image.save(out)
    return out.getvalue()


async def issue(session, user, order, kind):
    if kind not in KINDS:
        raise HTTPException(422, "Неизвестный документ")
    if not order.items or order.status in ("draft", "cancelled"):
        raise HTTPException(409, "Документ доступен для действующего заказа с товарами")
    organization = await session.get(Organization, 1)
    seller = organization.data if organization else {}
    required = ["legal_name", "inn", "address", "signer", "position"]
    if kind in ("invoice", "invoice_qr"):
        required += ["bank", "bik", "account", "correspondent"]
    missing = [FIELDS[k] for k in required if not seller.get(k)]
    if missing:
        raise HTTPException(422, "Заполните настройки организации: " + ", ".join(missing))
    profile = await session.get(Party, order.customer_id)
    buyer = {
        "name": order.customer.name,
        "inn": order.customer.inn or "",
        "kpp": profile.kpp if profile else "",
        "address": profile.address if profile else "",
        "contact": order.contact_name or "",
        "phone": order.phone or "",
    }
    if kind == "upd" and not buyer["address"]:
        raise HTTPException(422, "Для УПД заполните адрес контрагента")
    tax_rate = (
        Decimal(seller.get("tax_rate", "0")) if seller.get("tax_mode") == "included" else Decimal(0)
    )
    lines = []
    for i in order.items:
        total = i.price * i.qty
        tax = rounded(total * tax_rate / (100 + tax_rate)) if tax_rate else Decimal(0)
        lines.append(
            {
                "brand": i.brand,
                "code": i.code,
                "name": i.name or "",
                "qty": i.qty,
                "price": str(i.price),
                "total": str(total),
                "tax": str(tax),
                "net": str(total - tax),
            }
        )
    snapshot = {
        "seller": dict(seller),
        "buyer": buyer,
        "order_number": order.number,
        "date": datetime.now(TZ).strftime("%d.%m.%Y"),
        "lines": lines,
        "total": str(order.total),
        "tax_rate": str(tax_rate),
        "tax_total": str(sum((Decimal(l["tax"]) for l in lines), Decimal(0))),
        "comment": order.comment or "",
    }
    result = PrintDocument(order_id=order.id, kind=kind, snapshot=snapshot, actor_id=user.id)
    session.add(result)
    await session.flush()
    result.snapshot = {**snapshot, "number": f"{result.id}/{datetime.now(TZ).year}"}
    return result
