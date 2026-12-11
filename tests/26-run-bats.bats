#!/usr/bin/env bats
# Unit tests for tests/run-bats.sh: parallel vs serial bats invocation.
# A stub `bats` (and `parallel`) on PATH records the arguments it receives.

RUNNER="${BATS_TEST_DIRNAME}/run-bats.sh"

setup() {
	_STUB=$(mktemp -d)
	printf '#!/bin/bash\necho "bats $*"\n' >"$_STUB/bats"
	chmod +x "$_STUB/bats"
}

teardown() {
	rm -rf "$_STUB"
}

@test "run-bats: parallel available uses --jobs and per-file serial" {
	printf '#!/bin/bash\n' >"$_STUB/parallel"; chmod +x "$_STUB/parallel"
	PATH="$_STUB:$PATH" BATS_JOBS=4 run "$RUNNER"
	[[ "$status" -eq 0 ]]
	[[ "$output" == "bats --jobs 4 --no-parallelize-within-files tests/" ]]
}

@test "run-bats: BATS_JOBS=1 runs serial even with parallel installed" {
	printf '#!/bin/bash\n' >"$_STUB/parallel"; chmod +x "$_STUB/parallel"
	PATH="$_STUB:$PATH" BATS_JOBS=1 run "$RUNNER"
	[[ "$output" == "bats tests/" ]]
}

@test "run-bats: extra args are passed through before tests/" {
	printf '#!/bin/bash\n' >"$_STUB/parallel"; chmod +x "$_STUB/parallel"
	PATH="$_STUB:$PATH" BATS_JOBS=2 run "$RUNNER" --filter "QS:"
	[[ "$output" == "bats --jobs 2 --no-parallelize-within-files --filter QS: tests/" ]]
}
