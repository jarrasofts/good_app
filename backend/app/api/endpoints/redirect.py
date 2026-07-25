"""`GET /{short_code}` -- the redirect. This is the hot path.

Everything about this handler is shaped by one goal: serve a 301 from cache in
single-digit milliseconds and never block on anything optional.

* Resolution goes through the Redis cache-aside path.
* The click event is *published*, not written -- see `dispatch_click_event`.
* `Cache-Control` lets browsers and CDNs absorb repeat traffic entirely.

Why 301 (permanent) rather than 302?
------------------------------------
301 is cacheable by default, so a browser that has followed the link once never
asks us again -- a large, free reduction in load. The trade-off is real: the
mapping becomes effectively immutable for clients that cached it, and clicks
served from the browser cache are invisible to our analytics. The spec asks for
301, and for a shortener whose links are immutable by design that is the right
call. A product that needs editable destinations or exact click counts should
use 302 + `Cache-Control: no-store`; the only change required is this decorator.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, status
from fastapi.responses import RedirectResponse

from app.api.deps import AppSettings, ClientIpHash, LinkServiceDep
from app.core.logging import get_logger
from app.services.link_service import dispatch_click_event

logger = get_logger(__name__)

router = APIRouter(tags=["redirect"])

# The pattern is a security control, not just validation: it means the catch-all
# route can never match a path containing `.`, `/` or `%`, so it cannot shadow
# `/openapi.json`, `/docs/oauth2-redirect` or a static asset path.
ShortCode = Annotated[
    str,
    Path(
        min_length=3,
        max_length=32,
        pattern=r"^[a-zA-Z0-9_-]+$",
        description="Short code or custom alias.",
        examples=["aB3xY7z"],
    ),
]

# Bound what we copy out of attacker-controlled headers before it travels
# through the broker and into the database.
MAX_REFERRER_LENGTH = 2048
MAX_USER_AGENT_LENGTH = 512


@router.api_route(
    "/{short_code}",
    # GET **and HEAD**. FastAPI's APIRoute -- unlike Starlette's plain Route --
    # does NOT add HEAD automatically to a GET route, so `@router.get` alone
    # makes every short link answer 405 to a HEAD request.
    #
    # That is a genuine interoperability bug for a link shortener specifically:
    # link validators, crawlers, uptime monitors and the unfurlers behind Slack,
    # Discord and iMessage all probe with HEAD. Every one of them would report
    # every link as broken. HEAD on a redirect is also the cheapest possible
    # check -- headers only, no body -- so it is exactly what they should use.
    #
    # Starlette returns the handler's headers with an empty body for HEAD, so
    # the same function serves both without change.
    methods=["GET", "HEAD"],
    status_code=status.HTTP_301_MOVED_PERMANENTLY,
    summary="Redirect to the original URL",
    response_class=RedirectResponse,
    responses={
        301: {"description": "Redirect to the destination URL."},
        404: {"description": "Unknown or expired short code."},
    },
    # This route is not part of the JSON API surface; hiding it keeps the
    # generated client clean.
    include_in_schema=False,
)
async def redirect_to_long_url(
    short_code: ShortCode,
    request: Request,
    service: LinkServiceDep,
    settings: AppSettings,
    ip_hash: ClientIpHash,
) -> RedirectResponse:
    """Resolve `short_code` and issue a 301, recording the click asynchronously."""
    result = await service.resolve(short_code)

    if not result.found:
        # A plain 404 with no hint about whether the code ever existed: that
        # distinction would help someone enumerate the keyspace.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Short link not found.")

    # Fire-and-forget. Awaited (it is a thread hand-off, ~microseconds) so a
    # broker failure is observed and counted rather than swallowed by a dangling
    # task -- but it can never fail the redirect.
    await dispatch_click_event(
        short_code,
        referrer=_header(request, "referer", MAX_REFERRER_LENGTH),
        user_agent=_header(request, "user-agent", MAX_USER_AGENT_LENGTH),
        ip_hash=ip_hash,
    )

    logger.info(
        "redirect_served",
        short_code=short_code,
        source=result.source,
        cache_hit=result.source == "cache",
    )

    response = RedirectResponse(
        url=result.long_url or "",
        status_code=status.HTTP_301_MOVED_PERMANENTLY,
    )
    # `public` so shared caches/CDNs may store it; `immutable` tells the browser
    # not to revalidate at all, which is accurate for our permanent mapping.
    response.headers["Cache-Control"] = (
        f"public, max-age={settings.redirect_cache_max_age_seconds}, immutable"
    )
    # Do not leak the short URL (which may be semi-secret) to the destination.
    response.headers["Referrer-Policy"] = "no-referrer"
    # The Location value is attacker-supplied at creation time; nosniff plus an
    # explicit empty body removes any chance of content being rendered.
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _header(request: Request, name: str, limit: int) -> str | None:
    """Read and bound a request header."""
    value = request.headers.get(name)
    if not value:
        return None
    return value[:limit]
