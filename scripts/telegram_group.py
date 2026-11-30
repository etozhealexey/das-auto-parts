"""Получить TELEGRAM_CHAT_ID закрытой группы менеджеров по одноразовой команде."""

import getpass
import logging
import re
import secrets
import sys
import warnings
from math import ceil
from time import monotonic

import httpx

from app.config import get_settings
from app.services.telegram_group import private_group_id


class SetupError(Exception):
    """Сообщение владельцу без содержимого запроса или ответа Telegram."""


def bot_token() -> str:
    token = get_settings().telegram_bot_token.get_secret_value().strip()
    if not token:
        if not sys.stdin.isatty():
            raise SetupError("Задайте TELEGRAM_BOT_TOKEN или запустите команду в терминале.")
        with warnings.catch_warnings():
            # getpass может перейти на обычный ввод, если терминал не поддерживает скрытый.
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Токен бота от BotFather (скрытый ввод): ").strip()
    if not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", token):
        raise SetupError("Проверьте формат токена от BotFather.")
    return token


def bot_api(client: httpx.Client, method: str, **params):
    response = client.post(method, json=params)
    if response.status_code == 409:
        raise SetupError("Конфликт getUpdates: проверьте webhook и другие процессы опроса бота.")
    if response.status_code in (401, 404):
        raise SetupError("Telegram отклонил токен. Проверьте токен от BotFather.")
    if response.status_code != 200:
        raise SetupError(f"Ошибка Bot API (HTTP {response.status_code}).")
    data = response.json()
    if not isinstance(data, dict) or data.get("ok") is not True or "result" not in data:
        raise SetupError("Неожиданный ответ Bot API.")
    return data["result"]


def matching_group(update: dict, command: str) -> int | None:
    message = update.get("message")
    if (
        not isinstance(message, dict)
        or message.get("text") != command
        or "forward_origin" in message
    ):
        return None
    return private_group_id(message.get("chat"))


def discover_group(client: httpx.Client) -> int:
    bot = bot_api(client, "getMe")
    username = bot["username"]
    if bot.get("is_bot") is not True or not re.fullmatch(r"[A-Za-z0-9_]+", username):
        raise SetupError("Bot API не подтвердил имя бота.")
    command = f"/connect@{username} {secrets.token_hex(12)}"
    print(
        f"Добавьте @{username} обычным участником в закрытую группу менеджеров. "
        "Права администратора не нужны. В течение двух минут отправьте в этой группе команду:\n"
        f"{command}",
        file=sys.stderr,
        flush=True,
    )
    deadline = monotonic() + 120
    offset = 0
    while (remaining := deadline - monotonic()) > 0:
        updates = bot_api(
            client,
            "getUpdates",
            offset=offset,
            timeout=min(10, ceil(remaining)),
            allowed_updates=["message"],
        )
        if not isinstance(updates, list):
            raise SetupError("Неожиданный ответ getUpdates.")
        for update in updates:
            chat_id = matching_group(update, command)
            if chat_id is not None:
                if private_group_id(bot_api(client, "getChat", chat_id=chat_id)) != chat_id:
                    raise SetupError("Telegram не подтвердил закрытую группу с указанным ID.")
                return chat_id
            offset = update["update_id"] + 1
    raise SetupError("Время ожидания истекло. Запустите команду ещё раз для получения нового кода.")


def main(*, transport: httpx.BaseTransport | None = None) -> int:
    # HTTPX пишет URL с токеном на уровне INFO, а httpcore — на уровне DEBUG.
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        token = bot_token()
        with httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}/", transport=transport, timeout=15
        ) as client:
            print(discover_group(client))
        return 0
    except SetupError as exc:
        print(exc, file=sys.stderr)
    except KeyboardInterrupt:
        print("Прервано владельцем.", file=sys.stderr)
    except Exception:  # noqa: BLE001 — исключение HTTP-клиента может содержать токен
        # Ошибки настроек, транспорта и декодирования могут содержать секрет или текст сообщения.
        print(
            "Не удалось определить группу. Проверьте настройки, токен и связь с Telegram.",
            file=sys.stderr,
        )
    finally:
        logging.disable(previous_level)
    return 1


if __name__ == "__main__":
    sys.exit(main())
