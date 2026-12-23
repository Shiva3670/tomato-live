from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import AppError, get_current_user, require_roles
from app.db.models import IdempotencyKey, Order, User
from app.db.session import get_db, redis_client
import json

router = APIRouter(prefix="/api/orders", tags=["orders"])

# Legal state transitions (PLACED -> ACCEPTED is handled only by the payment webhook)
ALLOWED_TRANSITIONS = {
    "PLACED": {"CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}

class CreateOrderRequest(BaseModel):
    restaurant_id: str
    total: float = Field(..., gt=0)
    pickup_lat: float
    pickup_lng: float
    drop_lat: float
    drop_lng: float

class UpdateStatusRequest(BaseModel):
    status: str

def serialize_order(o: Order) -> dict:
    return {
        "id": o.id,
        "customer_id": o.customer_id,
        "restaurant_id": o.restaurant_id,
        "rider_id": o.rider_id,
        "status": o.status,
        "payment_status": o.payment_status,
        "total": o.total,
        "pickup_lat": o.pickup_lat,
        "pickup_lng": o.pickup_lng,
        "drop_lat": o.drop_lat,
        "drop_lng": o.drop_lng,
        "created_at": o.created_at.isoformat() if o.created_at else None,
        "ready_at": o.ready_at.isoformat() if o.ready_at else None,
    }

@router.post("", status_code=201)
async def create_order(
    req: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: dict = Depends(require_roles("customer", "admin")),
    db: AsyncSession = Depends(get_db),
):
    if not idempotency_key:
        raise AppError(400, "MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required")

    # 1. Check if this key was already processed
    existing = await db.get(IdempotencyKey, idempotency_key)
    if existing:
        return JSONResponse(status_code=existing.response_status, content=existing.response_body)

    # 2. Verify restaurant exists
    restaurant = await db.get(User, req.restaurant_id)
    if not restaurant or restaurant.role != "restaurant":
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found")

    # 3. Create order + save idempotency key atomically
    order = Order(
        customer_id=user["id"],
        restaurant_id=req.restaurant_id,
        status="PLACED",
        payment_status="PENDING",
        total=req.total,
        pickup_lat=req.pickup_lat,
        pickup_lng=req.pickup_lng,
        drop_lat=req.drop_lat,
        drop_lng=req.drop_lng,
    )
    db.add(order)
    await db.flush()

    response_body = serialize_order(order)
    db.add(IdempotencyKey(
        key=idempotency_key,
        user_id=user["id"],
        response_status=201,
        response_body=response_body,
    ))

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.get(IdempotencyKey, idempotency_key)
        return JSONResponse(status_code=existing.response_status, content=existing.response_body)

    return JSONResponse(status_code=201, content=response_body)

@router.get("/{order_id}")
async def get_order(
    order_id: str,
    user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.get(Order, order_id)
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if user["role"] != "admin" and user["id"] not in {order.customer_id, order.restaurant_id, order.rider_id}:
        raise AppError(403, "FORBIDDEN", "Not allowed to view this order")

    return serialize_order(order)

@router.post("/{order_id}/status")
async def update_order_status(
    order_id: str,
    req: UpdateStatusRequest,
    user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    target = req.status.upper()

    # Lock the order row to prevent race conditions on status changes
    result = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if target not in ALLOWED_TRANSITIONS.get(order.status, set()):
        raise AppError(400, "INVALID_TRANSITION", f"Cannot transition from {order.status} to {target}")

    # Role-based transition checks
    if target == "READY":
        if user["role"] not in {"restaurant", "admin"} or (user["role"] == "restaurant" and user["id"] != order.restaurant_id):
            raise AppError(403, "FORBIDDEN", "Only the restaurant can mark an order READY")
        order.ready_at = datetime.now(timezone.utc)

    elif target in {"PICKED_UP", "DELIVERED"}:
        if user["role"] not in {"rider", "admin"} or (user["role"] == "rider" and user["id"] != order.rider_id):
            raise AppError(403, "FORBIDDEN", "Only the assigned rider can update delivery status")

    elif target == "CANCELLED":
        if user["role"] not in {"customer", "restaurant", "admin"}:
            raise AppError(403, "FORBIDDEN", "Not allowed to cancel this order")

    order.status = target

    # Free up rider capacity when delivered
    if target == "DELIVERED" and order.rider_id:
        rider_res = await db.execute(select(User).where(User.id == order.rider_id).with_for_update())
        rider = rider_res.scalar_one_or_none()
        if rider and rider.active_orders_count > 0:
            rider.active_orders_count -= 1

    await db.commit()

    # Push to async dispatch queue AFTER commit when order becomes READY
    if target == "READY":
        await redis_client.rpush("dispatch:queue", order.id)

    # Remove from rider's active tracking set when delivered
    if target == "DELIVERED" and order.rider_id:
        await redis_client.srem(f"rider:active_orders:{order.rider_id}", order.id)

    await redis_client.publish(
        f"order:track:{order.id}",
        json.dumps({
            "order_id": order.id,
            "status": order.status,
            "rider_id": order.rider_id,
            "lat": None,
            "lng": None,
            "eta_seconds": 0 if order.status == "DELIVERED" else None,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }),
    )

    return serialize_order(order)
