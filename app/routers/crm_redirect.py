"""Совместимость старых ссылок; вся работа менеджера выполняется отдельной CRM."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from app.routers.account import manager

router = APIRouter(dependencies=[Depends(manager)])


@router.api_route("/manager", methods=["GET", "POST"])
@router.api_route("/manager/{path:path}", methods=["GET", "POST"])
async def old_manager(request: Request, path: str = ""):
    target = "/crm" + ("/" + path if path else "")
    if request.url.query:
        target += "?" + request.url.query
    return RedirectResponse(target, status_code=307 if request.method == "POST" else 303)
