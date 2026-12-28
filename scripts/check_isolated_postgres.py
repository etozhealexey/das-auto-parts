"""Две проверки на новой временной базе явно заданного локального PostgreSQL."""

import asyncio
import os
import sys
from uuid import uuid4

import asyncpg
from sqlalchemy.engine import URL, make_url


async def main(url: URL):
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("127.0.0.1", "::1", "localhost")
        or url.query
        or url.database != "postgres"
    ):
        raise SystemExit("Требуется локальная служебная БД postgres без параметров подключения")
    admin = await asyncpg.connect(
        database="postgres",
        user=url.username,
        password=url.password,
        host=url.host,
        port=url.port or 5432,
    )
    name = "dap_test_" + uuid4().hex
    try:
        await admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            test = url.set(drivername="postgresql+asyncpg", database=name)
            connection = test.render_as_string(hide_password=False)
            env = dict(
                os.environ,
                DATABASE_URL=connection,
                CRM_TEST_DATABASE_URL=connection,
                CHECKOUT_TEST_DATABASE_URL=connection,
                APP_ENV="local",
                PRICE_PROVIDER="demo",
                V01_ENABLED="false",
                SUPPLIER_ORDERS_ENABLED="false",
                TBANK_DEMO_ENABLED="false",
                TBANK_LIVE_ENABLED="false",
                PASSWORD_RESET_ENABLED="false",
                TELEGRAM_ORDER_NOTIFICATIONS_ENABLED="false",
                PRICE_LIST_URL="",
                PRICE_LIST_SOURCE="url",
                AUTOEURO_API_KEY="",
                AUTOEURO_DELIVERY_KEY="",
                PRICE_MARKUP_PERCENT="20",
                DELIVERY_EXTRA_DAYS="0",
            )
            env.pop("CHECKS_ADMIN_DATABASE_URL", None)
            for module in ("scripts.check_checkout_concurrency", "scripts.check_crm_postgres"):
                proc = await asyncio.create_subprocess_exec(sys.executable, "-m", module, env=env)
                try:
                    async with asyncio.timeout(180):
                        if await proc.wait():
                            raise SystemExit(f"Сбой проверки {module}")
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
        finally:
            await admin.execute(f'DROP DATABASE "{name}"')
    finally:
        await admin.close()


if __name__ == "__main__":
    dsn = os.environ.get("CHECKS_ADMIN_DATABASE_URL")
    if not dsn:
        raise SystemExit("Задайте CHECKS_ADMIN_DATABASE_URL для изолированных проверок PostgreSQL")
    asyncio.run(main(make_url(dsn)))
