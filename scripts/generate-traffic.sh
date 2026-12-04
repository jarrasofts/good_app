#!/usr/bin/env bash
# =============================================================================
# Generate enough traffic to make the dashboards worth looking at.
#
#   ./scripts/generate-traffic.sh [base-url] [seconds]
#
# This is NOT a load test. scripts/load-test.js is the load test: it ramps to
# 400 virtual users over five minutes and judges the result against the SLOs in
# docs/ADR.md. Pointing that at a laptop tells you about the laptop.
#
# The purpose here is narrower and more common: you have just started the stack,
# every Grafana panel is empty, and you want to see the cache hit ratio move.
# It creates a handful of links, redirects through them repeatedly so most reads
# are cache hits, requests a few codes that do not exist so the negative cache
# fills too, and queries the analytics endpoint.
#
# Depends on nothing but curl. That is the entire point -- k6 is a separate
# install, and the first thing anyone wants after `make up-obs` should not be a
# second download.
# =============================================================================

set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://localhost:8080}}"
DURATION="${2:-${DURATION:-30}}"
ADMIN_API_KEY="${ADMIN_API_KEY:-local-dev-admin-key-change-me}"

readonly GREEN=$'\033[0;32m' DIM=$'\033[2m' RESET=$'\033[0m'

printf '\n  Generating traffic against %s for %ss\n' "$BASE_URL" "$DURATION"
printf '  %s(this is not a load test -- see scripts/load-test.js for that)%s\n\n' "$DIM" "$RESET"

# -----------------------------------------------------------------------------
# Wait for the stack to be ready
#
# This script is the first thing the local runbook tells you to run after
# starting the stack, which means it frequently runs while the API container is
# still coming up. Failing immediately with "is the stack up?" when the answer
# is "not quite, yet" sends people debugging a problem that fixes itself.
# -----------------------------------------------------------------------------
for attempt in $(seq 1 30); do
    if curl -sf -o /dev/null --max-time 3 "${BASE_URL}/health" 2>/dev/null; then
        break
    fi
    if [[ $attempt -eq 30 ]]; then
        echo "  ${BASE_URL}/health did not respond after 60s. Is the stack up?" >&2
        exit 1
    fi
    [[ $attempt -eq 1 ]] && printf '  waiting for %s to come up' "$BASE_URL"
    printf '.'
    sleep 2
done
[[ ${attempt:-1} -gt 1 ]] && printf ' ready\n\n'

# -----------------------------------------------------------------------------
# Create a few links to redirect through
# -----------------------------------------------------------------------------
codes=()
for i in $(seq 1 5); do
    code="$(
        curl -s -X POST "${BASE_URL}/api/links" \
            -H 'content-type: application/json' \
            -d "{\"long_url\":\"https://example.com/traffic-${i}\"}" |
            python -c "import json,sys; print(json.load(sys.stdin).get('short_code',''))" 2>/dev/null || true
    )"
    [[ -n "$code" ]] && codes+=("$code")
done

if [[ ${#codes[@]} -eq 0 ]]; then
    # /health answered, so the stack is up -- which makes the write rate limit
    # the overwhelmingly likely cause. Saying "is the stack up?" here would send
    # you looking in the wrong place.
    echo "  Health checks pass but no link could be created." >&2
    echo "  The write rate limit is probably still tripped from earlier traffic;" >&2
    echo "  it is a 60s window, so wait a minute and run this again." >&2
    exit 1
fi
printf '  created %d links: %s\n\n' "${#codes[@]}" "${codes[*]}"

# -----------------------------------------------------------------------------
# Drive traffic
# -----------------------------------------------------------------------------
redirects=0
misses=0
creates=0
analytics=0
deadline=$((SECONDS + DURATION))

while [[ $SECONDS -lt $deadline ]]; do
    # Redirects dominate, which is the real shape of a link shortener's traffic
    # and what makes the cache hit ratio meaningful.
    for code in "${codes[@]}"; do
        curl -s -o /dev/null "${BASE_URL}/${code}" && redirects=$((redirects + 1))
    done

    # A few unknown codes, so the negative cache is exercised too.
    curl -s -o /dev/null "${BASE_URL}/nope$((RANDOM % 50))" && misses=$((misses + 1))

    # The occasional write, so create latency has something in it.
    if [[ $((redirects % 20)) -lt 5 ]]; then
        curl -s -o /dev/null -X POST "${BASE_URL}/api/links" \
            -H 'content-type: application/json' \
            -d "{\"long_url\":\"https://example.com/extra-${SECONDS}-${RANDOM}\"}" &&
            creates=$((creates + 1))
    fi

    # And the aggregate query, which is served from its own short-lived cache.
    if [[ $((redirects % 25)) -lt 5 ]]; then
        curl -s -o /dev/null -H "X-API-Key: ${ADMIN_API_KEY}" \
            "${BASE_URL}/api/analytics" && analytics=$((analytics + 1))
    fi

    printf '\r  redirects %-6d misses %-5d creates %-4d analytics %-4d' \
        "$redirects" "$misses" "$creates" "$analytics"
done

printf '\n\n  %sDone.%s Now look at:\n' "$GREEN" "$RESET"
printf '    Grafana     http://localhost:3000   (admin/admin)\n'
printf '    Prometheus  http://localhost:9090\n'
printf '    Jaeger      http://localhost:16686\n'
printf '    Flower      http://localhost:5555\n\n'
