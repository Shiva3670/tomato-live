from datetime import datetime, timezone
import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import AppError, get_current_user
from app.config import settings
from app.db.models import DispatchOffer, Order
from app.db.session import get_db, redis_client
from app.riders.router import estimate_eta_seconds, to_utc

router = APIRouter(prefix="/api/support", tags=["support"])

class SupportAskRequest(BaseModel):
    order_id: str
    question: str

# --- Read-only grounded tools ---

async def tool_get_order_details(order_id: str, db: AsyncSession) -> dict:
    order = await db.get(Order, order_id)
    if not order:
        return {"found": False}

    now = datetime.now(timezone.utc)
    age_minutes = round((now - to_utc(order.created_at)).total_seconds() / 60, 1)
    ready_minutes = round((now - to_utc(order.ready_at)).total_seconds() / 60, 1) if order.ready_at else None

    eta_seconds = None
    rider_online = False
    if order.rider_id:
        rider_online = bool(await redis_client.exists(f"rider:online:{order.rider_id}"))
        pos = await redis_client.hgetall(f"rider:pos:{order.rider_id}")
        if "lat" in pos and "lng" in pos:
            eta_seconds = estimate_eta_seconds(float(pos["lat"]), float(pos["lng"]), order)

    return {
        "found": True,
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "rider_id": order.rider_id,
        "rider_online": rider_online,
        "eta_seconds": eta_seconds,
        "minutes_since_placed": age_minutes,
        "minutes_since_ready": ready_minutes,
    }

async def tool_get_dispatch_history(order_id: str, db: AsyncSession) -> dict:
    res = await db.execute(select(DispatchOffer).where(DispatchOffer.order_id == order_id))
    offers = res.scalars().all()
    return {
        "total_offers": len(offers),
        "pending_offers": sum(1 for o in offers if o.status == "PENDING"),
        "expired_offers": sum(1 for o in offers if o.status == "EXPIRED"),
        "accepted_offers": sum(1 for o in offers if o.status == "ACCEPTED"),
    }

def classify_delay_reason(details: dict, dispatch: dict) -> str:
    status = details["status"]
    if status == "DELIVERED":
        return "DELIVERED"
    if status == "CANCELLED":
        return "CANCELLED"
    if status == "PLACED" and details["payment_status"] != "PAID":
        return "PAYMENT_PENDING"
    if status == "ACCEPTED" and details["minutes_since_placed"] > 15:
        return "RESTAURANT_PREP_DELAY"
    if status == "READY" and not details["rider_id"]:
        if dispatch["expired_offers"] > 0 or (details["minutes_since_ready"] or 0) > 2:
            return "NO_RIDER_AVAILABLE"
    if status in {"READY", "PICKED_UP"} and details["rider_id"]:
        if not details["rider_online"] or (details["eta_seconds"] or 0) > 1800:
            return "RIDER_TRANSIT_DELAY"
    return "ON_TIME"

def build_grounded_fallback(details: dict, dispatch: dict, delay_reason: str) -> str:
    status = details["status"]
    eta_min = round(details["eta_seconds"] / 60) if details.get("eta_seconds") else None

    if status == "PLACED":
        return "Your order has been placed and is waiting for payment confirmation."
    if status == "ACCEPTED":
        return f"Your order is currently ACCEPTED and being prepared by the restaurant (placed {details['minutes_since_placed']} min ago)."
    if status == "READY" and not details["rider_id"]:
        return f"Your food is READY at the restaurant. We are assigning a nearby rider ({dispatch['total_offers']} offer(s) sent, {dispatch['expired_offers']} expired)."
    if status == "READY" and details["rider_id"]:
        eta_str = f" Estimated arrival in ~{eta_min} min." if eta_min else ""
        return f"Your food is READY and rider {details['rider_id']} is on the way to pick it up.{eta_str}"
    if status == "PICKED_UP":
        eta_str = f" Estimated arrival in ~{eta_min} min." if eta_min else ""
        return f"Your order has been PICKED_UP by rider {details['rider_id']} and is on the way.{eta_str}"
    if status == "DELIVERED":
        return "Your order has already been DELIVERED."
    return f"Your order status is currently {status} (reason: {delay_reason})."

async def call_gemini_with_tools(question: str, details: dict, dispatch: dict, delay_reason: str) -> str | None:
    if not settings.gemini_api_key:
        return None

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={settings.gemini_api_key}"
    prompt = (
        "You are Tomato Live customer support. Answer the user's question concisely using ONLY the verified tool data below. "
        "NEVER invent or guess a status, rider, or ETA that is not in the data.\n\n"
        f"User question: {question}\n"
        f"Tool get_order_details result: {details}\n"
        f"Tool get_dispatch_history result: {dispatch}\n"
        f"Ops delay_reason classification: {delay_reason}"
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception:
        return None
    return None

@router.post("/ask")
async def ask_support(
    req: SupportAskRequest,
    user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.get(Order, req.order_id)
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if user["role"] != "admin" and user["id"] != order.customer_id:
        raise AppError(403, "FORBIDDEN", "Not allowed to ask support about this order")

    # Execute verified read-only tools
    details = await tool_get_order_details(req.order_id, db)
    dispatch = await tool_get_dispatch_history(req.order_id, db)
    delay_reason = classify_delay_reason(details, dispatch)

    answer = await call_gemini_with_tools(req.question, details, dispatch, delay_reason)
    if not answer:
        answer = build_grounded_fallback(details, dispatch, delay_reason)

    return {
        "order_id": req.order_id,
        "status": details["status"],
        "answer": answer,
        "delay_reason": delay_reason,
        "tool_calls_used": ["get_order_details", "get_dispatch_history"],
    }