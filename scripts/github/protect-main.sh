#!/usr/bin/env bash
# =============================================================================
# Make the CI checks enforcing instead of advisory.
#
#   ./scripts/github/protect-main.sh [owner/repo]
#
# WHY THIS EXISTS AS A SCRIPT
# ---------------------------
# Branch protection is the one part of this pipeline that cannot live in the
# repository. It is account configuration, not code -- so it is invisible in
# review, it does not survive a fork, and there is nothing in a clone that tells
# you whether it is switched on. Until it is, a green CI badge means "the tests
# ran", never "the tests must pass": anyone can push a red commit straight to
# main and nothing objects. That is exactly what happened here -- a failing
# backend build sat on main across three commits while work continued.
#
# THE PLAN RESTRICTION
# --------------------
# On a PRIVATE repository, both the classic branch-protection API and the newer
# rulesets API require GitHub Pro, Team or Enterprise. On the free plan both
# return:
#
#   403  Upgrade to GitHub Pro or make this repository public to enable this
#        feature.
#
# There is no free-plan workaround that actually enforces anything server-side.
# A pre-push hook is not one: hooks run on the machine doing the pushing, are
# not distributed with the repository, and are bypassed by --no-verify or by
# anyone pushing from a different clone or the web UI.
#
# So the honest options are exactly three:
#   1. Upgrade the account to GitHub Pro.
#   2. Make the repository public.
#   3. Accept that CI is advisory and that main can carry a red build.
#
# This script applies the protection the moment (1) or (2) is true, and tells
# you plainly when neither is.
# =============================================================================

set -euo pipefail

readonly RED=$'\033[0;31m' GREEN=$'\033[0;32m' YELLOW=$'\033[0;33m' BOLD=$'\033[1m' RESET=$'\033[0m'

info() { printf '%s\n' "  $*"; }
ok() { printf '%s\n' "  ${GREEN}PASS${RESET}  $*"; }
warn() { printf '%s\n' "  ${YELLOW}WARN${RESET}  $*"; }
die() {
    printf '%s\n' "  ${RED}FAIL${RESET}  $*" >&2
    exit 1
}

# The checks that must pass before main can move.
#
# These are job NAMES as they appear in the Checks UI, not job ids. Two rules
# apply and both are easy to get wrong:
#
#   * The name must be unique across all workflows. Both CI pipelines here name
#     a job "Build & scan the image", so requiring that context is ambiguous --
#     it is not used below for exactly that reason.
#
#   * The workflow producing it must run on EVERY pull request. A path-filtered
#     workflow reports nothing at all rather than "skipped", and a required
#     check that never arrives blocks the pull request permanently. The `paths:`
#     filters were removed from both CI workflows for this reason.
readonly REQUIRED_CHECKS=(
    "CI summary"           # backend: aggregates lint, types, tests, security
    "Backend test results" # backend: the test job's own verdict
    "Build & bundle budget" # frontend: depends on lint/format/types and tests
)

REPO="${1:-}"
if [[ -z "$REPO" ]]; then
    REPO="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)"
fi
[[ -n "$REPO" ]] || die "could not determine the repository; pass it as owner/repo"

printf '\n%s\n' "${BOLD}Protecting main on ${REPO}${RESET}"
printf '%s\n\n' "-------------------------------------------------------------"

visibility="$(gh repo view "$REPO" --json visibility --jq .visibility)"
info "visibility: ${visibility}"
info "required checks:"
for check in "${REQUIRED_CHECKS[@]}"; do info "    - ${check}"; done
printf '\n'

# -----------------------------------------------------------------------------
# Build the payloads
# -----------------------------------------------------------------------------
checks_json="$(printf '%s\n' "${REQUIRED_CHECKS[@]}" | python3 -c '
import json, sys
print(json.dumps([{"context": line.rstrip("\n")} for line in sys.stdin if line.strip()]))
')"

classic_payload="$(python3 -c '
import json, sys
checks = json.loads(sys.argv[1])
print(json.dumps({
    "required_status_checks": {"strict": True, "checks": checks},
    # true, deliberately. With enforce_admins false the rule is a suggestion for
    # the only person likely to bypass it.
    "enforce_admins": True,
    # Zero approvals: this still forces the pull-request flow (and therefore the
    # checks) without making a solo maintainer unable to merge their own work.
    "required_pull_request_reviews": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews": True,
    },
    "restrictions": None,
    "required_linear_history": True,
    "allow_force_pushes": False,
    "allow_deletions": False,
    "required_conversation_resolution": True,
}))' "$checks_json")"

ruleset_payload="$(python3 -c '
import json, sys
checks = json.loads(sys.argv[1])
print(json.dumps({
    "name": "main-protection",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
    "rules": [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "required_status_checks", "parameters": {
            "strict_required_status_checks_policy": True,
            "required_status_checks": checks,
        }},
    ],
}))' "$checks_json")"

# -----------------------------------------------------------------------------
# Apply — classic first, rulesets as a fallback
# -----------------------------------------------------------------------------
attempt() {
    local description="$1" method="$2" endpoint="$3" payload="$4" output
    info "trying ${description}..."
    if output="$(printf '%s' "$payload" | gh api -X "$method" "$endpoint" --input - 2>&1)"; then
        ok "${description} applied"
        return 0
    fi
    printf '%s' "$output" | grep -q "Upgrade to GitHub Pro" && return 2
    warn "${description} failed:"
    printf '%s\n' "$output" | head -5 | sed 's/^/        /'
    return 1
}

set +e
attempt "classic branch protection" PUT "repos/${REPO}/branches/main/protection" "$classic_payload"
classic_status=$?
set -e

if [[ $classic_status -eq 0 ]]; then
    printf '\n'
    gh api "repos/${REPO}/branches/main/protection" --jq \
        '"  strict: \(.required_status_checks.strict)   admins included: \(.enforce_admins.enabled)   checks: \(.required_status_checks.checks | map(.context) | join(", "))"'
    printf '\n%s\n\n' "  ${GREEN}main is protected. A red build can no longer reach it.${RESET}"
    exit 0
fi

set +e
attempt "repository ruleset" POST "repos/${REPO}/rulesets" "$ruleset_payload"
ruleset_status=$?
set -e

if [[ $ruleset_status -eq 0 ]]; then
    printf '\n%s\n\n' "  ${GREEN}main is protected by a ruleset.${RESET}"
    exit 0
fi

# -----------------------------------------------------------------------------
# Neither worked
# -----------------------------------------------------------------------------
if [[ $classic_status -eq 2 || $ruleset_status -eq 2 ]]; then
    cat <<EOF

  ${YELLOW}${BOLD}Blocked by the account plan, not by anything in this repository.${RESET}

  Both APIs returned:

      403  Upgrade to GitHub Pro or make this repository public
           to enable this feature.

  ${BOLD}${REPO}${RESET} is ${visibility}, and branch protection on private
  repositories requires GitHub Pro, Team or Enterprise.

  Until one of these is true, CI is ADVISORY: it runs, it reports, and
  nothing stops a red commit from landing on main.

    1. Upgrade to GitHub Pro          then re-run this script, unchanged
    2. Make the repository public     then re-run this script, unchanged
    3. Do neither                     and treat the badge as information

  There is no fourth option that enforces anything. A pre-push hook lives
  on one machine, is not distributed with the repository, and loses to
  --no-verify.

EOF
    exit 3
fi

die "protection could not be applied — see the errors above"
