# Tomato Live — Order Dispatch & Live Tracking Backend

Asynchronous food-delivery dispatch and live-tracking backend built with **FastAPI**, **MySQL (InnoDB via SQLAlchemy Async + aiomysql)**, and **Redis (GEO, Pub/Sub, Lists, Sorted Sets)**.

- **Live API:** `https://tomato-live-qq38.onrender.com`
- **Interactive API Docs (Swagger):** `https://tomato-live-qq38.onrender.com/docs`
- **Health Check:** `https://tomato-live-qq38.onrender.com/health`
- **System Design:** See [`ARCHITECTURE.md`](./ARCHITECTURE.md)

---

## Core Features
- **Order API (`app/orders`)**: Enforces valid state machine transitions (`PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` / `CANCELLED`) with `Idempotency-Key` deduplication.
- **Rider Location & Presence (`app/riders`)**: Pipelines high-frequency GPS pings into Redis `GEO` (`riders:geo`) with 60-second `SETEX` online heartbeats (`rider:online:{id}`).
- **Concurrency-Safe Async Dispatch (`app/dispatch`)**: Background queue worker (`dispatch:queue`) + 30-second offer expiration watcher (`offer:expirations`). Offer acceptance uses pessimistic row-level locking (`SELECT ... FOR UPDATE`) in strict order (`orders` -> `users` -> `dispatch_offers`) to prevent deadlocks, double-assignment, and capacity overflow.
- **Realtime Tracking (`app/tracking`)**: Server-Sent Events (`GET /api/orders/{order_id}/track`) backed by Redis Pub/Sub with dynamic Haversine ETA updates.
- **Signed Payment Webhooks (`app/payments`)**: HMAC-SHA256 signature verification (`X-Signature: t=<unix>,v1=<hex>`) with timestamp validation and replay deduplication.
- **Grounded AI Support (`app/support`)**: `POST /api/support/ask` reads live order and dispatch state via read-only tools and classifies delays before answering.

---

## Live Tracking (SSE) Contract
- **Endpoint:** `GET /api/orders/{order_id}/track`
- **Auth:** `Authorization: Bearer <jwt_token>` (customer, restaurant, assigned rider, or admin)
- **Content-Type:** `text/event-stream`
- **Event Payload:**
  ```json
  data: {"order_id": "...", "status": "PICKED_UP", "rider_id": "...", "lat": 12.9716, "lng": 77.5946, "eta_seconds": 420, "timestamp": "..."}