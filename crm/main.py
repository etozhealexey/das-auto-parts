"""Самостоятельный HTTP-процесс: магазин не монтирует это приложение."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import get_settings
from app.db import SessionLocal
from crm.common import templates


def create_app():
    from crm import routes

    settings = get_settings()
    app = FastAPI(title="Das-Auto-Parts СРМ", docs_url=None, redoc_url=None, openapi_url=None)
    # Общая подпись/имя/path cookie: уже выполненный вход на сайте работает в отдельном процессе.
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        max_age=settings.session_max_age_days * 86400,
        same_site="lax",
        https_only=settings.session_https_only,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    app.mount(
        "/crm/static", StaticFiles(directory=Path(__file__).parent / "static"), name="crm-static"
    )
    app.include_router(routes.router)

    @app.middleware("http")
    async def private(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.get("/healthz")
    async def health():
        async with SessionLocal() as session:
            ready = await session.scalar(text("SELECT id FROM crm_organization WHERE id=1"))
            if ready != 1:
                raise HTTPException(503, "CRM migration is required")
        return {"status": "ok", "service": "crm"}

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc):
        if exc.status_code in (301, 302, 303, 307, 308):
            return JSONResponse(
                {"detail": str(exc.detail)}, status_code=exc.status_code, headers=exc.headers
            )
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"detail": str(exc.detail)}, status_code=exc.status_code)
        return templates.TemplateResponse(
            request,
            "error.html",
            {"error": str(exc.detail), "status": exc.status_code},
            status_code=exc.status_code,
        )

    @app.exception_handler(IntegrityError)
    async def conflict(request: Request, exc):
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse(
                {
                    "detail": "Запись уже существует или была изменена. Обновите страницу и проверьте данные."
                },
                status_code=409,
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "error": "Запись уже существует или была изменена. Обновите страницу и проверьте данные.",
                "status": 409,
            },
            status_code=409,
        )

    return app


app = create_app()
