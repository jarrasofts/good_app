"""Link creation and resolution.

This module owns the two behaviours that define the product:

``create_link``
    Validate, allocate a unique short code, persist. Uniqueness is enforced by
    the database's unique index -- never by a read-then-write check, which is a
    textbook race condition under concurrency.

``resolve``
    The hot path. Cache-aside against Redis with negative caching, falling back
    to PostgreSQL. Redis is treated as strictly optional: every Redis call is
    wrapped so that a cache outage degrades latency, not availability.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import (
    CACHE_OPERATIONS,
    CLICK_EVENTS_DISPATCHED,
    LINK_CREATION_FAILURES,
    LINKS_CREATED,
    REDIRECT_RESOLUTION_SECONDS,
    REDIRECTS,
    SHORT_CODE_COLLISIONS,
)
from app.core.security import (
    AliasValidationError,
    UrlValidationError,
    generate_short_code,
    sanitize_alias,
    validate_target_url,
)
from app.db.models import Link
from app.schemas.link import LinkCreateRequest

logger = get_logger(__name__)

# Cache key namespace. Prefixing keeps `SCAN MATCH link:*` useful during an
# incident and prevents collisions with the rate limiter's keys in the same db.
CACHE_KEY_PREFIX = "link:"

# Sentinel stored for known-missing codes. A distinct, non-URL value so it can
# never be confused with a real destination.
NEGATIVE_CACHE_SENTINEL = "\x00__miss__"


class LinkServiceError(Exception):
    """Base class for domain errors raised by this service."""

    code = "link_error"
    status_code = 400


class AliasAlreadyExistsError(LinkServiceError):
    """The requested custom alias is taken."""

    code = "alias_taken"
    status_code = 409


class InvalidAliasError(LinkServiceError):
    code = "invalid_alias"
    status_code = 422


class InvalidUrlError(LinkServiceError):
    code = "invalid_url"
    status_code = 422


class ShortCodeGenerationError(LinkServiceError):
    """Ran out of attempts generating a unique random code."""

    code = "code_generation_failed"
    status_code = 503


@dataclass(frozen=True, slots=True)
class ResolutionResult:
    """Outcome of a short-code lookup, including where it came from.

    The `source` field is what makes cache-hit-ratio metrics possible without
    the endpoint having to know anything about caching.
    """

    long_url: str | None
    source: str  # "cache" | "negative_cache" | "database"

    @property
    def found(self) -> bool:
        return self.long_url is not None


class LinkService:
    """Business logic for links. Framework-agnostic and directly unit-testable."""

    def __init__(self, session: AsyncSession, cache: Redis | None, settings: Settings) -> None:
        self._session = session
        # `cache=None` is a supported mode: it makes every request go to the
        # database, which is exactly what unit tests (and a Redis outage) want.
        self._cache = cache
        self._settings = settings

    # ------------------------------------------------------------------ #
    # Creation
    # ------------------------------------------------------------------ #
    async def create_link(
        self, payload: LinkCreateRequest, *, creator_ip_hash: str | None = None
    ) -> Link:
        """Create and persist a new short link.

        Raises:
            InvalidUrlError: destination failed policy validation.
            InvalidAliasError: alias failed sanitisation.
            AliasAlreadyExistsError: alias is already in use.
            ShortCodeGenerationError: could not find a free random code.
        """
        long_url = self._validate_destination(str(payload.long_url))

        if payload.custom_alias is not None:
            link = await self._create_with_alias(long_url, payload.custom_alias, creator_ip_hash)
            LINKS_CREATED.labels(alias_type="custom").inc()
        else:
            link = await self._create_with_generated_code(long_url, creator_ip_hash)
            LINKS_CREATED.labels(alias_type="generated").inc()

        # Warm the cache immediately. A freshly created link is overwhelmingly
        # likely to be clicked within seconds (the user pastes it somewhere), so
        # this converts a guaranteed cache miss into a hit.
        await self._cache_set(link.short_code, link.long_url, self._settings.cache_ttl_seconds)

        logger.info(
            "link_created",
            short_code=link.short_code,
            is_custom=link.is_custom,
            long_url_host=urlparse(link.long_url).hostname,
        )
        return link

    def _validate_destination(self, url: str) -> str:
        """Apply policy validation to the destination URL."""
        try:
            validated = validate_target_url(url, self._settings)
        except UrlValidationError as exc:
            LINK_CREATION_FAILURES.labels(reason="invalid_url").inc()
            raise InvalidUrlError(str(exc)) from exc

        # Refuse to shorten our own short links: chains create redirect loops and
        # make abuse attribution impossible.
        base_host = urlparse(self._settings.public_base_url).hostname
        target_host = urlparse(validated).hostname
        if base_host and target_host and base_host.lower() == target_host.lower():
            LINK_CREATION_FAILURES.labels(reason="invalid_url").inc()
            raise InvalidUrlError("Refusing to shorten a URL that is already a short link.")

        return validated

    async def _create_with_alias(
        self, long_url: str, alias: str, creator_ip_hash: str | None
    ) -> Link:
        try:
            short_code = sanitize_alias(alias, max_length=self._settings.custom_alias_max_length)
        except AliasValidationError as exc:
            raise InvalidAliasError(str(exc)) from exc

        link = Link(
            short_code=short_code,
            long_url=long_url,
            is_custom=True,
            created_by_ip_hash=creator_ip_hash,
        )
        self._session.add(link)
        try:
            # `flush` sends the INSERT and surfaces the unique violation *here*,
            # inside our try block, rather than at commit time in the middleware.
            await self._session.flush()
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            LINK_CREATION_FAILURES.labels(reason="alias_taken").inc()
            raise AliasAlreadyExistsError(f"Alias '{short_code}' is already taken.") from exc

        await self._session.refresh(link)
        return link

    async def _create_with_generated_code(self, long_url: str, creator_ip_hash: str | None) -> Link:
        """Insert with a random code, retrying on the (rare) collision.

        Optimistic insert-and-catch rather than SELECT-then-INSERT: the latter
        has a race window between the check and the write, so under concurrency
        it produces duplicate-key 500s. Letting the unique index arbitrate is
        both correct and one round-trip cheaper.
        """
        last_error: Exception | None = None

        for attempt in range(self._settings.short_code_max_attempts):
            short_code = generate_short_code(self._settings.short_code_length)
            link = Link(
                short_code=short_code,
                long_url=long_url,
                is_custom=False,
                created_by_ip_hash=creator_ip_hash,
            )
            self._session.add(link)
            try:
                await self._session.flush()
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                last_error = exc
                SHORT_CODE_COLLISIONS.inc()
                logger.warning("short_code_collision", short_code=short_code, attempt=attempt + 1)
                continue

            await self._session.refresh(link)
            return link

        LINK_CREATION_FAILURES.labels(reason="collision_exhausted").inc()
        raise ShortCodeGenerationError(
            "Could not allocate a unique short code. The keyspace may be saturated; "
            "increase SHORT_CODE_LENGTH."
        ) from last_error

    # ------------------------------------------------------------------ #
    # Resolution (hot path)
    # ------------------------------------------------------------------ #
    async def resolve(self, short_code: str) -> ResolutionResult:
        """Resolve a short code to its destination using cache-aside.

        Flow:
            1. Redis GET. Hit -> return. Negative sentinel -> return "not found".
            2. Miss -> PostgreSQL SELECT (parameterised, unique-index lookup).
            3. Populate Redis with either the URL (long TTL) or the negative
               sentinel (short TTL) and return.

        Negative caching matters more than it looks: short-code scanners
        generate a flood of misses, and without it every one of those becomes a
        database query. It is the cheapest DoS mitigation available.
        """
        started = time.perf_counter()

        cached = await self._cache_get(short_code)
        if cached == NEGATIVE_CACHE_SENTINEL:
            REDIRECTS.labels(outcome="miss").inc()
            REDIRECT_RESOLUTION_SECONDS.labels(source="negative_cache").observe(
                time.perf_counter() - started
            )
            return ResolutionResult(long_url=None, source="negative_cache")

        if cached is not None:
            REDIRECTS.labels(outcome="hit").inc()
            REDIRECT_RESOLUTION_SECONDS.labels(source="cache").observe(
                time.perf_counter() - started
            )
            return ResolutionResult(long_url=cached, source="cache")

        link = await self._fetch_link(short_code)

        if link is None:
            await self._cache_set(
                short_code, NEGATIVE_CACHE_SENTINEL, self._settings.negative_cache_ttl_seconds
            )
            REDIRECTS.labels(outcome="miss").inc()
            REDIRECT_RESOLUTION_SECONDS.labels(source="database").observe(
                time.perf_counter() - started
            )
            return ResolutionResult(long_url=None, source="database")

        await self._cache_set(short_code, link.long_url, self._settings.cache_ttl_seconds)
        REDIRECTS.labels(outcome="hit").inc()
        REDIRECT_RESOLUTION_SECONDS.labels(source="database").observe(time.perf_counter() - started)
        return ResolutionResult(long_url=link.long_url, source="database")

    async def _fetch_link(self, short_code: str) -> Link | None:
        """Load a live (non-expired) link by code."""
        now = datetime.now(UTC)
        stmt = select(Link).where(Link.short_code == short_code)
        result = await self._session.execute(stmt)
        link = result.scalar_one_or_none()

        if link is None:
            return None
        if link.expires_at is not None and link.expires_at <= now:
            # Expired links behave exactly like missing ones from the outside.
            return None
        return link

    async def get_by_code(self, short_code: str) -> Link | None:
        """Fetch the full ORM object (used by admin/analytics paths, not redirects)."""
        return await self._fetch_link(short_code)

    # ------------------------------------------------------------------ #
    # Cache helpers -- every one of these must fail open
    # ------------------------------------------------------------------ #
    def _key(self, short_code: str) -> str:
        return f"{CACHE_KEY_PREFIX}{short_code}"

    async def _cache_get(self, short_code: str) -> str | None:
        if self._cache is None:
            return None
        try:
            value = await self._cache.get(self._key(short_code))
        except (TimeoutError, RedisError, OSError) as exc:
            # Fail open: a cache error must never turn into a user-visible error.
            CACHE_OPERATIONS.labels(operation="lookup", result="error").inc()
            logger.warning("cache_get_failed", short_code=short_code, error=str(exc))
            return None

        if value is None:
            CACHE_OPERATIONS.labels(operation="lookup", result="miss").inc()
            return None

        # redis-py types `get` as returning `bytes | str | None` because that
        # depends on `decode_responses`. Our pool sets `decode_responses=True`
        # (see app/db/redis.py), so the value is always `str` -- but decode
        # defensively rather than casting, so a future pool change degrades to a
        # correct value instead of a confusing TypeError deep in a caller.
        text = value.decode("utf-8") if isinstance(value, bytes) else str(value)

        if text == NEGATIVE_CACHE_SENTINEL:
            CACHE_OPERATIONS.labels(operation="lookup", result="negative").inc()
        else:
            CACHE_OPERATIONS.labels(operation="lookup", result="hit").inc()
        return text

    async def _cache_set(self, short_code: str, value: str, ttl: int) -> None:
        if self._cache is None:
            return
        try:
            await self._cache.set(self._key(short_code), value, ex=ttl)
            CACHE_OPERATIONS.labels(operation="store", result="ok").inc()
        except (TimeoutError, RedisError, OSError) as exc:
            CACHE_OPERATIONS.labels(operation="store", result="error").inc()
            logger.warning("cache_set_failed", short_code=short_code, error=str(exc))

    async def invalidate(self, short_code: str) -> None:
        """Drop a code from the cache. Called whenever a link changes or is deleted."""
        if self._cache is None:
            return
        try:
            await self._cache.delete(self._key(short_code))
            CACHE_OPERATIONS.labels(operation="invalidate", result="ok").inc()
        except (TimeoutError, RedisError, OSError) as exc:
            CACHE_OPERATIONS.labels(operation="invalidate", result="error").inc()
            logger.warning("cache_invalidate_failed", short_code=short_code, error=str(exc))

    # ------------------------------------------------------------------ #
    # Presentation helper
    # ------------------------------------------------------------------ #
    def build_short_url(self, short_code: str) -> str:
        return f"{self._settings.public_base_url}/{short_code}"


async def dispatch_click_event(
    short_code: str,
    *,
    referrer: str | None,
    user_agent: str | None,
    ip_hash: str | None,
    occurred_at: datetime | None = None,
) -> bool:
    """Publish a click event to Celery without blocking the redirect.

    Two deliberate decisions:

    * `asyncio.to_thread` -- kombu's publish is synchronous socket I/O. Calling
      it directly from a coroutine blocks the event loop for the duration of the
      round-trip, which under load stalls *every* concurrent request on that
      worker.
    * Broad `except Exception` -- analytics is best-effort. If the broker is
      unreachable we log, count it, and still serve the 301. Losing a click
      metric is acceptable; failing a user's redirect is not.

    Returns True when the event was handed to the broker.
    """
    from app.core.celery_app import log_click_event

    timestamp = (occurred_at or datetime.now(UTC)).isoformat()

    try:
        await asyncio.to_thread(
            log_click_event.delay,
            short_code,
            timestamp,
            referrer,
            user_agent,
            ip_hash,
        )
    except Exception as exc:
        CLICK_EVENTS_DISPATCHED.labels(status="failed").inc()
        logger.warning("click_event_dispatch_failed", short_code=short_code, error=str(exc))
        return False

    CLICK_EVENTS_DISPATCHED.labels(status="queued").inc()
    return True
