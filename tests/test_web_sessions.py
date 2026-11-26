"""Штатный вход, смена состояния форм и завершение входа в двух приложениях."""

import asyncio
import re

from sqlalchemy import func, select

from app.models import CustomerSession
from tests import test_cart_flow as fixtures
from tests.test_account import promote

client = fixtures.client
db_sessionmaker = fixtures.db_sessionmaker
checkout_provider = fixtures.checkout_provider


def test_login_rotates_form_token_and_logout_ends_session(client, db_sessionmaker):
    async def active_sessions():
        async with db_sessionmaker() as session:
            return await session.scalar(select(func.count(CustomerSession.token_hash)))

    promote(db_sessionmaker)
    before = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text)[1]
    response = client.post(
        "/login", data={"email": "demo@test.ru", "password": "demo1234", "csrf": before},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/crm/").status_code == 200
    after = re.search(r'name="csrf" value="([^"]+)"', client.get("/cart").text)[1]
    assert before != after
    assert asyncio.run(active_sessions()) == 1
    assert client.post("/logout", data={"csrf": after}, follow_redirects=False).status_code == 303
    assert asyncio.run(active_sessions()) == 0
    for path in ("/garage", "/crm/"):
        assert client.get(path, follow_redirects=False).headers["location"].startswith("/login")


def test_first_shop_and_crm_tabs_share_new_form_token(client, db_sessionmaker):
    promote(db_sessionmaker)
    token_pattern = r'name="csrf" value="([^"]+)"'
    guest_token = re.search(token_pattern, client.get("/login").text)[1]
    response = client.post(
        "/login", data={"email": "demo@test.ru", "password": "demo1234", "csrf": guest_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    # Both tabs open with exactly the cookie sent by the login response.
    headers = {"Cookie": "session=" + response.cookies["session"]}
    cart = client.get("/cart", headers=headers)
    settings = client.get("/crm/settings", headers=headers)
    shop_token = re.search(token_pattern, cart.text)[1]
    crm_token = re.search(token_pattern, settings.text)[1]
    assert shop_token == crm_token and shop_token != guest_token


def test_shop_forms_require_token_and_same_origin(client):
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text)[1]
    for path in ("/login", "/register", "/logout", "/cart/add", "/cart/update", "/cart/remove", "/checkout"):
        assert client.post(path, data={"item_id": "1"}).status_code == 403
        response = client.post(
            path, data={"csrf": token, "item_id": "1"}, headers={"Origin": "https://other.example"}
        )
        assert response.status_code == 403
    response = client.post("/login", data={"csrf": token}, headers={"Origin": "http://testserver"})
    assert response.status_code == 401


def test_login_and_register_share_rate_limit(client, monkeypatch):
    from app.rate_limit import RateLimit
    from tests.helpers import shop_post

    monkeypatch.setattr("app.routers.auth.auth_attempts", RateLimit(2, 60))
    now = [100]
    monkeypatch.setattr("app.rate_limit.monotonic", lambda: now[0])
    assert shop_post(client, "/login").status_code == 401
    assert shop_post(client, "/register").status_code == 400
    limited = shop_post(client, "/register")
    assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
    now[0] += 60
    assert shop_post(client, "/login").status_code == 401


async def test_old_customer_session_requires_new_login(db_sessionmaker):
    from starlette.requests import Request

    from app.deps import get_current_customer

    request = Request({"type": "http", "session": {"customer_id": 1}})
    async with db_sessionmaker() as session:
        assert await get_current_customer(request, session) is None
    assert "customer_id" not in request.session


async def test_password_jobs_leave_event_loop_free_and_bound_concurrency():
    import threading

    import pytest
    from fastapi import HTTPException

    from app.routers.auth import password_work

    release = threading.Event()
    running = 0
    peak = 0
    lock = threading.Lock()
    both_started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def blocked_job():
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
            if running == 2:
                loop.call_soon_threadsafe(both_started.set)
        try:
            return release.wait(3)
        finally:
            with lock:
                running -= 1

    pending = [asyncio.create_task(password_work(blocked_job)) for _ in range(4)]
    try:
        await asyncio.wait_for(both_started.wait(), timeout=2)
        with pytest.raises(HTTPException) as busy:
            await password_work(blocked_job)
        assert busy.value.status_code == 429
    finally:
        release.set()
        assert all(await asyncio.gather(*pending))
    assert peak == 2
