import smtplib
import ssl
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services import password_reset_mail as mail

CONFIG = {
    "password_reset_enabled": True,
    "password_reset_public_origin": "https://store.example.test/",
    "password_reset_smtp_host": "smtp.example.test",
    "password_reset_smtp_user": "mailer",
    "password_reset_smtp_password": "synthetic-mail-password",
    "password_reset_from_email": "accounts@example.test",
}


def configure(monkeypatch, **changes):
    settings = Settings(_env_file=None, **(CONFIG | changes))
    monkeypatch.setattr(mail, "get_settings", lambda: settings)


@pytest.mark.parametrize("security,port", [("ssl", 465), ("starttls", 587)])
async def test_delivery_uses_tls_single_envelope_and_fragment(monkeypatch, security, port):
    configure(monkeypatch, password_reset_smtp_security=security, password_reset_smtp_port=port)
    transport = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP_SSL" if security == "ssl" else "SMTP", transport)
    server = transport.return_value.__enter__.return_value
    server.send_message.return_value = {}
    email = "reader+parts@example.test"
    assert await mail.send_password_reset_email(email, "test_token-123") is True
    assert transport.call_args.args == ("smtp.example.test", port)
    if security == "starttls":
        context = server.starttls.call_args.kwargs["context"]
        assert [call[0] for call in server.method_calls] == ["starttls", "login", "send_message"]
    else:
        context = transport.call_args.kwargs["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    server.login.assert_called_once_with("mailer", "synthetic-mail-password")
    (message,) = server.send_message.call_args.args
    assert server.send_message.call_args.kwargs == {
        "from_addr": CONFIG["password_reset_from_email"],
        "to_addrs": [email],
    }
    assert str(message["To"]) == email
    assert str(message["From"]) == CONFIG["password_reset_from_email"]
    assert message.get_content_type() == "text/plain"
    assert "https://store.example.test/reset-password#token=test_token-123" in message.get_content()
    assert "test_token-123" not in str(message.items())
    assert "synthetic-mail-password" not in message.as_string()


@pytest.mark.parametrize(
    "email",
    [
        "one@example.test,other@example.test",
        "a@example.test\r\nBcc: other@example.test",
        "name@example.test(comment)",
    ],
)
async def test_invalid_recipient_never_connects(monkeypatch, email):
    configure(monkeypatch)
    transport = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP_SSL", transport)
    assert await mail.send_password_reset_email(email, "token") is False
    transport.assert_not_called()


async def test_unavailable_transport_masks_smtp_error(monkeypatch, caplog):
    configure(monkeypatch)
    transport = MagicMock(
        side_effect=smtplib.SMTPDataError(451, b"synthetic-mail-password test_token-123")
    )
    monkeypatch.setattr(smtplib, "SMTP_SSL", transport)
    assert await mail.send_password_reset_email("test@example.test", "test_token-123") is False
    assert "synthetic-mail-password" not in caplog.text and "test_token-123" not in caplog.text


async def test_starttls_refusal_never_sends_credentials_or_message(monkeypatch):
    configure(monkeypatch, password_reset_smtp_security="starttls", password_reset_smtp_port=587)
    transport = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP", transport)
    server = transport.return_value.__enter__.return_value
    server.starttls.side_effect = smtplib.SMTPNotSupportedError("TLS unavailable")
    assert await mail.send_password_reset_email("test@example.test", "token") is False
    server.login.assert_not_called()
    server.send_message.assert_not_called()


async def test_disabled_transport_never_connects(monkeypatch):
    monkeypatch.setattr(mail, "get_settings", lambda: Settings(_env_file=None))
    transport = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP_SSL", transport)
    assert await mail.send_password_reset_email("test@example.test", "token") is False
    transport.assert_not_called()


@pytest.mark.parametrize(
    "patch",
    [
        {"password_reset_public_origin": "http://store.example.test"},
        {"password_reset_public_origin": "https://store.example.test/path"},
        {"password_reset_public_origin": "https://store.example.test?x=1"},
        {"password_reset_from_email": "user@example.test\nBcc: another@example.test"},
        {"password_reset_smtp_host": ""},
        {"password_reset_smtp_port": 65536},
        {"password_reset_smtp_security": "none"},
        {"password_reset_smtp_user": ""},
        {"password_reset_smtp_password": ""},
    ],
)
def test_invalid_config_fails_without_exposing_credentials(patch):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, **(CONFIG | patch))
    assert "synthetic-mail-password" not in str(error.value)
    assert "synthetic-mail-password" not in repr(Settings(_env_file=None, **CONFIG))


def test_production_requires_configured_store_host():
    production = {"app_env": "production", "secret_key": "x" * 48, "session_https_only": True}
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **CONFIG, **production, allowed_hosts=["different.example.test"])
    assert Settings(
        _env_file=None, **CONFIG, **production, allowed_hosts=["store.example.test"]
    ).password_reset_enabled
