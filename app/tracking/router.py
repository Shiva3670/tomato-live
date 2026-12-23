import asyncio
import json
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import AppError, get_current_user
from app.db.models import Order
from app.db.session import get_db, redis_client
from app.riders.router import estimate_eta_seconds

router = APIRouter(prefix="/api/orders", tags=["tracking"])

@router.get("/{order_id}/track")
async def track_order(
    order_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.get(Order, order_id)
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if user["role"] != "admin" and user["id"] not in {order.customer_id, order.restaurant_id, order.rider_id}:
        raise AppError(403, "FORBIDDEN", "Not allowed to track this order")

    # Build initial snapshot from DB + Redis
    lat, lng, eta_seconds = None, None, None
    if order.rider_id:
        pos = await redis_client.hgetall(f"rider:pos:{order.rider_id}")
        if "lat" in pos and "lng" in pos:
            lat, lng = float(pos["lat"]), float(pos["lng"])
            eta_seconds = estimate_eta_seconds(lat, lng, order)

    initial_event = {
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "lat": lat,
        "lng": lng,
        "eta_seconds": eta_seconds,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    async def event_stream():
        # 1. Send immediate state snapshot
        yield f"data: {json.dumps(initial_event)}\n\n"

        if order.status in {"DELIVERED", "CANCELLED"}:
            return

        # 2. Subscribe to Redis Pub/Sub for real-time updates
        pubsub = redis_client.pubsub()
        channel = f"order:track:{order_id}"
        await pubsub.subscribe(channel)
        try:
            while True:
                if await request.is_disconnected():
                    break
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg.get("data"):
                    data = msg["data"]
                    yield f"data: {data}\n\n"
                    try:
                        parsed = json.loads(data)
                        if parsed.get("status") in {"DELIVERED", "CANCELLED"}:
                            break
                    except json.JSONDecodeError:
                        pass
                else:
                    # Keepalive comment so proxies/browsers don't close idle SSE streams
                    yield ": keepalive\n\n"
                    await asyncio.sleep(1)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.close()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )