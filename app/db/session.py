import ssl
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from redis.asyncio import BlockingConnectionPool, Redis
from app.config import settings

connect_args = {}
if "localhost" not in settings.database_url and "127.0.0.1" not in settings.database_url:
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    connect_args["ssl"] = ssl_ctx

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_size=25,
    max_overflow=15,
    pool_timeout=60,
    connect_args=connect_args,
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