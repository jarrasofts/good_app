"""Async Redis connection pool.

Note on `aioredis`: the standalone `aioredis` package was merged into `redis-py`
in v4.2 and is no longer maintained. `redis.asyncio` **is** aioredis -- same
codebase, maintained namespace. Using the deprecated package would pin us to an
unpatched dependency, which a `pip-audit` gate in CI would (correctly) fail.

Redis is used for three distinct concerns, each on its own logical database so
that `FLUSHDB` during an incident has a bounded blast radius:

    db 0 -> cache-aside for short-code lookups + rate-limiter windows
    db 1 -> Celery broker
    db 2 -> Celery result backend
"""

from __future__ import annotations

from redis.asyncio import ConnectionPool, Redis
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_pool: ConnectionPool | None = None
_client: Redis | None = None


def get_redis_pool() -> ConnectionPool:
    """Return (creating on first use) the shared connection pool."""
    global _pool
    if _pool is None:
        settings = get_settings()
        _pool = ConnectionPool.from_url(
            settings.redis_url,
            # We store UTF-8 strings (URLs); decoding here keeps call sites free
            # of `.decode()` noise. Binary payloads would need this off.
            decode_responses=True,
            max_connections=settings.redis_max_connections,
            # Hard timeouts everywhere. The cache is an *optimisation*: if Redis
            # is slow, we must fail over to PostgreSQL in milliseconds rather
            # than block the event loop waiting on a dead socket.
            socket_timeout=settings.redis_socket_timeout_seconds,
            socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
            socket_keepalive=True,
            # Proactively validates idle connections; without it, the first
            # request after a Redis failover always fails.
            health_check_interval=30,
        )
        logger.info("redis_pool_created", max_connections=settings.redis_max_connections)
    return _pool


def get_redis_client() -> Redis:
    """Return the shared async Redis client.

    One client per process. `redis.asyncio.Redis` is safe to share across
    coroutines -- it borrows a connection from the pool per command.
    """
    global _client
    if _client is None:
        _client = Redis(connection_pool=get_redis_pool())
    return _client


async def close_redis() -> None:
    """Close the client and drain the pool. Called from the app lifespan."""
    global _pool, _client
    if _client is not None:
        await _client.aclose()
        _client = None
    if _pool is not None:
        await _pool.disconnect(inuse_connections=True)
        _pool = None
    logger.info("redis_pool_closed")


async def check_redis_health() -> bool:
    """Readiness probe for Redis."""
    try:
        return bool(await get_redis_client().ping())
    except (RedisError, OSError) as exc:
        logger.warning("redis_health_check_failed", error=str(exc))
        return False
