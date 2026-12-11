#!/bin/bash
# Run the Bats suite, parallelised across test files when possible.
#
# Uses `bats --jobs N` (needs GNU parallel or rush) and keeps tests inside each
# file serial, because files share setup_file mocks. Falls back to plain serial
# `bats tests/` when neither tool is installed or BATS_JOBS=1.
#   BATS_JOBS=<n>   override the job count (default: nproc)
# Extra arguments are passed through to bats (e.g. --filter "QS:").

set -eu

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

jobs="${BATS_JOBS:-$(nproc 2>/dev/null || echo 1)}"

if (( jobs > 1 )) && [[ -n "$(type -t parallel)" || -n "$(type -t rush)" ]]; then
	exec bats --jobs "$jobs" --no-parallelize-within-files "$@" tests/
fi
exec bats "$@" tests/
