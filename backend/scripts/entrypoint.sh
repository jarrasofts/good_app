#!/usr/bin/env bash
#
# API container entrypoint.
#
# Waits for PostgreSQL, optionally applies migrations, then execs the server.
#
# On migrations: `RUN_MIGRATIONS=true` is convenient for Docker Compose and a
# single-replica staging environment, but it is the WRONG model for production
# with multiple replicas -- N pods would race to apply the same migration.
# Production uses the Helm pre-install/pre-upgrade Job instead
# (k8s/helm/urlshortener/templates/migration-job.yaml), which runs exactly once
# per release before any new pod starts.
#
set -euo pipefail

RUN_MIGRATIONS="${RUN_MIGRATIONS:-false}"
WAIT_FOR_DB="${WAIT_FOR_DB:-true}"
WAIT_TIMEOUT_SECONDS="${WAIT_TIMEOUT_SECONDS:-60}"

if [[ "${WAIT_FOR_DB}" == "true" ]]; then
    echo "[entrypoint] waiting for PostgreSQL..."
    python - "${WAIT_TIMEOUT_SECONDS}" <<'PY'
import asyncio
import sys
import time

from app.core.config import get_settings

timeout = float(sys.argv[1])


async def main() -> int:
    import asyncpg

    settings = get_settings()
    # asyncpg wants a bare postgresql:// DSN, not SQLAlchemy's +asyncpg form.
    dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            connection = await asyncpg.connect(dsn, timeout=3)
            await connection.close()
            print("[entrypoint] PostgreSQL is ready")
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"[entrypoint] waiting for PostgreSQL: {type(exc).__name__}")
            await asyncio.sleep(2)

    print("[entrypoint] PostgreSQL unreachable", file=sys.stderr)
    return 1


sys.exit(asyncio.run(main()))
PY
fi

if [[ "${RUN_MIGRATIONS}" == "true" ]]; then
    echo "[entrypoint] applying database migrations"
    alembic upgrade head
    echo "[entrypoint] migrations applied"
fi

echo "[entrypoint] starting: $*"
# `exec` so the server becomes PID 1's child and receives SIGTERM directly.
exec "$@"
