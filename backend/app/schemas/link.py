"""Request/response contracts for link creation.

These models *are* the public API. Two rules keep them honest:

* Request models are strict (`extra="forbid"`) so a typo in a client field name
  is a loud 422, not a silently ignored option.
* Response models never expose internal identifiers (the surrogate `id`) --
  that keeps us free to change the storage layout without a breaking change.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator

from app.core.security import AliasValidationError, sanitize_alias

# `AnyHttpUrl` enforces scheme in {http, https} plus a syntactically valid host.
# Everything beyond that (length, private ranges, embedded credentials) lives in
# `app.core.security.validate_target_url`, because those rules are policy and
# need the Settings object.
HttpUrlStr = Annotated[AnyHttpUrl, Field(description="Absolute http(s) destination URL.")]

CustomAlias = Annotated[
    str,
    Field(
        min_length=3,
        # Spec: "less than 20 chars". `max_length` is inclusive, so 19 is the
        # largest accepted value. The service re-checks against the configured
        # limit -- validation here is only the fast, declarative first pass.
        max_length=19,
        pattern=r"^[a-zA-Z0-9\-]+$",
        description="Optional vanity alias: letters, digits and hyphens only.",
        examples=["summer-sale"],
    ),
]


class LinkCreateRequest(BaseModel):
    """Body of `POST /api/links`."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "examples": [
                {"long_url": "https://example.com/very/long/path?utm_source=newsletter"},
                {"long_url": "https://example.com/promo", "custom_alias": "summer-sale"},
            ]
        },
    )

    long_url: HttpUrlStr
    custom_alias: CustomAlias | None = None

    @field_validator("custom_alias")
    @classmethod
    def _sanitize_alias(cls, value: str | None) -> str | None:
        """Run the shared sanitiser so HTTP and internal callers share one rule.

        The declarative `pattern` above already rejects anything dangerous; this
        validator adds the semantic checks (reserved words, hyphen placement)
        and, crucially, guarantees that *every* path into the domain uses the
        same sanitiser -- not just the HTTP one.
        """
        if value is None:
            return None
        try:
            # 20 mirrors `Settings.custom_alias_max_length`. The service layer
            # re-validates with the live setting; duplicating the default here
            # keeps the generated OpenAPI schema accurate.
            return sanitize_alias(value, max_length=20)
        except AliasValidationError as exc:
            raise ValueError(str(exc)) from exc

    # NOTE: the "don't shorten our own short links" rule needs `Settings`
    # (it compares against BASE_URL), so it lives in `LinkService.create_link`
    # rather than here. Schemas stay free of runtime configuration.


class LinkResponse(BaseModel):
    """Representation of a created (or fetched) short link."""

    model_config = ConfigDict(
        from_attributes=True,  # build directly from the ORM object
        json_schema_extra={
            "examples": [
                {
                    "short_code": "aB3xY7z",
                    "short_url": "https://sho.rt/aB3xY7z",
                    "long_url": "https://example.com/very/long/path",
                    "is_custom": False,
                    "created_at": "2026-07-25T10:15:00Z",
                    "expires_at": None,
                }
            ]
        },
    )

    short_code: str = Field(description="The generated or requested code.")
    short_url: str = Field(description="Fully qualified short URL, ready to share.")
    # `str`, not `AnyHttpUrl`: Pydantic normalises URLs on serialisation (adding
    # a trailing slash to bare authorities, lowercasing the host). Echoing back
    # exactly what was stored avoids surprising clients that compare strings.
    long_url: str
    is_custom: bool = False
    created_at: datetime
    expires_at: datetime | None = None


class LinkCreatedResponse(LinkResponse):
    """201 response body. Distinct type so the OpenAPI docs read clearly."""


class ErrorDetail(BaseModel):
    """RFC-7807-flavoured error body used by every failure path."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "detail": "Alias 'summer-sale' is already taken.",
                    "code": "alias_taken",
                    "request_id": "0f9d0b6a-1f0a-4a3a-9d1e-2e2f3a4b5c6d",
                }
            ]
        }
    )

    detail: str = Field(description="Human-readable explanation.")
    code: str = Field(description="Stable machine-readable error code.")
    # Echoing the correlation id lets a user paste it into a support ticket and
    # lets us find the exact request in the logs.
    request_id: str | None = None
    errors: list[dict[str, object]] | None = Field(
        default=None, description="Field-level validation failures, when applicable."
    )
