"""Test suite.

Layout:
    conftest.py                 shared fixtures (containers, app, client, reset)
    test_links.py               POST /api/links + sanitiser/service unit tests
    test_redirect.py            GET /{short_code}, caching, click dispatch
    test_analytics.py           GET /api/analytics: auth + aggregation
    test_middleware.py          correlation id, security headers, CORS, limits
    test_performance.py         micro-benchmarks, N+1 guards, SLO cross-checks
    test_contract_analytics.py  consumer-driven contract verification

Markers (`-m`):
    integration   needs Docker (PostgreSQL + Redis testcontainers)
    contract      consumer contract verification
    performance   timing-sensitive assertions
"""
