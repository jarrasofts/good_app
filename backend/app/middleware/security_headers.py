"""Security response headers.

The API is consumed by a browser SPA, and one of its endpoints issues redirects
to arbitrary third-party URLs. That combination makes response headers the
cheapest, highest-leverage hardening available.

Each header below exists for a specific attack:

``Content-Security-Policy``
    Even though JSON responses are not rendered, a mis-sniffed response or a
    future HTML error page could execute script. `default-src 'none'` means the
    API's own responses can load nothing at all.
``X-Content-Type-Options: nosniff``
    Stops browsers from MIME-sniffing a JSON response into HTML/JS -- the
    classic route from "reflected input" to "stored XSS".
``X-Frame-Options`` / ``frame-ancestors``
    Clickjacking.
``Referrer-Policy``
    Without it, the *short URL* (which may be sensitive) leaks to the
    destination site in the `Referer` header of the redirect.
``Strict-Transport-Security``
    Downgrade/stripping attacks. Off by default because sending it over plain
    HTTP in local dev poisons the browser's HSTS cache for `localhost`.
``Permissions-Policy``
    Denies powerful browser features nothing here needs.
``Cross-Origin-*``
    Process isolation (Spectre-class side channels) and resource-embedding
    control.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from app.core.config import Settings

# A JSON API needs to load exactly nothing. `frame-ancestors 'none'` is the
# modern replacement for X-Frame-Options (we send both for older browsers).
API_CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; sandbox"

# The interactive docs need a little more: Swagger UI loads its bundle and the
# inline initialiser. Scoped to the docs routes only, never to data endpoints.
DOCS_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "font-src 'self' https://cdn.jsdelivr.net; "
    "connect-src 'self'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply a hardened set of security headers to every response."""

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        super().__init__(app)
        self._settings = settings

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)

        is_docs = request.url.path.startswith(_DOCS_PATHS)
        response.headers.setdefault("Content-Security-Policy", DOCS_CSP if is_docs else API_CSP)

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        # `strict-origin-when-cross-origin` still sends the origin to same-scheme
        # third parties; `no-referrer` is correct for a redirector because the
        # short URL itself can be a secret.
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy",
            "accelerometer=(), autoplay=(), camera=(), display-capture=(), "
            "encrypted-media=(), fullscreen=(), geolocation=(), gyroscope=(), "
            "magnetometer=(), microphone=(), midi=(), payment=(), usb=()",
        )
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-site")
        # X-XSS-Protection is deprecated and its filter introduced its own
        # vulnerabilities; explicitly disabling it is the current guidance.
        response.headers.setdefault("X-XSS-Protection", "0")
        # Removes the "uvicorn"/"nginx" fingerprint that helps attackers pick
        # a version-specific exploit.
        response.headers["Server"] = self._settings.app_name

        if self._settings.hsts_enabled:
            response.headers.setdefault(
                "Strict-Transport-Security",
                f"max-age={self._settings.hsts_max_age_seconds}; includeSubDomains; preload",
            )

        return response
