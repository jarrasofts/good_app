"""URL shortener backend application package.

The package is intentionally layered:

    api/         -> HTTP transport (routers, dependency wiring)
    services/    -> business logic, framework agnostic and unit-testable
    db/          -> persistence adapters (SQLAlchemy, Redis)
    schemas/     -> Pydantic contracts (the public API surface)
    middleware/  -> cross-cutting ASGI concerns
    core/        -> configuration, logging, security, telemetry, Celery

Dependencies flow strictly inwards (api -> services -> db). Nothing in
`services/` imports from `api/`, which is what makes the service layer testable
without spinning up an HTTP stack.
"""

__version__ = "1.0.0"
