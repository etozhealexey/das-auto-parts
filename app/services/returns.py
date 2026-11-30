"""Заявки на возврат: владение заказом, лимиты количества и обработка менеджером."""

import re
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.models import Order, ReturnLine, ReturnRequest

STATUSES = {
    "new": "Заявка отправлена",
    "in_review": "На рассмотрении",
    "approved": "Возврат согласован",
    "rejected": "Заявка отклонена",
}
TRANSITIONS = {
    "new": ("in_review", "approved", "rejected"),
    "in_review": ("approved", "rejected"),
    "approved": (),
    "rejected": (),
}


class ReturnError(Exception):
    def __init__(self, message, status_code=422):
        super().__init__(message)
        self.status_code = status_code


async def used_quantities(session, order_id):
    rows = await session.execute(
        select(ReturnLine.order_item_id, func.sum(ReturnLine.qty))
        .join(ReturnRequest, ReturnRequest.id == ReturnLine.return_id)
        .where(ReturnRequest.order_id == order_id, ReturnRequest.status != "rejected")
        .group_by(ReturnLine.order_item_id)
    )
    return dict(rows.all())


async def existing_request(session, request_key, customer_id, order_id, reason, comment, quantities):
    prior = await session.scalar(
        select(ReturnRequest).where(ReturnRequest.request_key == request_key)
        .options(selectinload(ReturnRequest.lines))
    )
    if prior is None:
        return None
    if (
        prior.customer_id != customer_id or prior.order_id != order_id
        or prior.reason != reason or (prior.comment or "") != comment
        or {line.order_item_id: line.qty for line in prior.lines} != quantities
    ):
        raise ReturnError("Эта форма уже отправлена с другими данными. Откройте новую форму заявки.", 409)
    return prior


async def create_request(session, customer_id, order_id, request_key, reason, comment, quantities):
    # Один заказ — одна блокировка: параллельные заявки не превышают купленное количество.
    order = await session.scalar(
        select(Order).where(Order.id == order_id, Order.customer_id == customer_id)
        .options(selectinload(Order.items)).with_for_update().execution_options(populate_existing=True)
    )
    if order is None or order.tbank_demo:
        raise ReturnError("Заказ не найден", 404)
    if not re.fullmatch(r"[a-f0-9]{32}", request_key):
        raise ReturnError("Обновите форму заявки и повторите отправку")
    reason, comment = reason.strip(), comment.strip()
    replay_args = (request_key, customer_id, order_id, reason, comment, quantities)
    existing = await existing_request(session, *replay_args)
    if existing:
        return existing
    if order.status in ("cancelled", "draft"):
        raise ReturnError("По отменённому заказу заявка на возврат недоступна", 409)
    if not 2 <= len(reason) <= 1000 or len(comment) > 2000:
        raise ReturnError("Укажите причину (2–1000 символов) и комментарий до 2000 символов")
    if not quantities:
        raise ReturnError("Выберите хотя бы один товар и количество для возврата")
    items = {item.id: item for item in order.items}
    used = await used_quantities(session, order_id)
    for item_id, qty in quantities.items():
        if item_id not in items:
            raise ReturnError("Товар не найден в этом заказе", 404)
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            raise ReturnError("Укажите положительное целое количество")
        remaining = max(0, items[item_id].qty - used.get(item_id, 0))
        if qty > remaining:
            raise ReturnError(
                f"{items[item_id].brand} {items[item_id].code}: доступно для заявки {remaining} шт. "
                "Обновите форму и проверьте ранее отправленные заявки.", 409
            )
    result = ReturnRequest(
        order_id=order_id, customer_id=customer_id, request_key=request_key,
        reason=reason, comment=comment or None,
        lines=[ReturnLine(order_item_id=item_id, qty=qty) for item_id, qty in quantities.items()],
    )
    session.add(result)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await existing_request(session, *replay_args)
        if existing:
            return existing
        raise ReturnError("Не удалось сохранить заявку. Обновите форму и повторите отправку.", 409) from None
    return result


async def change_status(session, request_id, manager_id, status, comment):
    result = await session.scalar(select(ReturnRequest).where(ReturnRequest.id == request_id).with_for_update())
    if result is None:
        raise ReturnError("Заявка не найдена", 404)
    if status not in STATUSES or (status != result.status and status not in TRANSITIONS[result.status]):
        raise ReturnError("Завершённую заявку нельзя открыть повторно", 409)
    comment = comment.strip()
    if len(comment) > 2000 or (status == "rejected" and len(comment) < 2):
        raise ReturnError("Для отклонения укажите причину; комментарий — до 2000 символов")
    result.status, result.manager_comment, result.manager_id = status, comment or None, manager_id
    result.updated_at = datetime.now(UTC)
    await session.commit()
    return result
