"""Cross-cutting concerns: configuration, logging, security, telemetry, Celery.

Nothing in this package may import from `app.api` or `app.services` -- it sits
at the bottom of the dependency graph so it can be imported from anywhere
(including the Celery worker, which never loads the HTTP layer).
"""
