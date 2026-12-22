"""Сохраняем только номера деталей, без предложений и устаревающих цен."""

from sqlalchemy import select

from app.models import Customer, CustomerArticles
from app.services.pricing.base import normalize_code

MAX_RECENT = 12
MAX_FAVORITES = 100


def article(value: str) -> str:
    if len(value) > 100:
        return ""
    code = normalize_code(value)
    return code if len(code) <= 100 else ""


async def locked_list(session, customer_id):
    # Блокируем и при первом обращении, когда самой строки списка ещё нет.
    await session.execute(
        select(Customer.id).where(Customer.id == customer_id).with_for_update(key_share=True)
    )
    saved = await session.get(CustomerArticles, customer_id, populate_existing=True)
    if saved is None:
        saved = CustomerArticles(customer_id=customer_id, favorites=[], recent=[])
        session.add(saved)
    return saved


async def remember(session, customer_id, code):
    saved = await locked_list(session, customer_id)
    if not saved.recent or saved.recent[0] != code:
        saved.recent = ([code] + [v for v in saved.recent if v != code])[:MAX_RECENT]
    favorite = code in saved.favorites
    await session.commit()
    return favorite
