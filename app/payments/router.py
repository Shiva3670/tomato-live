import hashlib
import hmac
import json
import time
from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import AppError
from app.config import settings
from app.db.models import Order, WebhookEvent
from app.db.session import get_db

router = APIRouter(prefix="/api/payments", tags=["payments"])

def verify_signature(raw_body: bytes, sig_header: str | None):
    if not sig_header:
        raise AppError(401, "MISSING_SIGNATURE", "Missing X-Signature header")

    parts = dict(item.split("=", 1) for item in sig_header.split(",") if "=" in item)
    t_str, v1 = parts.get("t"), parts.get("v1")
    if not t_str or not v1:
        raise AppError(401, "INVALID_SIGNATURE", "Malformed X-Signature header")

    # Reject timestamps older than 5 minutes
    try:
        ts = int(t_str)
    except ValueError:
        raise AppError(401, "INVALID_SIGNATURE", "Invalid timestamp in X-Signature")

    if abs(time.time() - ts) > 300:
        raise AppError(401, "EXPIRED_SIGNATURE", "Webhook timestamp outside tolerance window")

    signed_payload = f"{t_str}.".encode() + raw_body
    expected = hmac.new(settings.webhook_secret.encode(), signed_payload, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected, v1):
        raise AppError(401, "INVALID_SIGNATURE", "Signature verification failed")

@router.post("/webhook")
async def payment_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    raw_body = await request.body()
    verify_signature(raw_body, request.headers.get("X-Signature"))

    try:
        payload = json.loads(raw_body.decode())
    except json.JSONDecodeError:
        raise AppError(400, "INVALID_JSON", "Malformed JSON body")

    event_id = payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data", {})
    order_id = data.get("order_id")

    if not event_id or not order_id:
        raise AppError(400, "INVALID_PAYLOAD", "Missing id or data.order_id")

    # Idempotency: insert event_id, ignore if already processed
    stmt = mysql_insert(WebhookEvent).values(event_id=event_id).prefix_with("IGNORE")
    res = await db.execute(stmt)
    if res.rowcount == 0:
        await db.commit()
        return {"status": "already_processed"}

    if event_type == "payment.succeeded":
        order_res = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
        order = order_res.scalar_one_or_none()
        if not order:
            await db.rollback()
            raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

        if order.status == "PLACED":
            order.payment_status = "PAID"
            order.status = "ACCEPTED"

    await db.commit()
    return {"status": "ok"}