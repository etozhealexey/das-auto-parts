import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from scripts import telegram_group

TOKEN = "123456:synthetic_test_token"
BOT = "TestShop_bot"
MARKER = "abc123"
COMMAND = f"/connect@{BOT} {MARKER}"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    settings = SimpleNamespace(telegram_bot_token=SecretStr(TOKEN))
    monkeypatch.setattr(telegram_group, "get_settings", lambda: settings)
    monkeypatch.setattr(telegram_group.secrets, "token_hex", lambda _: MARKER)
    return settings


def update(chat, text=COMMAND, **extra):
    return {"message": {"chat": chat, "text": text, **extra}}


def ok(result):
    return httpx.Response(200, json={"ok": True, "result": result})


@pytest.mark.parametrize("group_type", ["group", "supergroup"])
def test_only_prints_closed_group_that_received_exact_command(group_type, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    closed = {"type": group_type, "id": -1001234567890}
    ignored = [
        update({"type": "private", "id": 811}),
        update({"type": "channel", "id": -812}),
        update({"type": "supergroup", "username": "public_group", "id": -813}),
        update({"type": "supergroup", "active_usernames": ["also_public"], "id": -817}),
        update({"type": "group", "id": 814}),
        update({"type": "group", "id": "-815"}),
        update(closed, "/connect@OtherBot abc123"),
        update(closed, f"/connect@{BOT} old-code"),
        update(closed, f"{COMMAND} extra"),
        update(closed, forward_origin={"type": "user"}),
        {"edited_message": {"chat": closed, "text": COMMAND}},
        {"channel_post": {"chat": closed, "text": COMMAND}},
        update({"type": "private", "id": 816}, "личная переписка"),
    ]
    calls = []

    def respond(request):
        assert request.url.host == "api.telegram.org"
        assert request.method == "POST"
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            return ok({"is_bot": True, "username": BOT})
        data = json.loads(request.content)
        if method == "getChat":
            assert data == {"chat_id": closed["id"]}
            return ok(closed)
        assert data["allowed_updates"] == ["message"]
        if len(calls) == 2:
            return ok([dict(item, update_id=i) for i, item in enumerate(ignored, 1)])
        assert data["offset"] == len(ignored) + 1
        return ok([dict(update(closed), update_id=len(ignored) + 1)])

    assert telegram_group.main(transport=httpx.MockTransport(respond)) == 0
    out, err = capsys.readouterr()
    assert out == "-1001234567890\n"
    assert COMMAND in err
    assert calls == ["getMe", "getUpdates", "getUpdates", "getChat"]
    assert TOKEN not in out + err + caplog.text
    assert "личная переписка" not in out + err + caplog.text


@pytest.mark.parametrize("failure", ["webhook", "bad-token", "network", "malformed"])
def test_safe_failures_without_changing_webhook(failure, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    calls = []

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            return ok({"is_bot": True, "username": BOT})
        if failure == "network":
            raise httpx.ConnectError(f"network error at {request.url}")
        if failure == "malformed":
            return httpx.Response(200, text="приватные данные")
        return httpx.Response(
            409 if failure == "webhook" else 401,
            json={"ok": False, "description": f"приватные данные {TOKEN}"},
        )

    assert telegram_group.main(transport=httpx.MockTransport(respond)) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err
    assert calls == ["getMe", "getUpdates"]
    assert TOKEN not in err + caplog.text
    assert "приватные данные" not in err + caplog.text
    if failure == "webhook":
        assert "webhook" in err


def test_poll_has_a_deadline(monkeypatch, capsys):
    now = 1000
    monkeypatch.setattr(telegram_group, "monotonic", lambda: now)

    def respond(request):
        nonlocal now
        if request.url.path.endswith("/getMe"):
            return ok({"is_bot": True, "username": BOT})
        now += 1000
        return ok([])

    assert telegram_group.main(transport=httpx.MockTransport(respond)) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "истекло" in err.lower()


def test_missing_token_without_terminal_exits_before_network(settings, monkeypatch, capsys):
    settings.telegram_bot_token = SecretStr("")
    monkeypatch.setattr(telegram_group.sys.stdin, "isatty", lambda: False)
    assert telegram_group.main(transport=httpx.MockTransport(lambda _: pytest.fail())) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "TELEGRAM_BOT_TOKEN" in err


def test_getpass_for_terminal_when_secret_is_unset(settings, monkeypatch, capsys):
    settings.telegram_bot_token = SecretStr("")
    monkeypatch.setattr(telegram_group.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(telegram_group.getpass, "getpass", lambda _: TOKEN)
    methods = []

    def respond(request):
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "getMe":
            return ok({"is_bot": True, "username": BOT})
        chat = {"type": "group", "id": -200}
        if method == "getChat":
            return ok(chat)
        return ok([dict(update(chat), update_id=1)])

    assert telegram_group.main(transport=httpx.MockTransport(respond)) == 0
    out, err = capsys.readouterr()
    assert out == "-200\n"
    assert methods == ["getMe", "getUpdates", "getChat"]
    assert TOKEN not in out + err


def test_getpass_aborts_when_terminal_would_echo(settings, monkeypatch, capsys):
    import warnings

    settings.telegram_bot_token = SecretStr("")
    monkeypatch.setattr(telegram_group.sys.stdin, "isatty", lambda: True)

    def echoing_input(_):
        warnings.warn("echoing", telegram_group.getpass.GetPassWarning, stacklevel=1)
        pytest.fail("Обычный ввод раскрыл бы токен")

    monkeypatch.setattr(telegram_group.getpass, "getpass", echoing_input)
    assert telegram_group.main(transport=httpx.MockTransport(lambda _: pytest.fail())) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "echoing" not in err


@pytest.mark.parametrize(
    "changes",
    [
        {"active_usernames": ["sensitive_group_name"]},
        {"username": "sensitive_group_name"},
        {"id": -999},
        {"type": "channel"},
    ],
)
def test_refuses_unconfirmed_group_after_get_chat(changes, capsys):
    chat = {"type": "supergroup", "id": -123}
    calls = []

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            return ok({"is_bot": True, "username": BOT})
        if method == "getUpdates":
            return ok([dict(update(chat), update_id=1)])
        assert method == "getChat"
        assert json.loads(request.content) == {"chat_id": chat["id"]}
        return ok(chat | changes)

    assert telegram_group.main(transport=httpx.MockTransport(respond)) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "Telegram не подтвердил закрытую группу" in err
    assert "sensitive_group_name" not in err
    assert calls == ["getMe", "getUpdates", "getChat"]
