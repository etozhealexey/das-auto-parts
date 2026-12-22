"""Проверки фоновых служб systemd от непривилегированного пользователя."""

import asyncio
import os
import time
from pathlib import Path

# Интервалы в секундах с запасом на время выполнения и разброс запуска.
PERIODS = {
    "backup": 26 * 3600,
    "offer-cleanup": 5 * 3600,
    "tbank-reconcile": 20 * 60,
    "daily-report": 26 * 3600,
}
HEARTBEAT = Path("/var/lib/das-auto-parts-pricelist/heartbeat")


def worker_ok(marker, now, interval_minutes):
    try:
        # Два интервала и 10 минут на скачивание и замену данных.
        return now - marker.stat().st_mtime <= max(1, interval_minutes) * 120 + 600 and (
            marker.read_text() == "ok"
        )
    except FileNotFoundError:
        # Первый запуск может загружать полный файл.
        try:
            return False if now - marker.parent.stat().st_ctime > 600 else None
        except OSError:
            return False
    except (OSError, UnicodeError):
        return False


def timestamp(unit, key):
    value = unit.get(key, "").removeprefix("@")
    return int(value) if value.isdecimal() else 0


def timer_ok(timer, service, now, max_age):
    if (
        timer.get("ActiveState") != "active"
        or timer.get("Result", "success") != "success"
        or service.get("Result") != "success"
        or service.get("ActiveState") == "failed"
    ):
        return False
    if service.get("ActiveState") == "activating":
        # Для Type=oneshot при каждом старте сбрасывается время завершения.
        started = timestamp(service, "ExecMainStartTimestamp")
        return None if started and now - started <= min(max_age, 3600) else False
    last_exit = timestamp(service, "ExecMainExitTimestamp")
    if last_exit:
        return now - last_exit <= max_age
    # Новый таймер ещё не отработал или старая служба выгружена из памяти systemd.
    return None if now - timestamp(timer, "ActiveEnterTimestamp") <= max_age else False


def parse_units(output, now, watch_price):
    units = {}
    for block in output.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in fields:
            units[fields["Id"].removeprefix("das-auto-parts-")] = fields
    results = {
        name: timer_ok(units.get(name + ".timer", {}), units.get(name + ".service", {}), now, age)
        for name, age in PERIODS.items()
    }
    if watch_price:
        results["pricelist"] = units.get("pricelist.service", {}).get("ActiveState") == "active"
    return results


async def service_checks(watch_price):
    names = [name + ext for name in PERIODS for ext in (".service", ".timer")]
    if watch_price:
        names.append("pricelist.service")
    try:
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/systemctl",
            "show",
            "--timestamp=unix",
            "--property=Id,ActiveState,Result,ExecMainExitTimestamp,ExecMainStartTimestamp,ActiveEnterTimestamp",
            *("das-auto-parts-" + name for name in names),
            env={**os.environ, "LC_ALL": "C"},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=6)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if not process.returncode and b"Id=" in output:
            return {"systemd": True, **parse_units(output.decode(), time.time(), watch_price)}
    except (OSError, UnicodeError, TimeoutError):
        pass
    return {"systemd": False}
