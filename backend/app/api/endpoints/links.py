"""`POST /api/links` -- create a short link."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response, status

from app.api.deps import ClientIpHash, LinkServiceDep
from app.core.logging import get_logger
from app.schemas.link import ErrorDetail, LinkCreatedResponse, LinkCreateRequest

logger = get_logger(__name__)

router = APIRouter(tags=["links"])


@router.post(
    "/links",
    response_model=LinkCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a short link",
    # Documenting the failure modes is part of the contract: clients branch on
    # them, and the generated OpenAPI schema is what the frontend types derive from.
    responses={
        409: {"model": ErrorDetail, "description": "The requested alias is already taken."},
        422: {"model": ErrorDetail, "description": "Validation failed."},
        429: {"model": ErrorDetail, "description": "Rate limit exceeded."},
        503: {"model": ErrorDetail, "description": "Could not allocate a unique short code."},
    },
)
async def create_link(
    payload: LinkCreateRequest,
    service: LinkServiceDep,
    request: Request,
    response: Response,
    creator_ip_hash: ClientIpHash,
) -> LinkCreatedResponse:
    """Create a short link, optionally with a user-supplied alias.

    Errors raised by the service layer (`AliasAlreadyExistsError`,
    `InvalidUrlError`, ...) are converted to HTTP responses by the single
    exception handler registered in `app.main`. Keeping that mapping in one
    place means every endpoint reports errors identically, and the endpoint
    itself stays free of try/except noise.
    """
    link = await service.create_link(payload, creator_ip_hash=creator_ip_hash)

    short_url = service.build_short_url(link.short_code)

    # 201 responses should point at the created resource. We point at the short
    # URL itself, which is the thing the caller actually wants.
    response.headers["Location"] = short_url
    # Creation is never cacheable.
    response.headers["Cache-Control"] = "no-store"

    logger.info(
        "link_create_request_completed",
        short_code=link.short_code,
        request_id=getattr(request.state, "request_id", None),
    )

    return LinkCreatedResponse(
        short_code=link.short_code,
        short_url=short_url,
        long_url=link.long_url,
        is_custom=link.is_custom,
        created_at=link.created_at,
        expires_at=link.expires_at,
    )
