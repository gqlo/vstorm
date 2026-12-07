#!/bin/bash
# Poll origin/main (or BRANCH); if HEAD moved, ff-only pull and restart
# workload-hub via restart-service.sh.
#
# Usage (from anywhere):
#   ./workload-hub/utils/auto-update.sh
#   ./workload-hub/utils/auto-update.sh --dry-run
#   BRANCH=main REMOTE=origin ./workload-hub/utils/auto-update.sh
#
# Intended for a deploy checkout on BRANCH with a clean tree. Needs network
# for git fetch, and the same sudo/systemctl rights as restart-service.sh
# when an update is applied. Pair with workload-hub-auto-update.{service,timer}.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="${VSTORM_HOME:-$(cd "${HERE}/../.." && pwd)}"
REMOTE="${REMOTE:-origin}"
BRANCH="${BRANCH:-main}"
DRY_RUN=0

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help)
            sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $arg (try --help)" >&2
            exit 2
            ;;
    esac
done

if [[ ! -d "${REPO}/.git" ]]; then
    echo "Not a git checkout: ${REPO} (set VSTORM_HOME)" >&2
    exit 1
fi

cd "$REPO"

echo "Checking ${REMOTE}/${BRANCH} in ${REPO}…"
git fetch "$REMOTE" "$BRANCH"

LOCAL="$(git rev-parse HEAD)"
REMOTE_SHA="$(git rev-parse "${REMOTE}/${BRANCH}")"

if [[ "$LOCAL" == "$REMOTE_SHA" ]]; then
    echo "Up to date (${LOCAL})."
    exit 0
fi

echo "Update available: ${LOCAL} -> ${REMOTE_SHA}"

if (( DRY_RUN )); then
    echo "Dry run: skipping pull and restart."
    exit 0
fi

current_branch="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$current_branch" != "$BRANCH" ]]; then
    echo "Checkout is on '${current_branch}', expected '${BRANCH}' — refusing auto-update." >&2
    exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
    echo "Working tree is dirty — refusing auto-update." >&2
    git status --short >&2
    exit 1
fi

echo "Fast-forwarding ${BRANCH}…"
git pull --ff-only "$REMOTE" "$BRANCH"

echo "Restarting workload-hub…"
"${HERE}/restart-service.sh"
