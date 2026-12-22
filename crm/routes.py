from fastapi import APIRouter, Depends

from crm import (
    web_audit,
    web_directory,
    web_finance,
    web_orders,
    web_reconciliation,
    web_reports,
    web_stock,
)
from crm.common import manager

router = APIRouter(prefix="/crm", dependencies=[Depends(manager)])
for module in (
    web_orders,
    web_reconciliation,
    web_directory,
    web_finance,
    web_stock,
    web_reports,
    web_audit,
):
    router.include_router(module.router)
