# syntax=docker/dockerfile:1.7
###############################################################################
# Frontend image -- multi-stage: Node builds, nginx serves.
#
# The runtime image contains only static files and nginx. No Node, no npm, no
# node_modules -- which removes hundreds of transitive packages from the
# production attack surface and cuts the image from ~1.1GB to ~50MB.
#
# BUILD CONTEXT: the repository ROOT, not `frontend/`.
#   docker build -f frontend/Dockerfile .
# The runtime stage needs `docker/nginx.conf`, which lives outside `frontend/`,
# and a Dockerfile can never COPY from above its context. The root
# `.dockerignore` keeps the context small despite the wider root.
###############################################################################

# ---------------------------------------------------------------------------
# Stage 1: dependencies
# ---------------------------------------------------------------------------
FROM node:20-alpine AS deps

WORKDIR /app

# Manifests only, so this layer stays cached until dependencies actually change.
COPY frontend/package.json frontend/package-lock.json* ./

# `npm ci` is reproducible (installs exactly the lock file) and much faster than
# `npm install`, but it *requires* a lock file. The conditional keeps the build
# working before the lock is committed -- commit it, and CI gets the fast path.
RUN --mount=type=cache,target=/root/.npm \
    if [ -f package-lock.json ]; then \
        npm ci --no-audit --no-fund; \
    else \
        echo "WARNING: no package-lock.json -- builds are not reproducible" >&2 && \
        npm install --no-audit --no-fund; \
    fi

# ---------------------------------------------------------------------------
# Stage 2: build
# ---------------------------------------------------------------------------
FROM node:20-alpine AS build

WORKDIR /app

COPY --from=deps /app/node_modules ./node_modules
COPY frontend/ ./

# Vite inlines VITE_* variables at BUILD time -- they are baked into the bundle
# and visible to anyone who loads the page. Never pass a secret this way.
# Empty by default: nginx serves the API from the same origin (see nginx.conf).
ARG VITE_API_BASE_URL=""
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
ENV NODE_ENV=production

# `npm run build` type-checks first (`tsc --noEmit`), so a type error fails the
# image build instead of shipping.
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 3: runtime
# ---------------------------------------------------------------------------
# `nginx-unprivileged` runs as UID 101 out of the box and listens on 8080. The
# stock `nginx` image starts its master process as root, which a hardened
# PodSecurityContext (`runAsNonRoot: true`) refuses to schedule.
FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

ARG GIT_SHA=unknown
ARG BUILD_DATE=unknown
ARG VERSION=1.0.0
LABEL org.opencontainers.image.title="urlshortener-frontend" \
      org.opencontainers.image.description="React dashboard for the URL shortener" \
      org.opencontainers.image.source="https://github.com/example-org/urlshortener" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.licenses="MIT"

# Root is needed only to write into /etc/nginx; we drop back to `nginx` below.
USER root

# The image's default site would otherwise shadow ours.
RUN rm -f /etc/nginx/conf.d/default.conf

COPY --chown=nginx:nginx docker/nginx.conf /etc/nginx/conf.d/default.conf
# The security headers live in their own file because nginx has no macros and
# they must be repeated in every static location -- `add_header` at server level
# is silently cancelled by any location that defines its own. See the long note
# in docker/nginx-security-headers.conf.
#
# NOT under conf.d/: everything there is auto-included into the `http` context,
# which would apply these headers globally and reintroduce the duplicate-CSP
# problem on proxied responses.
COPY --chown=nginx:nginx docker/nginx-security-headers.conf /etc/nginx/security-headers.conf
COPY --from=build --chown=nginx:nginx /app/dist /usr/share/nginx/html

USER nginx

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget --no-verbose --tries=1 --spider http://127.0.0.1:8080/healthz || exit 1

# `daemon off;` keeps nginx in the foreground so Docker can supervise it and
# deliver SIGTERM/SIGQUIT for a graceful shutdown.
CMD ["nginx", "-g", "daemon off;"]
