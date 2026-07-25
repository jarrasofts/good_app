"""FastAPI dependency wiring.

Every external collaborator an endpoint touches arrives through `Depends`. That
is not ceremony: it is what makes `app.dependency_overrides[...]` work, which is
how the integration tests swap in a testcontainer database and a fake cache
without patching module globals.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security import client_ip_from_request, hash_ip, require_api_key
from app.db.redis import get_redis_client
from app.db.session import get_db_session
from app.services.analytics_service import AnalyticsService
from app.services.link_service import LinkService


async def get_db() -> AsyncIterator[AsyncSession]:
    """Request-scoped database session."""
    async for session in get_db_session():
        yield session


async def get_cache() -> Redis | None:
    """Shared Redis client, or `None` if it cannot be constructed.

    Returning `None` instead of raising is deliberate: the services treat the
    cache as optional, so a Redis outage degrades latency rather than taking the
    API down with it.
    """
    try:
        return get_redis_client()
    except Exception:
        return None


DbSession = Annotated[AsyncSession, Depends(get_db)]
CacheClient = Annotated[Redis | None, Depends(get_cache)]
AppSettings = Annotated[Settings, Depends(get_settings)]
AdminApiKey = Annotated[str, Depends(require_api_key)]


async def get_link_service(
    session: DbSession, cache: CacheClient, settings: AppSettings
) -> LinkService:
    return LinkService(session=session, cache=cache, settings=settings)


async def get_analytics_service(
    session: DbSession, cache: CacheClient, settings: AppSettings
) -> AnalyticsService:
    return AnalyticsService(session=session, cache=cache, settings=settings)


async def get_client_ip_hash(request: Request, settings: AppSettings) -> str | None:
    """Salted digest of the caller's IP, for abuse tracking without storing PII."""
    ip = client_ip_from_request(request, settings.trusted_proxy_hops)
    return hash_ip(ip, settings.ip_hash_salt.get_secret_value())


LinkServiceDep = Annotated[LinkService, Depends(get_link_service)]
AnalyticsServiceDep = Annotated[AnalyticsService, Depends(get_analytics_service)]
ClientIpHash = Annotated[str | None, Depends(get_client_ip_hash)]
