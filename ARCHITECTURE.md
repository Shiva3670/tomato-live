# Tomato Live — System Architecture

## Overview
Tomato Live is an asynchronous food-delivery dispatch and real-time tracking backend built with **FastAPI**, **MySQL (InnoDB via SQLAlchemy Async + aiomysql)**, and **Redis (GEO, Pub/Sub, Lists, Sorted Sets)**.

## Core Components
1. **Order State Machine (`app/orders`)**: Enforces valid transitions (`PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` / `CANCELLED`) with `Idempotency-Key` deduplication.
2. **Rider Location & Presence (`app/riders`)**: High-frequency GPS pings are pipelined into Redis `GEO` (`riders:geo`) alongside 60-second `SETEX` heartbeat keys (`rider:online:{id}`).
3. **Concurrency-Safe Dispatch (`app/dispatch`)**:
   - Asynchronous queue worker consumes `dispatch:queue` and queries nearby online riders via Redis `GEOSEARCH`.
   - Expiration watcher scans `offer:expirations` (Redis ZSET) to re-dispatch unaccepted offers after 30 seconds.
   - Rider offer acceptance uses pessimistic row-level locking (`SELECT ... FOR UPDATE`) in strict lock order (`orders` -> `users` -> `dispatch_offers`) to prevent deadlocks, double-assignment, and rider capacity overflow.
4. **Live Tracking (`app/tracking`)**: `GET /api/orders/{order_id}/track` serves Server-Sent Events (SSE) backed by Redis Pub/Sub (`order:track:{order_id}`) with an initial DB snapshot and dynamic Haversine ETA updates.
5. **Signed Payment Webhooks (`app/payments`)**: Verifies `X-Signature: t=<unix>,v1=<hex>` using HMAC-SHA256, rejects stale timestamps, and deduplicates replayed events.
6. **Grounded AI Support (`app/support`)**: `POST /api/support/ask` queries live read-only order/dispatch state and classifies delays before generating responses, preventing hallucinated statuses or ETAs.

## Deployment Topology
- **API & Workers:** Render (Python 3.13, Uvicorn)
- **Primary Database:** Aiven Managed MySQL 8.4 (SSL-enabled)
- **Cache, Geo & Pub/Sub:** Redis Cloud