"""HTTP transport layer: routers and dependency wiring.

This package may import from `app.services`, `app.schemas` and `app.core`.
Nothing outside it may import *from* it -- that one-way rule is what keeps the
service layer usable from the Celery worker and from unit tests.
"""
