"""Один проход сверки по PaymentId. Запуск: python -m scripts.reconcile_tbank."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import SessionLocal, engine
from app.services import acquiring
from app.services.tbank import TBankClient, TBankError

log = logging.getLogger(__name__)
MIN_AGE = timedelta(minutes=5)
BATCH_SIZE = 20
ATTEMPT_TIMEOUT = 11
RUN_TIMEOUT = 230


@dataclass
class Result:
    checked: int = 0
    skipped: int = 0
    failed: int = 0


async def reconcile(factory, client: TBankClient) -> Result:
    result = Result()
    async with factory() as session:
        attempts = await acquiring.payments_to_recheck(
            session, client, datetime.now(UTC) - MIN_AGE, BATCH_SIZE
        )
    for attempt in attempts:
        try:
            async with asyncio.timeout(ATTEMPT_TIMEOUT), factory() as session:
                checked = await acquiring.recheck_payment(session, client, *attempt)
            if checked:
                result.checked += 1
            else:
                result.skipped += 1
        except (acquiring.AcquiringError, TBankError, SQLAlchemyError, OSError) as exc:
            # Ответы банка и исключения БД могут содержать платёжные данные.
            log.warning("Не удалось сверить платёж Т-Банка (%s)", type(exc).__name__)
            result.failed += 1
    return result


async def main() -> int:
    settings = get_settings()
    if not settings.tbank_live_enabled:
        return 0
    try:
        async with asyncio.timeout(RUN_TIMEOUT):
            result = await reconcile(SessionLocal, TBankClient(settings))
        print(f"checked={result.checked} skipped={result.skipped} failed={result.failed}")
        return int(result.failed != 0)
    except (TBankError, SQLAlchemyError, OSError) as exc:
        log.error("Сверка Т-Банка прервана (%s)", type(exc).__name__)
        return 1
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
