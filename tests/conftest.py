"""Общие настройки тестов. База данных и сеть не нужны.

Переменные окружения выставляются до первого импорта приложения, чтобы get_settings()
не зависел от локального .env (ключ API, адрес базы, провайдер цен).
"""

import os

os.environ["DATABASE_URL"] = "postgresql+asyncpg://test:test@localhost:5432/test"
os.environ["PRICE_PROVIDER"] = "demo"
os.environ["V01_ENABLED"] = "false"
os.environ["V01_PASSWORD_MD5"] = ""
os.environ["V01_LOGIN"] = ""
os.environ["PASSWORD_RESET_ENABLED"] = "false"
os.environ["TELEGRAM_ORDER_NOTIFICATIONS_ENABLED"] = "false"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_CHAT_ID"] = ""
os.environ["TELEGRAM_PUBLIC_ORIGIN"] = ""
os.environ["TBANK_DEMO_ENABLED"] = "false"
os.environ["TBANK_LIVE_ENABLED"] = "false"
os.environ["TBANK_ACCEPT_NEW_PAYMENTS"] = "true"
os.environ["TBANK_RECEIPT_MODE"] = ""
os.environ["TBANK_RECEIPT_TAXATION"] = ""
os.environ["TBANK_RECEIPT_TAX"] = ""
os.environ["TBANK_RECEIPT_PAYMENT_METHOD"] = ""
os.environ["TBANK_RECEIPT_FFD"] = ""
os.environ["TBANK_TERMINAL_KEY"] = ""
os.environ["TBANK_PASSWORD"] = ""
os.environ["TBANK_PUBLIC_ORIGIN"] = "http://localhost:8000"
os.environ["TBANK_NOTIFICATION_URL"] = ""
os.environ["TBANK_CA_FILE"] = ""
os.environ["PRICE_LIST_URL"] = ""
os.environ["SUPPLIER_ORDERS_ENABLED"] = "false"
os.environ["AUTOEURO_API_KEY"] = ""
os.environ["AUTOEURO_DELIVERY_KEY"] = ""
os.environ["AUTOEURO_BASE_URL"] = "https://api.autoeuro.test/api/v2/json"
os.environ["PRICE_MARKUP_PERCENT"] = "20"
os.environ["DELIVERY_EXTRA_DAYS"] = "0"
os.environ["PRICE_CACHE_TTL_MINUTES"] = "30"

import pytest

from tests.fake_autoeuro import FakeAutoEuro


@pytest.fixture
def fake_api() -> FakeAutoEuro:
    """Поддельный сервер autoeuro с данными из реальных образцов ответов."""
    return FakeAutoEuro()
