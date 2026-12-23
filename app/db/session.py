from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from redis.asyncio import BlockingConnectionPool, Redis
from app.config import settings

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_size=25,
    max_overflow=15,
    pool_timeout=60,
)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

redis_pool = BlockingConnectionPool.from_url(
    settings.redis_url,
    max_connections=20,
    timeout=15,
    decode_responses=True,
)
redis_client = Redis(connection_pool=redis_pool)

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session