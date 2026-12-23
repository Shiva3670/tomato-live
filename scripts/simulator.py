import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid
import httpx

BASE_URL = "http://127.0.0.1:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"

NUM_RIDERS = 100
NUM_ORDERS = 200
RIDER_CAPACITY = 2
CENTER_LAT, CENTER_LNG = 12.9716, 77.5946

def sign_webhook(payload: dict) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode()
    t = int(time.time())
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"

async def create_and_ready_order(client: httpx.AsyncClient, sem: asyncio.Semaphore, customer: dict, restaurant: dict) -> str:
    async with sem:
        c_headers = {"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": str(uuid.uuid4())}
        r_headers = {"Authorization": f"Bearer {restaurant['token']}"}

        order_resp = await client.post("/api/orders", headers=c_headers, json={
            "restaurant_id": restaurant["id"],
            "total": round(random.uniform(150, 800), 2),
            "pickup_lat": CENTER_LAT + random.uniform(-0.015, 0.015),
            "pickup_lng": CENTER_LNG + random.uniform(-0.015, 0.015),
            "drop_lat": CENTER_LAT + random.uniform(-0.02, 0.02),
            "drop_lng": CENTER_LNG + random.uniform(-0.02, 0.02),
        })
        order_resp.raise_for_status()
        order_id = order_resp.json()["id"]

        raw, sig = sign_webhook({
            "id": f"sim_evt_{uuid.uuid4()}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": order_resp.json()["total"]},
        })
        wh_resp = await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
        wh_resp.raise_for_status()

        ready_resp = await client.post(f"/api/orders/{order_id}/status", headers=r_headers, json={"status": "READY"})
        ready_resp.raise_for_status()
        return order_id

async def rider_loop(
    client: httpx.AsyncClient,
    rider: dict,
    stop_event: asyncio.Event,
    accepted_orders: dict[str, list[str]],
    rider_load: dict[str, int],
):
    headers = {"Authorization": f"Bearer {rider['token']}"}
    lat = CENTER_LAT + random.uniform(-0.015, 0.015)
    lng = CENTER_LNG + random.uniform(-0.015, 0.015)

    while not stop_event.is_set():
        # Move slightly and ping location
        lat += random.uniform(-0.0005, 0.0005)
        lng += random.uniform(-0.0005, 0.0005)
        try:
            await client.post(f"/api/riders/{rider['id']}/location", headers=headers, json={"lat": lat, "lng": lng})
            off_resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
            if off_resp.status_code == 200:
                for off in off_resp.json().get("offers", []):
                    acc = await client.post(f"/api/riders/{rider['id']}/offers/{off['offer_id']}/accept", headers=headers)
                    if acc.status_code == 200:
                        oid = off["order_id"]
                        accepted_orders.setdefault(oid, []).append(rider["id"])
                        rider_load[rider["id"]] = rider_load.get(rider["id"], 0) + 1
        except Exception:
            pass
        await asyncio.sleep(random.uniform(0.5, 1.5))

async def main():
    start = time.time()
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=20.0, limits=limits) as client:
        print(f"Seeding {NUM_RIDERS} riders, 10 restaurants, 50 customers...")
        res = await client.post("/api/eval/actors", json={
            "riders": NUM_RIDERS,
            "restaurants": 10,
            "customers": 50,
            "near": {"lat": CENTER_LAT, "lng": CENTER_LNG},
            "rider_capacity": RIDER_CAPACITY,
        })
        res.raise_for_status()
        actors = res.json()
        riders, restaurants, customers = actors["riders"], actors["restaurants"], actors["customers"]

        stop_event = asyncio.Event()
        accepted_orders: dict[str, list[str]] = {}
        rider_load: dict[str, int] = {}

        # Start 100 moving riders
        rider_tasks = [
            asyncio.create_task(rider_loop(client, r, stop_event, accepted_orders, rider_load))
            for r in riders
        ]

        # Fire 200 orders concurrently (throttled to 20 in-flight at a time)
        print(f"Creating and marking {NUM_ORDERS} orders READY...")
        sem = asyncio.Semaphore(20)
        order_ids = await asyncio.gather(*[
            create_and_ready_order(client, sem, random.choice(customers), random.choice(restaurants))
            for _ in range(NUM_ORDERS)
        ])

        # Wait up to 45s for dispatch to assign orders
        print("Waiting for dispatch worker & riders to accept offers...")
        deadline = time.time() + 45
        while len(accepted_orders) < NUM_ORDERS and time.time() < deadline:
            await asyncio.sleep(1)

        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

        double_assigned = [oid for oid, rlist in accepted_orders.items() if len(rlist) > 1]
        over_capacity = [rid for rid, cnt in rider_load.items() if cnt > RIDER_CAPACITY]

        elapsed = round(time.time() - start, 1)
        print("\n--- Simulation Summary ---")
        print(f"Elapsed:           {elapsed}s")
        print(f"Orders Created:    {len(order_ids)}")
        print(f"Orders Assigned:   {len(accepted_orders)} / {NUM_ORDERS}")
        print(f"Double Assigned:   {len(double_assigned)} (must be 0)")
        print(f"Over Capacity:     {len(over_capacity)} (must be 0)")

if __name__ == "__main__":
    asyncio.run(main())