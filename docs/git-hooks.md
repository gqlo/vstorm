# Git hooks

This repository includes git hooks for local testing and AI-powered review. Enable them with:

```bash
git config core.hooksPath hooks
```

## Pre-commit hook

A git pre-commit hook is included in `hooks/` that automatically runs tests and linters before each commit. The hook runs only the checks relevant to the files you are committing:

| Staged files | Check |
|---|---|
| `vstorm`, `templates/*`, `cluster-tools/vm/*`, `workload/*`, `tests/*.bats` | `tests/run-bats.sh` |
| `workload-hub/*`, `cluster-tools/*` | `python3 -m unittest discover -s workload-hub/tests -v` + `-s cluster-tools/prometheus/tests -v` + `-s cluster-tools/live-migration/tests -v` |
| `workload/*/*.yaml`, `cluster-tools/prometheus/queries/*.yaml`, `cluster-tools/prometheus/tests/fixtures/*.yaml`, `.github/workflows/*.yaml` | `yamllint` on changed files |
| any staged `*.md` / `*.MD` (e.g. `docs/...`, `cluster-tools/...`) | `markdownlint-cli2` on changed files |

If any check fails, the commit is aborted. Fix the issues and commit again. In emergencies, use `git commit --no-verify` to skip the hook.

## Pre-push hook

A git pre-push hook in `hooks/` is a **blocking** gate with two guards:

1. **Direct pushes to `main` are rejected** — open a pull request instead.
2. Each pushed commit (vs `origin/main`) is reviewed via the `claude` CLI in
   headless mode, and the push is **blocked** on an important finding:

| Review | Command | Scope |
|---|---|---|
| Correctness / quality | `/code-review` | each pushed commit |
| Security | `/security-review` | `HEAD` only |

`/code-review` emits findings from a subagent (captured from the streamed
events) in a fixed `file:line — severity — …` form that the hook classifies
directly; `/security-review` is free-form, so a cheap `haiku` model decides
whether it reported anything important. A result that cannot be classified
(empty output or a timeout) **fails closed** (push blocked). A missing `claude`
or `python3` CLI is a warning, not a block. Reviewed tips are marked clean under
`.git/ai-reviewed/` so an unchanged re-push skips re-review.

### Environment overrides

| Variable | Default | Effect |
|---|---|---|
| `VSTORM_SKIP_REVIEW=1` | — | Skip the AI reviews (the `main`-branch guard still applies) |
| `CLAUDE_REVIEW_LEVEL` | `low` | Review effort passed to `/code-review` |
| `CLAUDE_REVIEW_FLAGS` | `--permission-mode bypassPermissions` | Flags for the review `claude` session |
| `CLAUDE_REVIEW_TIMEOUT` | `600` | Per-review cap in seconds (`0` disables the cap) |

After inspecting a flagged finding you can override with:

```bash
VSTORM_SKIP_REVIEW=1 git push
```
