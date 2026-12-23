import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import DispatchOffer, Order, User
from app.db.session import AsyncSessionLocal, redis_client

logger = logging.getLogger("dispatch.worker")

OFFER_TTL_SECONDS = 30
SEARCH_RADIUS_KM = 10.0

async def dispatch_single_order(order_id: str):
    async with AsyncSessionLocal() as db:
        order = await db.get(Order, order_id)
        if not order or order.status != "READY" or order.rider_id is not None:
            return

        # Skip if there is already an active PENDING offer for this order
        existing_res = await db.execute(select(DispatchOffer).where(DispatchOffer.order_id == order_id))
        existing_offers = existing_res.scalars().all()
        now = datetime.now(timezone.utc)
        for off in existing_offers:
            exp = off.expires_at.replace(tzinfo=timezone.utc) if off.expires_at.tzinfo is None else off.expires_at
            if off.status == "PENDING" and exp > now:
                return

        already_offered_riders = {off.rider_id for off in existing_offers}

        # Find nearest riders from Redis GEO
        nearby = await redis_client.geosearch(
            "riders:geo",
            longitude=order.pickup_lng,
            latitude=order.pickup_lat,
            radius=SEARCH_RADIUS_KM,
            unit="km",
            sort="ASC",
            count=200,
        )

        if not nearby:
            await redis_client.zadd("dispatch:retry", {order_id: time.time() + 3})
            return

        # Filter to riders online in the last 60s
        pipe = redis_client.pipeline()
        for rid in nearby:
            pipe.exists(f"rider:online:{rid}")
        online_flags = await pipe.execute()

        candidates = [
            rid for rid, is_online in zip(nearby, online_flags)
            if is_online and rid not in already_offered_riders
        ]

        if not candidates:
            await redis_client.zadd("dispatch:retry", {order_id: time.time() + 3})
            return

        # Pick the nearest candidate with available capacity
        riders_res = await db.execute(select(User).where(User.id.in_(candidates)))
        riders_map = {r.id: r for r in riders_res.scalars().all()}

        chosen_rider_id = None
        for rid in candidates:
            r = riders_map.get(rid)
            if r and r.active_orders_count < r.capacity:
                chosen_rider_id = rid
                break

        if not chosen_rider_id:
            await redis_client.zadd("dispatch:retry", {order_id: time.time() + 3})
            return

        expires_at = datetime.now(timezone.utc) + timedelta(seconds=OFFER_TTL_SECONDS)
        offer = DispatchOffer(
            order_id=order_id,
            rider_id=chosen_rider_id,
            status="PENDING",
            expires_at=expires_at,
        )
        db.add(offer)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return

        await redis_client.zadd("offer:expirations", {offer.id: expires_at.timestamp()})

async def dispatch_queue_loop():
    while True:
        try:
            item = await redis_client.blpop("dispatch:queue", timeout=1)
            if item:
                _, order_id = item
                await dispatch_single_order(order_id)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Dispatch queue error: %s", exc)
            await asyncio.sleep(1)

async def expiration_watcher_loop():
    while True:
        try:
            now_ts = time.time()

            # 1. Re-enqueue delayed retries
            due_retries = await redis_client.zrangebyscore("dispatch:retry", 0, now_ts)
            if due_retries:
                pipe = redis_client.pipeline()
                for oid in due_retries:
                    pipe.zrem("dispatch:retry", oid)
                    pipe.rpush("dispatch:queue", oid)
                await pipe.execute()

            # 2. Expire timed-out offers & re-dispatch to next rider
            expired_ids = await redis_client.zrangebyscore("offer:expirations", 0, now_ts)
            for offer_id in expired_ids:
                await redis_client.zrem("offer:expirations", offer_id)
                async with AsyncSessionLocal() as db:
                    res = await db.execute(
                        select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update()
                    )
                    offer = res.scalar_one_or_none()
                    if offer and offer.status == "PENDING":
                        offer.status = "EXPIRED"
                        await db.commit()
                        await redis_client.rpush("dispatch:queue", offer.order_id)

            await asyncio.sleep(1)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Expiration watcher error: %s", exc)
            await asyncio.sleep(1)