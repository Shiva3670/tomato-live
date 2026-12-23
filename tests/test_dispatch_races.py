import asyncio
import hashlib
import hmac
import json
import time
import uuid
import httpx
import pytest

BASE_URL = "http://127.0.0.1:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"

def sign_webhook(payload: dict, secret: str = WEBHOOK_SECRET, ts: int | None = None) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode()
    t = ts if ts is not None else int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"

@pytest.mark.asyncio
async def test_full_flow_idempotency_webhook_and_support():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        # 1. Create actors via eval hook
        actors_resp = await client.post("/api/eval/actors", json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 1,
        })
        assert actors_resp.status_code == 200
        actors = actors_resp.json()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        riders = actors["riders"]

        cust_headers = {"Authorization": f"Bearer {customer['token']}"}
        rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}

        # 2. Idempotent order creation (same key twice -> same order ID)
        idem_key = f"idem-{uuid.uuid4()}"
        order_payload = {
            "restaurant_id": restaurant["id"],
            "total": 450.0,
            "pickup_lat": 12.9716,
            "pickup_lng": 77.5946,
            "drop_lat": 12.9816,
            "drop_lng": 77.6046,
        }
        r1 = await client.post("/api/orders", json=order_payload, headers={**cust_headers, "Idempotency-Key": idem_key})
        r2 = await client.post("/api/orders", json=order_payload, headers={**cust_headers, "Idempotency-Key": idem_key})
        assert r1.status_code == 201 and r2.status_code == 201
        assert r1.json()["id"] == r2.json()["id"]
        order_id = r1.json()["id"]

        # 3. Illegal transition: cannot mark READY before payment succeeds
        bad_trans = await client.post(f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=rest_headers)
        assert bad_trans.status_code == 400

        # 4. Forged webhook rejected (wrong secret)
        wh_payload = {"id": f"evt_{uuid.uuid4()}", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 450.0}}
        raw_bad, sig_bad = sign_webhook(wh_payload, secret="wrong_secret")
        forged = await client.post("/api/payments/webhook", content=raw_bad, headers={"X-Signature": sig_bad, "Content-Type": "application/json"})
        assert forged.status_code == 401

        # 5. Valid webhook succeeds & replay is deduplicated
        raw_ok, sig_ok = sign_webhook(wh_payload)
        ok1 = await client.post("/api/payments/webhook", content=raw_ok, headers={"X-Signature": sig_ok, "Content-Type": "application/json"})
        ok2 = await client.post("/api/payments/webhook", content=raw_ok, headers={"X-Signature": sig_ok, "Content-Type": "application/json"})
        assert ok1.status_code == 200 and ok1.json()["status"] == "ok"
        assert ok2.status_code == 200 and ok2.json()["status"] == "already_processed"

        # 6. Restaurant marks READY -> triggers async dispatch worker
        ready = await client.post(f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=rest_headers)
        assert ready.status_code == 200
        assert ready.json()["status"] == "READY"

        # 7. Poll until one of the riders receives an offer
        assigned_rider = None
        offer_id = None
        for _ in range(20):
            for rd in riders:
                off_resp = await client.get(f"/api/riders/{rd['id']}/offers", headers={"Authorization": f"Bearer {rd['token']}"})
                offers = off_resp.json().get("offers", [])
                match = [o for o in offers if o["order_id"] == order_id]
                if match:
                    assigned_rider = rd
                    offer_id = match[0]["offer_id"]
                    break
            if offer_id:
                break
            await asyncio.sleep(0.3)

        assert offer_id is not None, "Dispatch worker did not create an offer in time"

        # 8. Parallel accept race: fire 10 concurrent accepts on the same offer
        rider_headers = {"Authorization": f"Bearer {assigned_rider['token']}"}
        results = await asyncio.gather(*[
            client.post(f"/api/riders/{assigned_rider['id']}/offers/{offer_id}/accept", headers=rider_headers)
            for _ in range(10)
        ])
        codes = [r.status_code for r in results]
        assert codes.count(200) == 1, f"Expected exactly one 200, got: {codes}"
        assert codes.count(409) == 9, f"Expected nine 409 conflicts, got: {codes}"

        # 9. Grounded AI support check
        sup = await client.post("/api/support/ask", json={"order_id": order_id, "question": "Where is my order?"}, headers=cust_headers)
        assert sup.status_code == 200
        sup_data = sup.json()
        assert sup_data["status"] == "READY"
        assert "get_order_details" in sup_data["tool_calls_used"]