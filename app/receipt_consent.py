"""Действующие условия одного чека при онлайн-оплате заказа."""

from app.config import Settings

RECEIPT_CONSENT_TEXT = "При оплате картой я соглашаюсь получить один чек полного расчёта."
CHECKOUT_RECEIPT_VERSION = "single-v2"


def offers_single_receipt(settings: Settings) -> bool:
    return (
        settings.tbank_live_enabled
        and settings.tbank_receipt_mode == "tbank"
        and settings.tbank_receipt_payment_method == "full_payment_on_consent"
    )
