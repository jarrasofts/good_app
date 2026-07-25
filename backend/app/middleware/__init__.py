"""Cross-cutting ASGI middleware.

Ordering is set in `app.main.create_app` and matters a great deal:

    CorrelationId      (outermost -- every log line, including errors, gets an id)
      SecurityHeaders  (must wrap error responses too, not just happy paths)
        CORS           (so a 429 still carries Access-Control-Allow-Origin)
          RateLimiter  (innermost -- cheapest thing that can reject a request)
            router

All three are implemented with `BaseHTTPMiddleware`. That has a small cost
(each one wraps the response in an anyio task group) but keeps them readable and
testable; on the redirect hot path the total overhead is on the order of tens of
microseconds, far below the Redis round-trip it protects.
"""

from app.middleware.correlation_id import CorrelationIdMiddleware
from app.middleware.rate_limiter import RateLimiterMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware

__all__ = [
    "CorrelationIdMiddleware",
    "RateLimiterMiddleware",
    "SecurityHeadersMiddleware",
]
