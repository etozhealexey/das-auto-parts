"""Токен браузерной формы и проверка изменяющих запросов обоих приложений."""

import secrets
from hmac import compare_digest

from fastapi import HTTPException, Request


def get_form_token(request: Request) -> str:
    token = request.session.get("form_token")
    if not token:
        token = request.session["form_token"] = secrets.token_urlsafe(32)
    return token


def form_context(request: Request):
    return {"csrf": get_form_token(request)}


async def require_csrf(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Источник формы не совпадает с адресом сайта.")
    submitted = request.headers.get("x-csrf-token")
    if submitted is None:
        submitted = (await request.form()).get("csrf")
    expected = request.session.get("form_token")
    if not expected or not isinstance(submitted, str) or not compare_digest(submitted.encode(), expected.encode()):
        raise HTTPException(403, "Форма устарела. Обновите страницу и повторите действие.")


async def form_data(request: Request):
    await require_csrf(request)
    return await request.form()
