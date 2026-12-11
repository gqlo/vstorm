#!/usr/bin/env bats
# Unit tests for hooks/pre-push's own logic: the main-branch block, the
# VSTORM_SKIP_REVIEW short-circuit, the no-commits / branch-deletion no-ops, the
# missing-tooling fallbacks, the glm-preferred/claude-fallback review-CLI default,
# base resolution, the clean-vs-blocked review verdict, and the reviewed-tip
# marker. Stubbed `claude` and `glm` on PATH record whether reviews WOULD run and
# emit a canned stream-json report, so no real /code-review or /security-review
# is ever launched and the tests never touch the network.
#
# The hook operates on the current working directory's git repo and reads pushed
# refs from stdin ("<local_ref> <local_sha> <remote_ref> <remote_sha>"), so each
# test runs it inside a throwaway repo with that line piped in.

HOOK="${BATS_TEST_DIRNAME}/../hooks/pre-push"
ZERO="0000000000000000000000000000000000000000"

setup() {
	# git injects GIT_DIR/GIT_INDEX_FILE (and friends) into hook processes. When this
	# suite runs via `bats tests/` from a pre-commit hook, those vars would otherwise
	# override the `-C "$_REPO"` below and make this test's throwaway commits land in
	# the REAL repo (absolute GIT_DIR from a linked worktree) -- corrupting the branch
	# and clobbering its index. Unset them so every git command here resolves to the
	# sandbox repo, regardless of how bats was invoked.
	unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_COMMON_DIR GIT_PREFIX GIT_OBJECT_DIRECTORY
	# A developer's shell may export CLAUDE_REVIEW_CLI; unset it so the
	# default-resolution tests (glm preferred, claude fallback) see the hook's
	# actual default instead of inheriting the environment.
	unset CLAUDE_REVIEW_CLI
	_PP_DIR=$(mktemp -d)
	_PP_STUB=$(mktemp -d)
	export CLAUDE_CALL_LOG="$_PP_DIR/claude-calls.log"
	: > "$CLAUDE_CALL_LOG"
	# Stub claude: record the invocation (so a test can assert a review would
	# run) and stand in for a real review.
	#  - the free-form classifier pass (`--model haiku`) prints a plain verdict;
	#  - a review pass (/code-review, /security-review) emits one stream-json
	#    assistant block whose text is the report. CLAUDE_STUB_VERDICT lets a
	#    test force an important finding; it defaults to a clean "(none)".
	#  - CLAUDE_STUB_CLASS overrides the classifier verdict (default CLEAN);
	#  - CLAUDE_STUB_SLEEP / CLAUDE_STUB_CLASS_SLEEP make the review / classifier
	#    call hang so a wrapping `timeout` fires (exercises the fail-closed paths).
	cat > "$_PP_STUB/claude" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "$CLAUDE_CALL_LOG"
if [[ "$*" == *"--model haiku"* ]]; then
	[[ -n "${CLAUDE_STUB_CLASS_SLEEP:-}" ]] && sleep "$CLAUDE_STUB_CLASS_SLEEP"
	printf '%s\n' "${CLAUDE_STUB_CLASS:-CLEAN}"
	exit 0
fi
[[ -n "${CLAUDE_STUB_SLEEP:-}" ]] && sleep "$CLAUDE_STUB_SLEEP"
text="${CLAUDE_STUB_VERDICT:-(none)}"
printf '{"type":"assistant","message":{"content":[{"type":"text","text":"%s"}]}}\n' "$text"
exit 0
STUB
	chmod +x "$_PP_STUB/claude"
	# The hook prefers `glm` as its review CLI: stub it with the same script so
	# the default resolution is hermetic (a host `glm` must never run here).
	cp "$_PP_STUB/claude" "$_PP_STUB/glm"

	_REPO="$_PP_DIR/repo"
	git init -q -b main "$_REPO"
	git -C "$_REPO" config user.email t@e.st
	git -C "$_REPO" config user.name test
	cd "$_REPO"
}

teardown() {
	[[ -n "${_PP_DIR:-}" ]] && rm -rf "$_PP_DIR"
	[[ -n "${_PP_STUB:-}" ]] && rm -rf "$_PP_STUB"
}

# Commit <path> with <content> and echo the resulting commit sha.
_commit() {
	local path=$1 content=$2
	mkdir -p "$_REPO/$(dirname "$path")"
	printf '%s\n' "$content" > "$_REPO/$path"
	git -C "$_REPO" add -A
	git -C "$_REPO" commit -q -m "touch $path"
	git -C "$_REPO" rev-parse HEAD
}

# Build a throwaway PATH dir holding exactly the named host commands (symlinked);
# pass `claude` or `glm` to include the stub instead of a host binary. Echoes the
# dir so a test can present a deliberately incomplete environment to the hook.
_isolated_path() {
	local d c
	d=$(mktemp -d "$_PP_DIR/bin.XXXXXX")
	for c in "$@"; do
		if [[ "$c" == "claude" || "$c" == "glm" ]]; then
			cp "$_PP_STUB/$c" "$d/$c"
		else
			ln -sf "$(command -v "$c")" "$d/$c"
		fi
	done
	printf '%s\n' "$d"
}

# ===================================================================
# PP: main-branch guard
# ===================================================================

# hooks/pre-push: a direct push to main is rejected before any review
@test "PP: a direct push to main is blocked" {
	local head
	head=$(_commit vstorm "echo hi")
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/main $head refs/heads/main $ZERO"
	[ "$status" -eq 1 ]
	[[ "$output" == *"Direct push to main is blocked"* ]]
	# The guard fires before any review, so claude is never invoked.
	[[ ! -s "$CLAUDE_CALL_LOG" ]]
}

# ===================================================================
# PP: VSTORM_SKIP_REVIEW short-circuit
# ===================================================================

# hooks/pre-push with VSTORM_SKIP_REVIEW=1 (non-main ref so the guard allows it)
@test "PP: VSTORM_SKIP_REVIEW=1 short-circuits before any review" {
	local head
	head=$(_commit vstorm "echo hi")
	run env VSTORM_SKIP_REVIEW=1 PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"VSTORM_SKIP_REVIEW=1 -- skipping AI reviews"* ]]
	[[ ! -s "$CLAUDE_CALL_LOG" ]]
}

# ===================================================================
# PP: no-op pushes
# ===================================================================

# hooks/pre-push: a branch deletion (local_sha = 000…0) reviews nothing
@test "PP: a branch deletion is a no-op" {
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $ZERO refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ ! -s "$CLAUDE_CALL_LOG" ]]
}

# ===================================================================
# PP: missing-tooling fallbacks
# ===================================================================

# hooks/pre-push: a missing claude CLI warns and allows the push (not blocked)
@test "PP: a missing claude CLI skips the review without blocking" {
	local head
	head=$(_commit vstorm "echo hi")
	# A PATH without claude: the hook must warn, not block.
	run env PATH="$(_isolated_path bash git)" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"claude CLI or python3 not found"* ]]
	[[ ! -s "$CLAUDE_CALL_LOG" ]]
}

# ===================================================================
# PP: review-CLI default resolution
# ===================================================================

# hooks/pre-push: with no CLAUDE_REVIEW_CLI, a glm binary on PATH is preferred
# (the run_review banner names the CLI that actually ran).
@test "PP: the review CLI defaults to glm when glm is installed" {
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	# Both stubs on PATH (a host glm is shadowed by the stub dir): glm must win.
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"glm /code-review"* ]]
	[[ "$output" != *"claude /code-review"* ]]
	[[ "$output" == *"Reviews clean"* ]]
}

# hooks/pre-push: glm absent -> the default falls back to claude instead of
# silently skipping the review (the gate must keep working on claude-only
# workstations).
@test "PP: the review CLI falls back to claude when glm is absent" {
	local base head bin
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	# An isolated PATH with the claude stub and deliberately no glm.
	bin=$(_isolated_path bash git python3 mktemp rm grep tail mkdir timeout claude)
	run env PATH="$bin" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"claude /code-review"* ]]
	[[ "$output" != *"glm /code-review"* ]]
	[[ "$output" == *"Reviews clean"* ]]
	grep -q -- "/code-review" "$CLAUDE_CALL_LOG"
}

# hooks/pre-push: a requested cap (CLAUDE_REVIEW_TIMEOUT>0) with no `timeout`
# utility warns and runs the reviews unbounded rather than skipping them.
@test "PP: a requested cap with no 'timeout' utility runs reviews unbounded" {
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	# A PATH with everything the review path needs -- deliberately no `timeout`.
	local bin
	bin=$(_isolated_path bash git python3 mktemp rm grep tail mkdir claude)
	run env CLAUDE_REVIEW_TIMEOUT=600 PATH="$bin" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"'timeout' not found"* ]]
	[[ "$output" == *"Reviews clean"* ]]
	grep -q -- "/code-review" "$CLAUDE_CALL_LOG"
}

# ===================================================================
# PP: review verdict
# ===================================================================

# hooks/pre-push: a clean review (no important findings) lets the push continue
# and runs both the code and security reviews. Base resolves to the root commit
# (no origin/main here), so the helpers/ change between root and head is reviewed.
@test "PP: a clean review lets the push continue" {
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"Reviews clean"* ]]
	grep -q -- "/code-review" "$CLAUDE_CALL_LOG"
	grep -q -- "/security-review" "$CLAUDE_CALL_LOG"
}

# hooks/pre-push: an important /code-review finding blocks the push
@test "PP: an important finding blocks the push" {
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	run env CLAUDE_STUB_VERDICT="vstorm:10 — important — boom" PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 1 ]
	[[ "$output" == *"Push blocked"* ]]
	grep -q -- "/code-review" "$CLAUDE_CALL_LOG"
}

# hooks/pre-push: a free-form (security) review classified as anything but an
# exact CLEAN is unclassified -> fail closed.
@test "PP: a non-CLEAN classifier verdict blocks the push" {
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	# /code-review returns a clean "(none)"; the /security-review verdict is the
	# classifier's, which here is not exactly CLEAN.
	run env CLAUDE_STUB_CLASS="unsure" PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 1 ]
	[[ "$output" == *"Push blocked"* ]]
	grep -q -- "/security-review" "$CLAUDE_CALL_LOG"
}

# hooks/pre-push: a review that exceeds the cap is treated as a finding.
@test "PP: a review timeout is treated as a finding" {
	command -v timeout >/dev/null 2>&1 || skip "timeout utility not available"
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	run env CLAUDE_REVIEW_TIMEOUT=1 CLAUDE_STUB_SLEEP=3 PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 1 ]
	[[ "$output" == *"timed out"* ]]
	[[ "$output" == *"Push blocked"* ]]
}

# hooks/pre-push: a classifier that exceeds the cap is unclassified -> fail closed.
@test "PP: a classifier timeout blocks the push" {
	command -v timeout >/dev/null 2>&1 || skip "timeout utility not available"
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	# The reviews answer promptly; only the free-form classifier hangs.
	run env CLAUDE_REVIEW_TIMEOUT=1 CLAUDE_STUB_CLASS_SLEEP=3 PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 1 ]
	[[ "$output" == *"Push blocked"* ]]
}

# ===================================================================
# PP: reviewed-tip marker
# ===================================================================

# hooks/pre-push: a tip reviewed clean once is skipped on an unchanged re-push
@test "PP: an already-reviewed tip is skipped on re-push" {
	local base head
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	# Second push of the same tip: the marker short-circuits before any review.
	: > "$CLAUDE_CALL_LOG"
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ ! -s "$CLAUDE_CALL_LOG" ]]
}

# hooks/pre-push: a tip carrying only the code-review marker (reviewed while it
# was NOT HEAD) must still take /security-review once it becomes HEAD.
@test "PP: a code-review-only cached tip still gets security review when HEAD" {
	local base head reviewed_dir
	base=$(_commit README.md "v1")
	head=$(_commit helpers/foo.sh "echo hi")
	# Seed the code-review marker but NOT the sec-<sha> marker, as if this tip were
	# reviewed earlier as a non-HEAD commit in a multi-commit push.
	reviewed_dir=$(git rev-parse --git-path ai-reviewed)
	mkdir -p "$reviewed_dir"
	: > "$reviewed_dir/$head"
	run env PATH="$_PP_STUB:$PATH" \
		bash "$HOOK" origin "file://$_REPO" <<< "refs/heads/feature $head refs/heads/feature $ZERO"
	[ "$status" -eq 0 ]
	[[ "$output" == *"Reviews clean"* ]]
	grep -q -- "/security-review" "$CLAUDE_CALL_LOG"
}
