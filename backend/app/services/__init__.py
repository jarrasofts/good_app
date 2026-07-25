"""Business logic.

Services take their collaborators (session, cache, settings) via the constructor
rather than importing globals. That is what lets a unit test pass a mock Redis
-- or `None` -- and exercise the real code path without any infrastructure.
"""

from app.services.analytics_service import AnalyticsService
from app.services.link_service import (
    AliasAlreadyExistsError,
    InvalidAliasError,
    InvalidUrlError,
    LinkService,
    LinkServiceError,
    ResolutionResult,
    ShortCodeGenerationError,
    dispatch_click_event,
)

__all__ = [
    "AliasAlreadyExistsError",
    "AnalyticsService",
    "InvalidAliasError",
    "InvalidUrlError",
    "LinkService",
    "LinkServiceError",
    "ResolutionResult",
    "ShortCodeGenerationError",
    "dispatch_click_event",
]
