"""Корзина и оформление заказа."""

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.csrf import require_csrf
from app.db import get_session
from app.deps import get_cart_token, get_current_customer, login_redirect
from app.models import Customer
from app.receipt_consent import CHECKOUT_RECEIPT_VERSION, RECEIPT_CONSENT_TEXT
from app.routers.acquiring import start_order_payment
from app.services import cart as cart_service
from app.services.cart import CartError, CheckoutForm, CheckoutReview
from app.services.checkout_review import delivery_range, pricing_for_provider
from app.services.pricing import get_pricing_service
from app.services.supplier_orders import send_order_by_id
from app.templating import templates

router = APIRouter()


def render(request: Request, template: str, status_code: int = 200, **context):
    if template in ("checkout.html", "cart.html"):
        context["cart_version"] = cart_service.cart_version(context["items"])
        context["delivery_range"] = delivery_range
    if template == "checkout.html":
        context["payment_options"] = cart_service.checkout_payment_options()
        if cart_service.checkout_offers_single_receipt():
            context["receipt_consent_version"] = CHECKOUT_RECEIPT_VERSION
            context["receipt_consent_text"] = RECEIPT_CONSENT_TEXT
    response = templates.TemplateResponse(request, template, context, status_code=status_code)
    if template == "checkout.html":
        response.headers["Cache-Control"] = "private, no-store"
    return response


class AddToCartIn(BaseModel):
    provider: str = Field(min_length=1, max_length=30)
    offer_key: str = Field(min_length=1, max_length=1000)
    qty: int = Field(default=1, ge=1, le=cart_service.MAX_QTY)


class CartQuantityIn(BaseModel):
    item_id: int = Field(ge=1)
    qty: int = Field(ge=0, le=cart_service.MAX_QTY)


async def _cart_response(session, customer, token, *, changed=False):
    items = await cart_service.get_cart_items(session, customer, token)
    data = {
        "count": sum(item.qty for item in items),
        "items": [
            {"id": item.id, "provider": item.provider, "offer_key": item.offer_key, "qty": item.qty}
            for item in items
        ],
    }
    if changed:
        data["ok"] = True
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


@router.get("/api/v1/cart")
async def api_cart_state(
    request: Request,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    return await _cart_response(session, customer, request.session.get("cart_token"))


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "") or request.headers.get(
        "content-type", ""
    ).startswith("application/json")


@router.get("/api/v1/cart/count")
async def api_cart_count(
    request: Request,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    token = request.session.get("cart_token")
    return {"count": await cart_service.cart_count(session, customer, token)}


@router.post("/cart/add", dependencies=[Depends(require_csrf)])
async def cart_add(
    request: Request,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    try:
        if _wants_json(request):
            payload = AddToCartIn.model_validate(await request.json())
        else:
            form = await request.form()
            payload = AddToCartIn.model_validate(
                {"provider": form.get("provider", ""), "offer_key": form.get("offer_key", ""), "qty": form.get("qty", 1)}
            )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Некорректные данные товара") from exc
    token = None if customer else get_cart_token(request)
    try:
        pricing = pricing_for_provider(get_pricing_service(), payload.provider)
        if pricing is None:
            raise CartError("Источник предложения изменился. Выберите товар заново.")
        await cart_service.add_to_cart(
            session, customer=customer, cart_token=token, provider=payload.provider,
            offer_key=payload.offer_key, qty=payload.qty, policy=pricing.policy,
        )
    except CartError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return render(request, "stub.html", active=None, customer=customer, title="Корзина", text=str(exc), status_code=409)
    if _wants_json(request):
        return await _cart_response(session, customer, token, changed=True)
    return RedirectResponse("/cart", status_code=303)


@router.get("/cart", response_class=HTMLResponse)
async def cart_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    items = await cart_service.get_cart_items(session, customer, request.session.get("cart_token"))
    return render(
        request, "cart.html", active=None, customer=customer, items=items,
        total=cart_service.cart_total(items),
    )


@router.post("/cart/update", dependencies=[Depends(require_csrf)])
async def cart_update(
    request: Request,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            payload = CartQuantityIn.model_validate(await request.json())
        else:
            payload = CartQuantityIn.model_validate(dict(await request.form()))
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Некорректное количество товара") from exc
    token = request.session.get("cart_token")
    try:
        await cart_service.set_qty(session, customer, token, payload.item_id, payload.qty)
    except cart_service.CartQuantityError as exc:
        if _wants_json(request):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        items = await cart_service.get_cart_items(session, customer, token)
        return render(
            request, "cart.html", active=None, customer=customer, items=items,
            total=cart_service.cart_total(items), quantity_error=str(exc),
            quantity_item_id=payload.item_id, status_code=409,
        )
    except CartError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if _wants_json(request):
        return await _cart_response(session, customer, token, changed=True)
    return RedirectResponse("/cart", status_code=303)


@router.post("/cart/remove", dependencies=[Depends(require_csrf)])
async def cart_remove(
    request: Request,
    item_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    try:
        await cart_service.remove_item(session, customer, request.session.get("cart_token"), item_id)
    except CartError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return RedirectResponse("/cart", status_code=303)


@router.get("/checkout", response_class=HTMLResponse)
async def checkout_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    if customer is None:
        return login_redirect(request)
    items = await cart_service.get_cart_items(session, customer, None)
    if not items:
        return RedirectResponse("/cart", status_code=303)
    values = {
        "delivery_method": "delivery", "contact_name": customer.contact_name or "",
        "phone": customer.phone or "", "address": "", "comment": "",
    }
    return render(
        request, "checkout.html", active=None, customer=customer, items=items,
        total=cart_service.cart_total(items), values=values, errors={},
    )


async def _checkout_fields(
    request: Request,
    delivery_method: str = Form("delivery"),
    contact_name: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    comment: str = Form(""),
    payment_method: str = Form("standard"),
) -> CheckoutForm:
    submitted = await request.form()
    methods = submitted.getlist("payment_method")
    # Form подставляет значение по умолчанию для пустой строки и выбирает последний из дублей.
    if methods and methods != [payment_method]:
        payment_method = ""
    return CheckoutForm(
        delivery_method=delivery_method, contact_name=contact_name, phone=phone, address=address,
        comment=comment, payment_method=payment_method,
        accepted_receipt_terms=(
            submitted.getlist("receipt_consent_version") == [CHECKOUT_RECEIPT_VERSION]
        ),
    )


async def _checkout_review(request, session, customer, form, error=None):
    if error:
        await session.rollback()
        await session.refresh(customer)
    items = await cart_service.get_cart_items(session, customer, None)
    if not items:
        return RedirectResponse("/cart", status_code=303)
    return render(
        request, "checkout.html", active=None, customer=customer, items=items,
        total=cart_service.cart_total(items), values=form.__dict__, errors={},
        checkout_messages=error.messages if error else ["Предложение заменено. Проверьте сумму и срок поставки."],
        checkout_alternatives=error.alternatives if error else {},
        status_code=(503 if error.unavailable else 409) if error else 200,
    )


@router.post("/checkout/replace", dependencies=[Depends(require_csrf)], response_class=HTMLResponse)
async def checkout_replace(
    request: Request,
    form: CheckoutForm = Depends(_checkout_fields),
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    if customer is None:
        return RedirectResponse("/login?next=%2Fcheckout", status_code=303)
    submitted = await request.form()
    versions = submitted.getlist("cart_version")
    choices = submitted.getlist("replacement")
    try:
        if len(versions) != 1 or len(choices) != 1 or not isinstance(choices[0], str):
            raise CheckoutReview(["Выберите одно предложение для замены."])
        await cart_service.replace_checkout_offer(
            session, customer, get_pricing_service(), confirmed_version=versions[0],
            replacement=choices[0],
        )
    except CheckoutReview as exc:
        return await _checkout_review(request, session, customer, form, exc)
    except CartError:
        return RedirectResponse("/cart", status_code=303)
    return await _checkout_review(request, session, customer, form)


@router.post("/checkout", dependencies=[Depends(require_csrf)], response_class=HTMLResponse)
async def checkout_submit(
    request: Request,
    background: BackgroundTasks,
    cart_version: str = Form(""),
    form: CheckoutForm = Depends(_checkout_fields),
    session: AsyncSession = Depends(get_session),
    customer: Customer | None = Depends(get_current_customer),
):
    if customer is None:
        return login_redirect(request)
    if "replacement" in await request.form():
        # Нажатие «Заменить» не подтверждает заказ даже без поддержки formaction.
        return await _checkout_review(
            request, session, customer, form, CheckoutReview(["Повторите выбор предложения."])
        )
    errors = form.validate()
    items = await cart_service.get_cart_items(session, customer, None)
    if not items:
        return RedirectResponse("/cart", status_code=303)
    if errors:
        return render(
            request, "checkout.html", active=None, customer=customer, items=items,
            total=cart_service.cart_total(items), values=form.__dict__, errors=errors, status_code=400,
        )
    try:
        order = await cart_service.checkout(session, customer, form, get_pricing_service(), confirmed_version=cart_version)
    except CheckoutReview as exc:
        return await _checkout_review(request, session, customer, form, exc)
    except CartError:
        return RedirectResponse("/cart", status_code=303)
    if order.tbank_demo:
        return await start_order_payment(session, order)
    # Заказ уходит поставщику после ответа клиенту; при сбое его дожмёт фоновый цикл
    if order.supplier_status == 'queued':
        background.add_task(send_order_by_id, order.id)
    return RedirectResponse(f"/orders/{order.id}?created=1", status_code=303)
