import asyncio
import os
import signal
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from app.main import app
from app.services import supplier_orders, telegram_notifications
from app.services.pricelist import importer


async def test_storefront_runs_order_services_without_scheduling_import(monkeypatch):
    retry, notify, refresh = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(supplier_orders, "retry_loop", retry)
    monkeypatch.setattr(telegram_notifications, "notification_loop", notify)
    monkeypatch.setattr(importer, "refresh_loop", refresh)

    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        retry.assert_awaited_once()
        notify.assert_awaited_once()
        refresh.assert_not_called()


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_worker_finishes_current_import_on_stop(stop_signal):
    # Посылаем сигнал самому дочернему процессу в момент начала импорта.
    script = """
import asyncio
import logging
import os
import runpy
import sys

from app.services.pricelist import importer

async def run_import():
    os.kill(os.getpid(), int(sys.argv[1]))
    await asyncio.sleep(0.01)
    logging.getLogger('httpx').info('private-request-url')
    print('import finished')

importer.FIRST_CHECK_DELAY = 0.001
importer.run_import = run_import
runpy.run_module('scripts.pricelist_worker', run_name='__main__')
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(int(stop_signal))],
        env={**os.environ, "PRICE_LIST_SOURCE": "url", "PRICE_LIST_URL": "https://example.test/"},
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.stdout.splitlines() == ["import finished"]
    assert "private-request-url" not in result.stderr


def test_worker_exits_cleanly_with_disabled_source():
    result = subprocess.run(
        [sys.executable, "-m", "scripts.pricelist_worker"],
        env={**os.environ, "PRICE_LIST_SOURCE": "url", "PRICE_LIST_URL": ""},
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert "PRICE_LIST_URL" in result.stderr
