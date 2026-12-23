import random
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from app.config import settings
from app.db.session import get_db, redis_client
from app.db.models import User
from app.auth.security import create_token, AppError

router = APIRouter(prefix="/api/eval", tags=["eval"])

class LatLng(BaseModel):
    lat: float
    lng: float

class EvalActorsRequest(BaseModel):
    riders: int = 0
    restaurants: int = 0
    customers: int = 0
    near: LatLng
    rider_capacity: int = 2

@router.post("/actors")
async def create_eval_actors(req: EvalActorsRequest, db: AsyncSession = Depends(get_db)):
    if not settings.enable_eval_hooks:
        raise AppError(403, "EVAL_DISABLED", "Eval hooks are disabled")

    riders_out, restaurants_out, customers_out = [], [], []
    pipe = redis_client.pipeline()

    for _ in range(req.riders):
        lat = req.near.lat + random.uniform(-0.01, 0.01)
        lng = req.near.lng + random.uniform(-0.01, 0.01)
        u = User(role="rider", capacity=req.rider_capacity, lat=lat, lng=lng)
        db.add(u)
        await db.flush()
        pipe.geoadd("riders:geo", (lng, lat, u.id))
        pipe.setex(f"rider:online:{u.id}", 60, "1")
        riders_out.append({"id": u.id, "token": create_token(u.id, "rider"), "capacity": u.capacity})

    for _ in range(req.restaurants):
        u = User(role="restaurant", lat=req.near.lat, lng=req.near.lng)
        db.add(u)
        await db.flush()
        restaurants_out.append({"id": u.id, "token": create_token(u.id, "restaurant")})

    for _ in range(req.customers):
        u = User(role="customer", lat=req.near.lat, lng=req.near.lng)
        db.add(u)
        await db.flush()
        customers_out.append({"id": u.id, "token": create_token(u.id, "customer")})

    await db.commit()
    await pipe.execute()

    return {"riders": riders_out, "restaurants": restaurants_out, "customers": customers_out}