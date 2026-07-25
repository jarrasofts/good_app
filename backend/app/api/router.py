"""Router assembly.

Two routers are exported and the **order in which `app.main` includes them is
load-bearing**:

1. `api_router`  -- everything under `/api`, plus the health probes.
2. `redirect_router` -- the catch-all `GET /{short_code}`.

Starlette matches routes in registration order, so the catch-all must be last.
It is additionally constrained by a path pattern that excludes `.` and `/`, so
even if the order were wrong it could not swallow `/openapi.json` or `/docs`.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.endpoints import analytics, health, links, redirect
from app.core.config import get_settings

settings = get_settings()

# ---------------------------------------------------------------------------
# /api/*
# ---------------------------------------------------------------------------
api_router = APIRouter(prefix=settings.api_prefix)
api_router.include_router(links.router)
api_router.include_router(analytics.router)

# ---------------------------------------------------------------------------
# /health/* -- deliberately *not* under /api so probes are independent of any
# future API versioning (`/api/v2` must not move the readiness endpoint).
# ---------------------------------------------------------------------------
health_router = APIRouter()
health_router.include_router(health.router)

# ---------------------------------------------------------------------------
# /{short_code} -- must be included last.
# ---------------------------------------------------------------------------
redirect_router = APIRouter()
redirect_router.include_router(redirect.router)

__all__ = ["api_router", "health_router", "redirect_router"]
