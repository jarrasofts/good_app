"""Pydantic contracts for the public HTTP API.

Everything a client can send or receive is declared here, which makes the
package the natural place to review breaking changes.
"""

from app.schemas.analytics import AnalyticsResponse, TopLinkItem
from app.schemas.health import DependencyStatus, LivenessResponse, ReadinessResponse
from app.schemas.link import (
    ErrorDetail,
    LinkCreatedResponse,
    LinkCreateRequest,
    LinkResponse,
)

__all__ = [
    "AnalyticsResponse",
    "DependencyStatus",
    "ErrorDetail",
    "LinkCreateRequest",
    "LinkCreatedResponse",
    "LinkResponse",
    "LivenessResponse",
    "ReadinessResponse",
    "TopLinkItem",
]
