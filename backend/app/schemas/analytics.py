"""Response contracts for the analytics endpoint.

This is the schema the frontend and the Pact contract test both pin against, so
changes here are breaking changes. Fields are additive-only by convention.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class TopLinkItem(BaseModel):
    """One row of the "most visited links" table."""

    model_config = ConfigDict(from_attributes=True)

    short_code: str = Field(description="Short code of the link.")
    short_url: str = Field(description="Fully qualified short URL.")
    long_url: str = Field(description="Destination the short code resolves to.")
    clicks: int = Field(ge=0, description="Clicks recorded inside the reporting window.")
    last_click_at: datetime | None = Field(
        default=None, description="Timestamp of the most recent click in the window."
    )
    created_at: datetime = Field(description="When the link itself was created.")


class AnalyticsResponse(BaseModel):
    """Body of `GET /api/analytics`."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "window_hours": 24,
                    "generated_at": "2026-07-25T12:00:00Z",
                    "total_clicks": 1842,
                    "items": [
                        {
                            "short_code": "aB3xY7z",
                            "short_url": "https://sho.rt/aB3xY7z",
                            "long_url": "https://example.com/promo",
                            "clicks": 512,
                            "last_click_at": "2026-07-25T11:58:12Z",
                            "created_at": "2026-07-20T08:00:00Z",
                        }
                    ],
                }
            ]
        }
    )

    window_hours: int = Field(ge=1, description="Size of the reporting window in hours.")
    generated_at: datetime = Field(description="Server time the report was computed.")
    total_clicks: int = Field(
        ge=0, description="Total clicks across the returned links inside the window."
    )
    items: list[TopLinkItem] = Field(
        default_factory=list, description="Links ordered by click count, descending."
    )
