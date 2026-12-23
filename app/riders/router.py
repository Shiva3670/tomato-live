import json
import math
from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import AppError, require_roles
from app.db.models import DispatchOffer, Order, User
from app.db.session import get_db, redis_client

router = APIRouter(prefix="/api/riders", tags=["riders"])

class LocationPing(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)

def utcnow() -> datetime:
    return datetime.now(timezone.utc)

def to_utc(dt: datetime) -> datetime:
    # MySQL returns naive UTC datetimes; attach tzinfo before comparing
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def estimate_eta_seconds(rider_lat: float, rider_lng: float, order: Order) -> int:
    speed_kmh = 25.0
    if order.status == "PICKED_UP":
        dist = haversine_km(rider_lat, rider_lng, order.drop_lat, order.drop_lng)
        return max(60, int((dist / speed_kmh) * 3600))
    # READY: rider -> restaurant -> customer + 3 min pickup buffer
    d1 = haversine_km(rider_lat, rider_lng, order.pickup_lat, order.pickup_lng)
    d2 = haversine_km(order.pickup_lat, order.pickup_lng, order.drop_lat, order.drop_lng)
    return max(180, int(((d1 + d2) / speed_kmh) * 3600) + 180)

@router.post("/{rider_id}/location")
async def update_rider_location(
    rider_id: str,
    ping: LocationPing,
    user: dict = Depends(require_roles("rider", "admin")),
    db: AsyncSession = Depends(get_db),
):
    if user["role"] == "rider" and user["id"] != rider_id:
        raise AppError(403, "FORBIDDEN", "Cannot update another rider's location")

    # 1. High-frequency Redis write (GEO + 60s online heartbeat + latest coords)
    pipe = redis_client.pipeline()
    pipe.geoadd("riders:geo", (ping.lng, ping.lat, rider_id))
    pipe.setex(f"rider:online:{rider_id}", 60, "1")
    pipe.hset(f"rider:pos:{rider_id}", mapping={"lat": str(ping.lat), "lng": str(ping.lng)})
    pipe.smembers(f"rider:active_orders:{rider_id}")
    results = await pipe.execute()

    # 2. Broadcast live location + ETA to any subscribed customers (for Step 4 SSE)
    active_order_ids = results[3]
    if active_order_ids:
        res = await db.execute(select(Order).where(Order.id.in_(list(active_order_ids))))
        orders = res.scalars().all()
        pub_pipe = redis_client.pipeline()
        for o in orders:
            event = {
                "order_id": o.id,
                "status": o.status,
                "rider_id": rider_id,
                "lat": ping.lat,
                "lng": ping.lng,
                "eta_seconds": estimate_eta_seconds(ping.lat, ping.lng, o),
                "timestamp": utcnow().isoformat(),
            }
            pub_pipe.publish(f"order:track:{o.id}", json.dumps(event))
        await pub_pipe.execute()

    return {"status": "ok", "rider_id": rider_id, "lat": ping.lat, "lng": ping.lng}

@router.get("/{rider_id}/offers")
async def list_rider_offers(
    rider_id: str,
    user: dict = Depends(require_roles("rider", "admin")),
    db: AsyncSession = Depends(get_db),
):
    if user["role"] == "rider" and user["id"] != rider_id:
        raise AppError(403, "FORBIDDEN", "Cannot view another rider's offers")

    now = utcnow()
    res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == "PENDING",
        )
    )
    offers = [o for o in res.scalars().all() if to_utc(o.expires_at) > now]
    return {"offers": [{"offer_id": o.id, "order_id": o.order_id} for o in offers]}

@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(
    rider_id: str,
    offer_id: str,
    user: dict = Depends(require_roles("rider", "admin")),
    db: AsyncSession = Depends(get_db),
):
    if user["role"] == "rider" and user["id"] != rider_id:
        raise AppError(403, "FORBIDDEN", "Cannot accept another rider's offer")

    # Lookup offer first to get order_id for consistent lock ordering (order -> rider -> offer)
    offer_meta = await db.get(DispatchOffer, offer_id)
    if not offer_meta or offer_meta.rider_id != rider_id:
        raise AppError(404, "OFFER_NOT_FOUND", "Offer not found for this rider")

    # 1. Lock Order row
    order_res = await db.execute(select(Order).where(Order.id == offer_meta.order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if not order or order.status != "READY" or order.rider_id is not None:
        await db.rollback()
        raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Order is no longer available for assignment")

    # 2. Lock Rider row
    rider_res = await db.execute(select(User).where(User.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if not rider or rider.active_orders_count >= rider.capacity:
        await db.rollback()
        raise AppError(409, "RIDER_AT_CAPACITY", "Rider has reached maximum order capacity")

    # 3. Lock Offer row & check 30s expiration
    offer_res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update())
    offer = offer_res.scalar_one_or_none()
    if not offer or offer.status != "PENDING" or to_utc(offer.expires_at) <= utcnow():
        if offer and offer.status == "PENDING":
            offer.status = "EXPIRED"
            await db.commit()
        else:
            await db.rollback()
        raise AppError(409, "OFFER_EXPIRED", "Offer has expired or is no longer pending")

    # 4. Commit assignment atomically
    offer.status = "ACCEPTED"
    order.rider_id = rider_id
    rider.active_orders_count += 1
    await db.commit()

    # 5. Track active order in Redis & notify live tracking subscribers
    pipe = redis_client.pipeline()
    pipe.sadd(f"rider:active_orders:{rider_id}", order.id)
    pipe.zrem("offer:expirations", offer.id)
    pipe.hgetall(f"rider:pos:{rider_id}")
    _, _, pos = await pipe.execute()

    lat = float(pos["lat"]) if "lat" in pos else order.pickup_lat
    lng = float(pos["lng"]) if "lng" in pos else order.pickup_lng
    await redis_client.publish(
        f"order:track:{order.id}",
        json.dumps({
            "order_id": order.id,
            "status": order.status,
            "rider_id": rider_id,
            "lat": lat,
            "lng": lng,
            "eta_seconds": estimate_eta_seconds(lat, lng, order),
            "timestamp": utcnow().isoformat(),
        }),
    )

    return {"status": "accepted", "offer_id": offer.id, "order_id": order.id, "rider_id": rider_id}