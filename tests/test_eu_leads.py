from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from deploy.dasautopartseu import mailer

BODY = "Тип: Подбор\nИмя: Проверка\nТелефон: 00000000000\nДеталь: тест 🔧\nVIN: TEST"
DATA = b"To: ignored@example.invalid\r\n\r\n" + BODY.encode()


@pytest.mark.parametrize("mail_ok", [False, True])
def test_both_channels_independent(tmp_path, monkeypatch, mail_ok):
    smtp = Mock(return_value=mail_ok)
    if not mail_ok:
        smtp.side_effect = OSError
    monkeypatch.setattr(mailer, "send_email", smtp)
    assert mailer.send(DATA, tmp_path)
    smtp.assert_called_once_with(BODY)
    files = list(tmp_path.iterdir())
    assert len(files) == 1 and files[0].read_text() == BODY
    assert files[0].stat().st_mode & 0o777 == 0o640
    assert mailer.send(DATA, tmp_path / "missing") is mail_ok
    assert not mailer.send(b"empty", tmp_path)
    assert smtp.call_count == 2


@pytest.mark.parametrize("mode", ["short", "long", "public", "offline", "uncertain"])
async def test_delivery(tmp_path, mode):
    from scripts import eu_leads

    body = BODY * (100 if mode == "long" else 1)
    mailer.enqueue(body, tmp_path)
    settings = SimpleNamespace(telegram_chat_id="-123", telegram_bot_token=SecretStr("fake"))
    calls = []

    def respond(request):
        method = request.url.path.split("/")[-1]
        calls.append(method)
        if method == "getChat":
            if mode == "offline":
                raise httpx.ConnectError("unavailable")
            result = {"id": -123, "type": "supergroup"}
            if mode == "public":
                result["username"] = "public"
        else:
            if mode == "uncertain":
                raise httpx.ReadTimeout("timeout")
            assert b"dasautopartseu.ru" in request.content
            assert "Деталь".encode() in request.content
            result = {"message_id": 42}
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.MockTransport(respond) as transport:
        delay = await eu_leads.drain(tmp_path, settings, transport)
    if mode in ("public", "offline"):
        assert calls == ["getChat"] and delay >= 30
        assert len(list(tmp_path.glob("*.lead"))) == 1
    elif mode == "uncertain":
        assert len(list(tmp_path.glob("*.review"))) == 1
        assert not list(tmp_path.glob("*.lead"))
    else:
        assert calls == ["getChat", "sendDocument" if mode == "long" else "sendMessage"]
        assert not list(tmp_path.iterdir())


async def test_rejected_document_does_not_block_next_message(tmp_path):
    from scripts import eu_leads

    (tmp_path / "000.lead").write_text(BODY * 100)
    (tmp_path / "111.lead").write_text(BODY)
    settings = SimpleNamespace(telegram_chat_id="-123", telegram_bot_token=SecretStr("fake"))

    def respond(request):
        method = request.url.path.split("/")[-1]
        if method == "sendDocument":
            return httpx.Response(403, json={"ok": False})
        result = {"id": -123, "type": "group"} if method == "getChat" else {"message_id": 1}
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.MockTransport(respond) as transport:
        for _ in range(2):
            await eu_leads.drain(tmp_path, settings, transport)
    assert not (tmp_path / "111.lead").exists()
    assert [p.read_text() for p in tmp_path.glob("*.lead")] == [BODY * 100]
