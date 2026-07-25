"""Health and readiness contracts.

Liveness and readiness are deliberately different shapes because they answer
different questions:

* **Liveness** -- "is this process wedged?" It must not depend on anything
  external. If it did, a Redis outage would make Kubernetes restart every
  healthy API pod, turning a degradation into an outage.
* **Readiness** -- "should this pod receive traffic right now?" It *does* check
  dependencies, so a pod that cannot reach PostgreSQL is quietly removed from
  the Service endpoints and rejoins automatically when it recovers.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class LivenessResponse(BaseModel):
    status: Literal["alive"] = "alive"
    service: str
    version: str


class DependencyStatus(BaseModel):
    name: str
    healthy: bool
    # Round-trip latency in milliseconds; surfacing it makes a slow dependency
    # visible before it becomes a failing one.
    latency_ms: float | None = None
    error: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "degraded"]
    service: str
    version: str
    environment: str
    dependencies: list[DependencyStatus] = Field(default_factory=list)
