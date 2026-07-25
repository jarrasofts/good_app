#!/usr/bin/env bash
#
# Celery worker entrypoint.
#
# Used as the container command for the `worker` Deployment (Helm) and the
# `celery_worker` service (Compose). Everything is tunable through the
# environment so the same image runs in both without a rebuild.
#
set -euo pipefail

# --- Tunables ---------------------------------------------------------------
# Concurrency: the click task is I/O bound (one INSERT), so processes spend most
# of their time waiting on the database. More than ~2x CPU wastes memory and,
# worse, multiplies the connection count against PostgreSQL -- which is a far
# scarcer resource than worker slots.
CELERY_CONCURRENCY="${CELERY_CONCURRENCY:-4}"

# Queue this worker consumes. Splitting queues per workload lets you scale (and
# fail) them independently -- a backlog of clicks must not delay anything else.
CELERY_QUEUE="${CELERY_TASK_QUEUE:-clicks}"

CELERY_LOGLEVEL="${CELERY_LOGLEVEL:-info}"

# Recycle a child process after N tasks. Cheap insurance against a slow leak in
# a C extension; the restart is invisible because acks_late re-delivers anything
# in flight.
CELERY_MAX_TASKS_PER_CHILD="${CELERY_MAX_TASKS_PER_CHILD:-1000}"

# Hard memory ceiling per child (KiB). Prevents one pathological task from
# taking the pod over its Kubernetes memory limit and getting the *whole pod*
# OOM-killed; the child is recycled instead.
CELERY_MAX_MEMORY_PER_CHILD="${CELERY_MAX_MEMORY_PER_CHILD:-256000}"

# `prefork` is the right pool here: the task body is synchronous (psycopg2), and
# prefork gives real parallelism plus crash isolation between tasks.
CELERY_POOL="${CELERY_POOL:-prefork}"

# A stable, unique name makes `celery inspect` output readable and lets Flower
# distinguish pods. Kubernetes injects HOSTNAME as the pod name.
WORKER_NAME="${CELERY_HOSTNAME:-worker@${HOSTNAME:-$(hostname)}}"

echo "[entrypoint] starting celery worker"
echo "[entrypoint]   queue=${CELERY_QUEUE} concurrency=${CELERY_CONCURRENCY} pool=${CELERY_POOL}"
echo "[entrypoint]   name=${WORKER_NAME}"

# Wait for the broker before starting. Without this the worker crash-loops for
# the first ~20 seconds of a cold `docker compose up`, which looks like a real
# failure in the logs and trains people to ignore restarts.
python - <<'PY'
import os
import sys
import time
import urllib.parse

import redis

url = os.environ.get("CELERY_BROKER_URL", "redis://redis:6379/1")
parsed = urllib.parse.urlparse(url)
deadline = time.time() + 60

while time.time() < deadline:
    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).ping()
        print(f"[entrypoint] broker reachable at {parsed.hostname}:{parsed.port}")
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        print(f"[entrypoint] waiting for broker: {exc}")
        time.sleep(2)

print("[entrypoint] broker unreachable after 60s", file=sys.stderr)
sys.exit(1)
PY

# `exec` replaces this shell with Celery so the worker becomes PID 1's direct
# child. Without it, SIGTERM would go to bash and the worker would be SIGKILLed
# at the end of the grace period, dropping in-flight tasks.
exec celery --app app.core.celery_app.celery_app worker \
    --loglevel="${CELERY_LOGLEVEL}" \
    --concurrency="${CELERY_CONCURRENCY}" \
    --queues="${CELERY_QUEUE}" \
    --pool="${CELERY_POOL}" \
    --hostname="${WORKER_NAME}" \
    --max-tasks-per-child="${CELERY_MAX_TASKS_PER_CHILD}" \
    --max-memory-per-child="${CELERY_MAX_MEMORY_PER_CHILD}" \
    `# gossip/mingle are worker-to-worker chatter that scales O(n^2) with the` \
    `# replica count and buys nothing for a single-queue workload. Heartbeats` \
    `# stay ON so Flower and 'celery inspect' can still see the fleet.` \
    --without-gossip \
    --without-mingle \
    `# -Ofair hands a task to a child only when it is idle, instead of` \
    `# pre-assigning round-robin. With variable task durations that is the` \
    `# difference between an even spread and one child hoarding a backlog.` \
    -Ofair
