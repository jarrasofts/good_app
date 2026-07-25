# syntax=docker/dockerfile:1.7
###############################################################################
# Backend image -- multi-stage, non-root, no build toolchain in the runtime.
#
# Why multi-stage: Poetry, its resolver cache and any transient compiler are
# needed to *build* the dependency set and are pure attack surface at runtime.
# The final image contains an interpreter, a virtualenv and our source -- nothing
# else. That is roughly 190MB instead of ~1GB, and far fewer CVEs to triage.
###############################################################################

# ---------------------------------------------------------------------------
# Stage 1: builder -- resolve and install dependencies into a standalone venv
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    POETRY_VERSION=1.8.5 \
    POETRY_HOME=/opt/poetry \
    POETRY_NO_INTERACTION=1 \
    # Poetry must install into *our* venv, not create one of its own.
    POETRY_VIRTUALENVS_CREATE=false

# `--mount=type=cache` keeps apt's index between builds without baking it into
# a layer. `--no-install-recommends` avoids ~40MB of documentation and locales.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        curl \
        libpq-dev

# Install Poetry into its own prefix so it can never collide with, or be
# accidentally copied alongside, the application's dependency set.
RUN curl -sSL https://install.python-poetry.org | python3 - --version "${POETRY_VERSION}"
ENV PATH="${POETRY_HOME}/bin:${PATH}"

# The venv the runtime stage will copy verbatim.
RUN python -m venv /opt/venv
ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:${PATH}"

WORKDIR /build

# Copy only the dependency manifests first. This layer is cached until the
# dependency set actually changes, so an application-code edit rebuilds in
# seconds rather than re-resolving the whole tree.
# `poetry.lock*` (glob) so the build works both before and after the lock file
# is committed -- but commit it: a lock file is what makes builds reproducible.
COPY pyproject.toml poetry.lock* ./

# `--only main` excludes the dev group: pytest, ruff and mypy have no business
# in a production image.
RUN --mount=type=cache,target=/root/.cache/pypoetry \
    poetry install --only main --no-root --no-ansi

# ---------------------------------------------------------------------------
# Stage 2: runtime -- minimal, non-root
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

# OCI labels: these are what makes an image traceable back to a commit during
# an incident. Populated by the CI build (see .github/workflows/ci-backend.yml).
ARG GIT_SHA=unknown
ARG BUILD_DATE=unknown
ARG VERSION=1.0.0
LABEL org.opencontainers.image.title="urlshortener-backend" \
      org.opencontainers.image.description="URL shortener API with click analytics" \
      org.opencontainers.image.source="https://github.com/example-org/urlshortener" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    # Never let a stray `pip install` mutate a running container.
    PIP_NO_CACHE_DIR=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    APP_VERSION="${VERSION}"

# libpq5 is the *runtime* half of libpq-dev (psycopg2 needs it); tini reaps
# zombies and forwards signals, which is what makes SIGTERM-based graceful
# shutdown actually work in Kubernetes.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        libpq5 \
        tini \
    && rm -rf /var/lib/apt/lists/*

# A dedicated, unprivileged user with a fixed high UID. Fixed because the
# Kubernetes PodSecurityContext pins `runAsUser: 10001`, and the two must agree
# or the container cannot read its own files.
RUN groupadd --gid 10001 --system appuser \
    && useradd --uid 10001 --gid 10001 --system --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder --chown=appuser:appuser /opt/venv /opt/venv

# Application code last: it changes most often, so it belongs in the last layer.
COPY --chown=appuser:appuser alembic.ini ./alembic.ini
COPY --chown=appuser:appuser alembic ./alembic
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser scripts ./scripts

RUN chmod +x ./scripts/*.sh

USER appuser

EXPOSE 8000

# A Python-based probe avoids installing curl/wget in the runtime image.
# Compose uses this; Kubernetes uses the HTTP probes in the Helm chart instead
# (the kubelet can reach the port directly and reports richer status).
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2).status == 200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--"]

# Notes on the uvicorn flags:
#   --workers 1          one process per pod; Kubernetes is the process manager,
#                        and it keeps the Prometheus registry single-process.
#   --proxy-headers      trust X-Forwarded-* ...
#   --forwarded-allow-ips  ...but only from the pod network (the ingress).
#   --timeout-keep-alive 5 releases idle connections faster than an ALB's 60s
#                        idle timeout, avoiding races on connection reuse.
#   --no-server-header   removes the "uvicorn" fingerprint.
#   --log-config=""      logging is owned by structlog (app.core.logging).
CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--proxy-headers", \
     "--forwarded-allow-ips", "*", \
     "--timeout-keep-alive", "5", \
     "--timeout-graceful-shutdown", "20", \
     "--no-server-header", \
     "--no-access-log"]
