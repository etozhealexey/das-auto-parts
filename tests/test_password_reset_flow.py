"""Восстановление пароля через формы магазина на изолированной тестовой базе."""

import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, update

from app.config import get_settings
from app.models import Customer, CustomerSession
from app.rate_limit import RateLimit
from tests import test_cart_flow as fixtures
from tests.helpers import shop_post
from tests.test_account import promote

client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider

EMAIL = "demo@test.ru"  # покупатель из фикстуры магазина
OLD_PASSWORD = "demo1234"
NEW_PASSWORD = "updated-test-password"


@pytest.fixture
def outbox(monkeypatch):
    messages = []

    async def record(email, token):
        messages.append((email, token))
        return True

    monkeypatch.setattr(get_settings(), "password_reset_enabled", True)
    monkeypatch.setattr("app.routers.password_reset.send_password_reset_email", record)
    monkeypatch.setattr("app.routers.password_reset.reset_requests", RateLimit(20, 60))
    monkeypatch.setattr("app.routers.password_reset.reset_submissions", RateLimit(20, 60))
    return messages


def csrf(page):
    assert page.status_code == 200
    return re.search(r'name="csrf" value="([^"]+)"', page.text)[1]


def submit(client, path, **fields):
    form_token = csrf(client.get(path))
    return client.post(path, data={"csrf": form_token, **fields}, follow_redirects=False)


def request_link(client, outbox):
    response = submit(client, "/forgot-password", email=EMAIL)
    assert response.status_code == 200
    ((recipient, token),) = outbox
    assert recipient == EMAIL and token
    assert token not in response.text
    return token


def login(client, password):
    return shop_post(
        client, "/login", data={"email": EMAIL, "password": password}, follow_redirects=False
    )


def test_login_links_to_password_recovery_when_enabled(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "password_reset_enabled", True)
    page = client.get("/login")
    assert 'href="/forgot-password"' in page.text and "Забыли пароль?" in page.text
    assert 'name="email"' in client.get("/forgot-password").text


def test_known_unknown_and_repeated_requests_show_the_same_confirmation(client, outbox):
    known = submit(client, "/forgot-password", email=EMAIL.upper())
    ((recipient, token),) = outbox
    assert recipient == EMAIL and token
    missing = submit(client, "/forgot-password", email="missing@example.test")
    repeated = submit(client, "/forgot-password", email=EMAIL)
    assert known.status_code == missing.status_code == repeated.status_code == 200
    assert known.text == missing.text == repeated.text
    assert "отправим письмо" in known.text
    assert outbox == [(recipient, token)]
    assert token not in known.text and EMAIL not in known.text.lower()
    assert "location" not in known.headers


def test_reset_changes_login_and_revokes_shop_and_crm_sessions(client, outbox, db_sessionmaker):
    promote(db_sessionmaker)
    with TestClient(client.app) as shop, TestClient(client.app) as crm:
        assert login(shop, OLD_PASSWORD).status_code == 303
        assert login(crm, OLD_PASSWORD).status_code == 303
        assert shop.get("/garage", follow_redirects=False).status_code == 200
        assert crm.get("/crm/", follow_redirects=False).status_code == 200

        token = request_link(client, outbox)
        link = client.get(f"/reset-password#token={token}")
        assert token not in link.text
        assert "no-store" in link.headers["cache-control"]
        assert 'name="token"' in link.text
        fields = {
            "csrf": csrf(link),
            "token": token,
            "password": NEW_PASSWORD,
            "password2": NEW_PASSWORD,
        }
        reset = client.post("/reset-password", data=fields, follow_redirects=False)
        assert reset.status_code == 303
        assert reset.headers["location"] == "/login?password_reset=1"
        assert token not in reset.text
        for browser, path in [(shop, "/garage"), (crm, "/crm/")]:
            denied = browser.get(path, follow_redirects=False)
            assert denied.status_code == 303 and denied.headers["location"].startswith("/login")

    assert (
        submit(
            client, "/reset-password", token=token, password=OLD_PASSWORD, password2=OLD_PASSWORD
        ).status_code
        == 400
    )
    assert login(client, OLD_PASSWORD).status_code == 401
    assert login(client, NEW_PASSWORD).status_code == 303
    assert client.get("/garage", follow_redirects=False).status_code == 200


def test_invalid_password_leaves_link_usable(client, outbox):
    token = request_link(client, outbox)
    for first, second in [("short", "short"), (NEW_PASSWORD, "mismatch")]:
        invalid = submit(client, "/reset-password", token=token, password=first, password2=second)
        assert invalid.status_code == 400
        assert first not in invalid.text and second not in invalid.text
        assert re.search(r'name="token" value="([^"]+)"', invalid.text)[1] == token
        assert "no-store" in invalid.headers["cache-control"]
    assert (
        submit(
            client, "/reset-password", token=token, password=NEW_PASSWORD, password2=NEW_PASSWORD
        ).status_code
        == 303
    )


def test_expired_link_keeps_old_password(client, outbox, db_sessionmaker):
    token = request_link(client, outbox)

    async def expire():
        async with db_sessionmaker() as session:
            await session.execute(
                update(Customer)
                .where(Customer.email == EMAIL)
                .values(reset_requested_at=datetime.now(UTC) - timedelta(hours=1))
            )
            await session.commit()

    asyncio.run(expire())
    rejected = submit(
        client, "/reset-password", token=token, password=NEW_PASSWORD, password2=NEW_PASSWORD
    )
    assert rejected.status_code == 400 and token not in rejected.text
    assert login(client, NEW_PASSWORD).status_code == 401
    assert login(client, OLD_PASSWORD).status_code == 303


def test_recovery_forms_require_csrf_before_sending_or_changing_password(client, outbox):
    client.get("/forgot-password")
    assert client.post("/forgot-password", data={"email": EMAIL}).status_code == 403
    assert not outbox
    token = request_link(client, outbox)
    fields = {"token": token, "password": NEW_PASSWORD, "password2": NEW_PASSWORD}
    assert client.post("/reset-password", data=fields).status_code == 403
    assert submit(client, "/reset-password", **fields).status_code == 303


def test_request_limit_counts_different_addresses_from_one_ip(client, outbox, monkeypatch):
    monkeypatch.setattr("app.routers.password_reset.reset_requests", RateLimit(1, 60))
    assert submit(client, "/forgot-password", email="missing@example.test").status_code == 200
    limited = submit(client, "/forgot-password", email=EMAIL)
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    assert not outbox


def test_disabled_recovery_hides_link_and_rejects_both_forms(client, outbox, monkeypatch):
    token = request_link(client, outbox)
    monkeypatch.setattr(get_settings(), "password_reset_enabled", False)
    page = client.get("/login")
    assert "Забыли пароль?" not in page.text and 'href="/forgot-password"' not in page.text
    for path, data in [
        ("/forgot-password", {"email": EMAIL}),
        ("/reset-password", {"token": token, "password": NEW_PASSWORD, "password2": NEW_PASSWORD}),
    ]:
        assert client.get(path).status_code == 503
        assert (
            client.post(path, data={"csrf": csrf(page), **data}, follow_redirects=False).status_code
            == 503
        )
    assert len(outbox) == 1
    assert login(client, OLD_PASSWORD).status_code == 303


@pytest.mark.parametrize("path", ["/forgot-password", "/reset-password"])
def test_form_referrer_policy_and_signed_in_header(client, outbox, path):
    assert login(client, OLD_PASSWORD).status_code == 303
    page = client.get(path)
    assert page.status_code == 200
    assert page.headers["referrer-policy"] == "same-origin"
    assert "Юрий" in page.text and 'action="/logout"' in page.text


@pytest.mark.parametrize("path", ["/forgot-password", "/reset-password"])
def test_revoked_session_can_submit_form_after_cart_load(client, outbox, db_sessionmaker, path):
    if path == "/reset-password":
        token = request_link(client, outbox)
        fields = {"token": token, "password": NEW_PASSWORD, "password2": NEW_PASSWORD}
    else:
        fields = {"email": EMAIL}

    assert login(client, OLD_PASSWORD).status_code == 303

    async def revoke():
        async with db_sessionmaker() as session:
            await session.execute(delete(CustomerSession).where(CustomerSession.customer_id == 1))
            await session.commit()

    asyncio.run(revoke())
    page = client.get(path)
    form_token = csrf(page)
    assert 'action="/logout"' not in page.text
    assert client.get("/api/v1/cart").status_code == 200
    result = client.post(path, data={"csrf": form_token, **fields}, follow_redirects=False)
    if path == "/reset-password":
        assert result.status_code == 303 and result.headers["location"] == "/login?password_reset=1"
    else:
        assert result.status_code == 200 and len(outbox) == 1


@pytest.mark.parametrize("success_at", [2, 3, None])
def test_transient_mail_failure_retries_same_link(
    client, outbox, monkeypatch, success_at, caplog
):
    monkeypatch.setattr("app.routers.password_reset.RETRY_DELAYS", (0, 0), raising=False)

    async def send(address, token):
        outbox.append((address, token))
        return len(outbox) == success_at

    monkeypatch.setattr("app.routers.password_reset.send_password_reset_email", send)
    response = submit(client, "/forgot-password", email=EMAIL)
    assert response.status_code == 200
    assert len(outbox) == (success_at or 3)
    assert len(set(outbox)) == 1
    assert outbox[0][1] not in caplog.text and EMAIL not in caplog.text
    if success_at:
        response = submit(
            client, "/reset-password", token=outbox[0][1], password=NEW_PASSWORD,
            password2=NEW_PASSWORD,
        )
        assert response.status_code == 303


def test_mail_retry_skips_superseded_token(client, outbox, monkeypatch, db_sessionmaker):
    monkeypatch.setattr("app.routers.password_reset.RETRY_DELAYS", (0, 0), raising=False)

    async def invalidated(address, token):
        outbox.append((address, token))
        async with db_sessionmaker.begin() as session:
            await session.execute(update(Customer).values(reset_token_hash=None))
        return False

    monkeypatch.setattr("app.routers.password_reset.send_password_reset_email", invalidated)
    request_link(client, outbox)
    assert len(outbox) == 1
