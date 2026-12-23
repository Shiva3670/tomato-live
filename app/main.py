import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError

from app.db.session import engine, redis_client
from app.db.models import Base
from app.auth.security import AppError
from app.eval.router import router as eval_router
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.riders.router import router as riders_router
from app.tracking.router import router as tracking_router
from app.support.router import router as support_router
from app.dispatch.worker import dispatch_queue_loop, expiration_watcher_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    worker_tasks = [asyncio.create_task(dispatch_queue_loop()) for _ in range(2)]
    watcher_task = asyncio.create_task(expiration_watcher_loop())
    try:
        yield
    finally:
        for task in [*worker_tasks, watcher_task]:
            task.cancel()
        await asyncio.gather(*worker_tasks, watcher_task, return_exceptions=True)
        await redis_client.aclose()


app = FastAPI(title="Tomato Live API", lifespan=lifespan)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"error": {"code": "VALIDATION_ERROR", "message": "Invalid input", "details": {"errors": exc.errors()}}},
    )


app.include_router(eval_router)
app.include_router(orders_router)
app.include_router(payments_router)
app.include_router(riders_router)
app.include_router(tracking_router)
app.include_router(support_router)

@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {"status": "ok", "service": "Tomato Live API", "health": "/health", "docs": "/docs"}
@app.get("/health")
async def health():
    return {"status": "ok"}