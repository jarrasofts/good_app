"""Click analytics aggregation.

One query, one index. The "top N links in the last 24h" report is:

    SELECT l.short_code, l.long_url, l.created_at,
           count(c.id) AS clicks, max(c.occurred_at) AS last_click_at
      FROM click_events c
      JOIN links l ON l.id = c.link_id
     WHERE c.occurred_at >= :window_start
     GROUP BY l.id
     ORDER BY clicks DESC, last_click_at DESC
     LIMIT :limit

which `ix_click_events_occurred_at_link_id` serves as an index range scan.

The query is built entirely with the SQLAlchemy expression language -- no f-string
or `text()` interpolation anywhere -- so every user-influenced value travels as a
bind parameter and SQL injection is structurally impossible.

The results are cached in Redis for a short TTL. The dashboard is polled by a
handful of operators, but each poll is a full aggregate scan; a 30 second cache
turns a potentially expensive query into a near-free one while keeping the data
fresh enough to be useful during an incident.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.models import ClickEvent, Link
from app.schemas.analytics import AnalyticsResponse, TopLinkItem

logger = get_logger(__name__)

ANALYTICS_CACHE_KEY = "analytics:top_links"
# Short enough that an operator watching a spike sees it move; long enough that
# a dashboard refreshing every second cannot hammer the database.
ANALYTICS_CACHE_TTL_SECONDS = 30


class AnalyticsService:
    """Read-side service for click analytics."""

    def __init__(self, session: AsyncSession, cache: Redis | None, settings: Settings) -> None:
        self._session = session
        self._cache = cache
        self._settings = settings

    async def top_links(
        self, *, limit: int | None = None, window_hours: int | None = None
    ) -> AnalyticsResponse:
        """Return the most-clicked links inside the reporting window."""
        limit = limit or self._settings.analytics_top_n
        window_hours = window_hours or self._settings.analytics_window_hours

        cached = await self._cache_get(limit, window_hours)
        if cached is not None:
            return cached

        response = await self._query_top_links(limit=limit, window_hours=window_hours)
        await self._cache_set(limit, window_hours, response)
        return response

    async def _query_top_links(self, *, limit: int, window_hours: int) -> AnalyticsResponse:
        now = datetime.now(UTC)
        window_start = now - timedelta(hours=window_hours)

        click_count = func.count(ClickEvent.id).label("clicks")
        last_click_at = func.max(ClickEvent.occurred_at).label("last_click_at")

        stmt = (
            select(
                Link.short_code,
                Link.long_url,
                Link.created_at,
                click_count,
                last_click_at,
            )
            # INNER JOIN, not OUTER: a link with zero clicks in the window has no
            # place in a "most visited" report, and the inner join lets the
            # planner drive from the click_events index.
            .join(Link, Link.id == ClickEvent.link_id)
            .where(ClickEvent.occurred_at >= window_start)
            .group_by(Link.id, Link.short_code, Link.long_url, Link.created_at)
            # Tie-break on recency so the ordering is deterministic; without it,
            # equal-count rows shuffle between page loads.
            .order_by(desc(click_count), desc(last_click_at))
            .limit(limit)
        )

        result = await self._session.execute(stmt)
        rows = result.all()

        items = [
            TopLinkItem(
                short_code=row.short_code,
                short_url=f"{self._settings.public_base_url}/{row.short_code}",
                long_url=row.long_url,
                clicks=int(row.clicks),
                last_click_at=row.last_click_at,
                created_at=row.created_at,
            )
            for row in rows
        ]

        logger.info(
            "analytics_computed",
            window_hours=window_hours,
            limit=limit,
            returned=len(items),
        )

        return AnalyticsResponse(
            window_hours=window_hours,
            generated_at=now,
            total_clicks=sum(item.clicks for item in items),
            items=items,
        )

    async def click_count_for(self, short_code: str, *, window_hours: int | None = None) -> int:
        """Clicks for a single link inside the window (used by tests and tooling)."""
        window_hours = window_hours or self._settings.analytics_window_hours
        window_start = datetime.now(UTC) - timedelta(hours=window_hours)

        stmt = (
            select(func.count(ClickEvent.id))
            .join(Link, Link.id == ClickEvent.link_id)
            .where(Link.short_code == short_code, ClickEvent.occurred_at >= window_start)
        )
        return int((await self._session.execute(stmt)).scalar_one())

    # ------------------------------------------------------------------ #
    # Cache helpers (fail open, exactly like the link cache)
    # ------------------------------------------------------------------ #
    def _key(self, limit: int, window_hours: int) -> str:
        # The parameters are part of the key: otherwise a `?limit=1` request
        # would poison the cache for the default view.
        return f"{ANALYTICS_CACHE_KEY}:{window_hours}h:{limit}"

    async def _cache_get(self, limit: int, window_hours: int) -> AnalyticsResponse | None:
        if self._cache is None:
            return None
        try:
            raw = await self._cache.get(self._key(limit, window_hours))
        except (TimeoutError, RedisError, OSError) as exc:
            logger.warning("analytics_cache_get_failed", error=str(exc))
            return None
        if raw is None:
            return None
        try:
            return AnalyticsResponse.model_validate_json(raw)
        except ValueError:
            # A schema change deployed while old entries are still cached: drop
            # the entry rather than 500. Self-healing beats a manual FLUSHDB.
            logger.warning("analytics_cache_decode_failed")
            await self.invalidate()
            return None

    async def _cache_set(self, limit: int, window_hours: int, value: AnalyticsResponse) -> None:
        if self._cache is None:
            return
        try:
            await self._cache.set(
                self._key(limit, window_hours),
                value.model_dump_json(),
                ex=ANALYTICS_CACHE_TTL_SECONDS,
            )
        except (TimeoutError, RedisError, OSError, TypeError, json.JSONDecodeError) as exc:
            logger.warning("analytics_cache_set_failed", error=str(exc))

    async def invalidate(self) -> None:
        """Drop every cached analytics view (used by the runbook's cache-flush step)."""
        if self._cache is None:
            return
        try:
            keys = [key async for key in self._cache.scan_iter(match=f"{ANALYTICS_CACHE_KEY}:*")]
            if keys:
                await self._cache.delete(*keys)
        except (TimeoutError, RedisError, OSError) as exc:
            logger.warning("analytics_cache_invalidate_failed", error=str(exc))
