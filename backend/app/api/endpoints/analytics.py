"""`GET /api/analytics` -- top links by clicks. Admin-only."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.api.deps import AdminApiKey, AnalyticsServiceDep, AppSettings
from app.core.logging import get_logger
from app.schemas.analytics import AnalyticsResponse
from app.schemas.link import ErrorDetail

logger = get_logger(__name__)

router = APIRouter(tags=["analytics"])


@router.get(
    "/analytics",
    response_model=AnalyticsResponse,
    summary="Top links by click count",
    responses={
        401: {"model": ErrorDetail, "description": "Missing or invalid admin API key."},
        429: {"model": ErrorDetail, "description": "Rate limit exceeded."},
    },
)
async def get_analytics(
    # Declared FIRST on purpose. FastAPI resolves dependencies in declaration
    # order, so putting the key check ahead of `service` means an unauthenticated
    # request is rejected *before* a database session is checked out of the pool.
    # Otherwise anyone could exhaust the connection pool with unauthenticated
    # requests -- authentication should always precede resource acquisition.
    #
    # It is a parameter rather than a `dependencies=[...]` entry so the resolved
    # key is available if we ever need to log which admin ran a report; the
    # OpenAPI security scheme is rendered either way.
    _api_key: AdminApiKey,
    service: AnalyticsServiceDep,
    settings: AppSettings,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum rows to return.")] = 10,
    window_hours: Annotated[
        int, Query(ge=1, le=720, description="Reporting window in hours.")
    ] = 24,
) -> AnalyticsResponse:
    """Return the most-visited links inside the reporting window.

    Defaults match the product spec: top 10, last 24 hours. The query parameters
    exist because during an incident "top 50 in the last hour" is the question
    you actually need answered, and adding it later would mean a client release.
    """
    result = await service.top_links(limit=limit, window_hours=window_hours)

    # Analytics is privileged data: never let a shared cache or a browser retain
    # it. `no-store` is the only directive that reliably prevents disk caching.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"

    logger.info(
        "analytics_served",
        limit=limit,
        window_hours=window_hours,
        returned=len(result.items),
    )
    return result
