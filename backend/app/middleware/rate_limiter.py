"""Distributed sliding-window rate limiter backed by Redis.

Why a sliding window rather than a fixed window?
------------------------------------------------
A fixed window ("100 requests per minute, reset on the minute") allows a
*burst of 200* across the boundary: 100 at 11:59:59 and 100 at 12:00:00. A
sliding window counts the requests in the trailing N seconds from *now*, so the
limit holds at every instant.

Implementation: one Redis sorted set per (scope, identity). Members are unique
per request, scores are millisecond timestamps.

    ZREMRANGEBYSCORE key 0 (now - window)   -- evict everything outside the window
    ZCARD key                                -- how many are left
    ZADD  key now member                     -- record this request (if allowed)
    PEXPIRE key window                       -- self-cleaning; no cron needed

All four run inside a **Lua script**, which Redis executes atomically. Doing it
with a client-side pipeline would leave a race where two concurrent requests
both read `count = limit - 1` and both proceed.

Failure policy: **fail open**. If Redis is unavailable the request is allowed.
For a public redirector, availability beats perfect enforcement -- and the
`failed_open` metric makes the degradation visible so it does not go unnoticed.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import RATE_LIMIT_DECISIONS
from app.core.security import client_ip_from_request

logger = get_logger(__name__)

# KEYS[1] = bucket key
# ARGV[1] = now (ms), ARGV[2] = window (ms), ARGV[3] = limit, ARGV[4] = member id
# Returns {allowed, remaining, retry_after_ms}
SLIDING_WINDOW_SCRIPT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

-- Drop entries that have aged out of the trailing window.
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)

local count = redis.call('ZCARD', key)

if count < limit then
    redis.call('ZADD', key, now, member)
    -- Refresh the TTL on every write so an idle key disappears on its own.
    redis.call('PEXPIRE', key, window)
    return {1, limit - count - 1, 0}
end

-- Rejected: tell the caller exactly when the oldest entry expires so the
-- Retry-After header is precise instead of a guess.
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_after = window
if oldest[2] then
    retry_after = (tonumber(oldest[2]) + window) - now
    if retry_after < 0 then retry_after = 0 end
end
redis.call('PEXPIRE', key, window)
return {0, 0, retry_after}
"""


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    """A named bucket: N requests per window."""

    scope: str
    limit: int
    window_seconds: int


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    reset_at: int


class RateLimiterMiddleware(BaseHTTPMiddleware):
    """Per-IP sliding-window rate limiting with separate read/write budgets."""

    # Never rate-limit the kubelet or Prometheus: throttling a liveness probe
    # gets healthy pods restarted, which is the opposite of protection.
    EXEMPT_PATHS = frozenset(
        {"/health", "/health/live", "/health/ready", "/metrics", "/openapi.json"}
    )
    EXEMPT_PREFIXES = ("/docs", "/redoc")

    # Methods that mutate state get the tighter "write" budget.
    WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: Settings,
        redis_factory: Callable[[], Redis] | None = None,
    ) -> None:
        super().__init__(app)
        self._settings = settings
        # Injected as a *factory* rather than an instance so the middleware can
        # be constructed before the Redis pool exists (app startup ordering) and
        # so tests can swap in a fake.
        self._redis_factory = redis_factory
        self._read_rule = RateLimitRule(
            scope="read",
            limit=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )
        self._write_rule = RateLimitRule(
            scope="write",
            limit=settings.rate_limit_write_requests,
            window_seconds=settings.rate_limit_write_window_seconds,
        )

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not self._should_limit(request):
            return await call_next(request)

        rule = self._write_rule if request.method in self.WRITE_METHODS else self._read_rule
        identity = client_ip_from_request(request, self._settings.trusted_proxy_hops)
        decision = await self._check(rule, identity)

        if not decision.allowed:
            RATE_LIMIT_DECISIONS.labels(decision="rejected", scope=rule.scope).inc()
            logger.warning(
                "rate_limit_exceeded",
                scope=rule.scope,
                limit=rule.limit,
                window_seconds=rule.window_seconds,
            )
            return self._too_many_requests(request, decision)

        RATE_LIMIT_DECISIONS.labels(decision="allowed", scope=rule.scope).inc()
        response = await call_next(request)
        self._apply_headers(response, decision)
        return response

    # ------------------------------------------------------------------ #
    def _should_limit(self, request: Request) -> bool:
        if not self._settings.rate_limit_enabled:
            return False
        path = request.url.path
        if path in self.EXEMPT_PATHS or path.startswith(self.EXEMPT_PREFIXES):
            return False
        # CORS preflights carry no credentials and no body; counting them would
        # halve the effective budget of a browser client.
        return request.method != "OPTIONS"

    async def _check(self, rule: RateLimitRule, identity: str) -> RateLimitDecision:
        redis = self._get_redis()
        now_ms = int(time.time() * 1000)
        window_ms = rule.window_seconds * 1000
        key = f"ratelimit:{rule.scope}:{identity}"

        if redis is None:
            return self._fail_open(rule, now_ms)

        try:
            script = redis.register_script(SLIDING_WINDOW_SCRIPT)
            raw = await script(
                keys=[key],
                args=[now_ms, window_ms, rule.limit, f"{now_ms}-{uuid.uuid4().hex}"],
            )
        except (TimeoutError, RedisError, OSError) as exc:
            logger.warning("rate_limit_backend_unavailable", error=str(exc), scope=rule.scope)
            return self._fail_open(rule, now_ms)

        allowed, remaining, retry_after_ms = (int(value) for value in raw)
        return RateLimitDecision(
            allowed=bool(allowed),
            limit=rule.limit,
            remaining=max(0, remaining),
            # Always round *up*: advertising 0 seconds invites an immediate retry
            # that is guaranteed to fail again.
            retry_after_seconds=max(1, -(-retry_after_ms // 1000)) if not allowed else 0,
            reset_at=(now_ms + window_ms) // 1000,
        )

    def _fail_open(self, rule: RateLimitRule, now_ms: int) -> RateLimitDecision:
        RATE_LIMIT_DECISIONS.labels(decision="failed_open", scope=rule.scope).inc()
        return RateLimitDecision(
            allowed=True,
            limit=rule.limit,
            remaining=rule.limit,
            retry_after_seconds=0,
            reset_at=(now_ms + rule.window_seconds * 1000) // 1000,
        )

    def _get_redis(self) -> Redis | None:
        if self._redis_factory is None:
            return None
        try:
            return self._redis_factory()
        except Exception as exc:
            logger.warning("rate_limit_redis_factory_failed", error=str(exc))
            return None

    @staticmethod
    def _apply_headers(response: Response, decision: RateLimitDecision) -> None:
        # The draft IETF `RateLimit-*` names plus the de-facto `X-RateLimit-*`
        # ones, because real clients in the wild read either.
        response.headers["X-RateLimit-Limit"] = str(decision.limit)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        response.headers["X-RateLimit-Reset"] = str(decision.reset_at)
        response.headers["RateLimit-Limit"] = str(decision.limit)
        response.headers["RateLimit-Remaining"] = str(decision.remaining)

    def _too_many_requests(self, request: Request, decision: RateLimitDecision) -> JSONResponse:
        response = JSONResponse(
            status_code=429,
            content={
                "detail": "Rate limit exceeded. Please retry later.",
                "code": "rate_limit_exceeded",
                "request_id": getattr(request.state, "request_id", None),
            },
        )
        self._apply_headers(response, decision)
        response.headers["Retry-After"] = str(decision.retry_after_seconds)
        return response
