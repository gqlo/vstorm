# CI workflow

GitHub Actions runs four independent jobs on every push and pull request to `main` (defined in `.github/workflows/test.yaml`):

| Job | Tool | What it checks |
|---|---|---|
| `test` | `bats` | Runs all unit tests (`bats tests/`) |
| `test-python` | `unittest` | Python tests in `cluster-tools/*/tests/` + `workload-hub/tests/` (needs `pip install -r cluster-tools/prometheus/tests/requirements.txt`) |
| `lint-yaml` | `yamllint` | Lints plain YAML (`workload/`, `cluster-tools/prometheus/queries/`, `cluster-tools/prometheus/tests/fixtures/`, `.github/workflows/`) |
| `lint-markdown` | `markdownlint-cli2` | Lints all Markdown files (`**/*.md`) |

All four jobs run in parallel on `ubuntu-latest`. The same checks are also enforced locally by the pre-commit hook (Python tests when `cluster-tools/` or `workload-hub/` paths are staged).

## Conventions

- Keep jobs **independent** and one tool per job for clear failure reporting; never add dependencies between lint jobs.
- Add a new linter (e.g. shellcheck) as a **new job**, not inline in an existing one.
- Adding YAML outside the lint-yaml globs → update yamllint in `.github/workflows/test.yaml`, `hooks/pre-commit`, and `run-all-tests.sh`.
- Adding Python test deps → `cluster-tools/prometheus/tests/requirements.txt`.
- Adding dashboard JS helpers → `workload-hub/webui/dashboard-lib.js`, covered by `workload-hub/tests/test_dashboard_lib.js`.
