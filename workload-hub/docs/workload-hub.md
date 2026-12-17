# workload-hub — result collector + dashboard

Ingests guest and vstorm JSON (`POST /v1/results`), indexes it in SQLite, and serves
the browser dashboard. The **dashboard UI** is a real-time browser interface for browsing workload results,
VM timelines, and batch metrics — no manual log collection needed. VMs POST results to the collector at
boot and after workloads finish; view them live.

Design notes:
[`docs/workload-result-sync-and-dashboard.md`](../../docs/workload-result-sync-and-dashboard.md).

## End-to-end workflow

**Example: HammerDB TPROC-C batch**

![vstorm workflow diagram](../../docs/vstorm-workflow.png)

The diagram shows:
- **Host steps** 1–3: cluster validation, namespace/disk/snapshot creation, VMs and cloud-init setup
- **Guest steps** 4–7: boot, disk mount, synchronized wait (with `VSTORM_SYNC_START`), and benchmark execution
- **Result flow**: manifests, heartbeats, and results POSTed to workload-hub (SQLite + JSON)
- **Dashboard**: displays NOPM, TPM, latency, status, and timings

## Component reference

| Path | Role |
|------|------|
| [`server.py`](../server.py) | HTTP server (ingest API + static UI + CORS) |
| [`run-dashboard.sh`](../utils/run-dashboard.sh) | Serve **UI only** (point API at local or remote collector) |
| [`run-server.sh`](../utils/run-server.sh) | Wrapper: env → `server.py` (used by systemd) |
| [`restart-service.sh`](../utils/restart-service.sh) | After `git pull`: sync unit if needed, `daemon-reload`, restart, healthz |
| [`auto-update.sh`](../utils/auto-update.sh) | Fetch `main`; if HEAD moved, ff-only pull + `restart-service.sh` |
| [`workload-hub.service`](../utils/workload-hub.service) | systemd unit |
| [`workload-hub-auto-update.service`](../utils/workload-hub-auto-update.service) / [`.timer`](../utils/workload-hub-auto-update.timer) | Optional: run `auto-update.sh` every minute |
| [`workload-hub.env.example`](../utils/workload-hub.env.example) | Env file template |
| [`webui/`](../webui/) | Dashboard assets (`index.html`, `app.js`, `dashboard-lib.js`, `style.css`) |
| [`post_sample_data.py`](../utils/post_sample_data.py) | Optional dummy data for UI demos |
| [`collect_batch_timestamps.py`](../utils/collect_batch_timestamps.py) | Used by vstorm for DV/PVC timestamps |

Default listen: `0.0.0.0:8080`. Binding there exposes plain HTTP ingest/control
APIs — use only on trusted or lab networks, or set a bearer `TOKEN`.

## Architecture

### Big picture

```text
┌─────────────────┐     POST /v1/results      ┌──────────────────────────────┐
│  vstorm (host)  │ ─────────────────────────►│  server.py  (collector API)   │
│  + guest agents │     GET  /v1/policy        │  ThreadingHTTPServer         │
└─────────────────┘ ◄─────────────────────────│                              │
                                              │  ┌─────────┐  ┌───────────┐  │
┌─────────────────┐     GET /v1/batches…      │  │index.db │  │ results/  │  │
│  Browser UI     │ ─────────────────────────►│  │ SQLite  │  │ *.json    │  │
│  webui/*.js     │     (+ CORS if cross-origin)│  └─────────┘  └───────────┘  │
└─────────────────┘                           └──────────────────────────────┘
        ▲                                              ▲
        │ same process OR                              │ DATA_DIR
        │ run-dashboard.sh :5500                       │
```

Two deployment shapes:

| Mode | Who serves the UI | Who serves `/v1/*` | Typical use |
|------|-------------------|--------------------|-------------|
| **Combined** | `server.py` (`:8080/`) | same process | Lab host; open `http://<lab>:8080/` |
| **Split** | `run-dashboard.sh` (`:5500`) | remote `server.py` | Laptop UI → lab API |

### Component catalog

| Layer | Component | Responsibility |
|-------|-----------|----------------|
| Ingest clients | `vstorm`, guest workloads | `POST /v1/results` (manifest / result / heartbeat / error); guests poll `GET /v1/policy` |
| HTTP API | `server.py` → `Store` | Auth (optional Bearer), CORS, CRUD over batches/VMs/results |
| Persistence | SQLite `index.db` | Queryable index: batches, results metadata, VM policies, VM list index |
| Persistence | `results/<batch_id>/*.json` | Source-of-truth payloads (full manifest, per-guest JSON) |
| Dashboard | `webui/app.js` | Hash router (`#/runs`, `#/runs/<id>`, …); `fetch` to API base |
| Dashboard | `webui/dashboard-lib.js` | Pure helpers (formatters, paging math, CSV) |
| Process mgmt | systemd + `run-server.sh` | Long-running collector on the lab |

### How the dashboard talks to the backend

The UI **never opens SQLite**. It only calls HTTP JSON APIs.

1. **API base** — header field **API**, stored in `localStorage` key
   `workload-result-api-base`.
   - **Never configured** (`null`): defaults to the PerfScale lab collector
     `http://n42-h01-b02-mx750c.rdu3.labs.perfscale.redhat.com:8080`.
   - **Empty string** (clear + Apply): same-origin relative URLs (combined mode).
   - **Override**: type a URL and Apply, or open `?api=http://host:8080` once.
2. **Requests** — `fetch(apiBase + path)` with optional
   `Authorization: Bearer <token>` from `localStorage` key `workload-result-token`.
3. **CORS** — when the UI origin differs from the API (split mode), `server.py`
   answers `OPTIONS` preflights and sets `Access-Control-Allow-Origin` for the
   requesting origin.
4. **Routes → APIs** (representative):

| UI route | Primary API calls |
|----------|-------------------|
| `#/runs` | `GET /v1/batches?…` (list metadata only; no full manifests) |
| `#/runs/<batch>` | `GET /v1/batches/<id>?view=summary` then paginated `GET /v1/batches/<id>/vms?limit=&offset=` |
| `#/runs/<batch>/vms/<vm>` | `GET /v1/batches/<id>/vms/<vm>` |
| `#/runs/<batch>/timestamps` | `GET /v1/batches/<id>` (full detail) / related timestamp helpers |
| `#/timestamps` | `GET /v1/timestamps?…` |

Batch list and the VM table are designed to avoid loading multi-thousand-VM
manifest JSON on every page view (see [Data model](#data-model-sqlite--json-files)).

### Data model (SQLite + JSON files)

**Database:** SQLite 3 via Python `sqlite3` (stdlib). File:

`$DATA_DIR/index.db`

**On-disk payloads:**

```text
$DATA_DIR/
  index.db                 # SQLite index
  results/
    <batch_id>/
      manifest.json        # vstorm run inventory (may be large)
      result-*.json        # guest fio/etc. results
      heartbeat-*.json
      error-*.json
```

| SQLite table | Purpose |
|--------------|---------|
| `batches` | One row per batch: sizes, times, label/notes/archived, `batch_result_id`, **list metadata** (`api_server`, `namespaces_json`, `summary_json`) |
| `results` | Indexed fields from every stored JSON (type, VM, cycle, IOPS, boot time, `file_path`, …) |
| `vm_policies` | Per-VM run mode / remaining / agent_state / vmi_phase (dashboard + guest poll) |
| `batch_vms` | Per-VM inventory + DV/PVC timing columns for **paginated** list views |

Ingest flow:

1. Write JSON under `results/<batch_id>/`.
2. Insert/update `results` (+ `batches` / `batch_vms` / `summary_json` for manifests).
3. Dashboard reads via `/v1/*` only.

`summary_json` holds a **small** copy of the manifest (cluster, cmdline, guest env,
counts) without per-VM maps. Full maps stay in `manifest.json` for payload
inspection and full `GET /v1/batches/<id>` (timestamps / “View manifest”).

### API surface (catalog)

| Method | Path | Role |
|--------|------|------|
| `GET` | `/healthz` | Liveness (no auth) |
| `POST` | `/v1/results` | Ingest one JSON record |
| `GET` | `/v1/batches` | Filtered batch list + facets |
| `GET` | `/v1/batches/<id>?view=summary\|full` | Batch detail (`summary` = light; default `full`) |
| `GET` | `/v1/batches/<id>/vms?limit=&offset=&sort=&order=` | Paginated VM rows; `sort=job_stop&order=desc` (used by the run page) lists the latest job stop first. Pass the returned `snapshot` back as `snapshot=` so later pages ignore results received since |
| `GET` | `/v1/batches/<id>/vms/<vm>` | One VM + cycles |
| `GET`/`PUT` | `/v1/batches/<id>/vms/<vm>/policy` | Per-VM policy |
| `PUT` | `/v1/batches/<id>/policy` | Fan-out policy |
| `GET` | `/v1/policy?batch_id=&vm_name=` | Guest poll helper |
| `GET` | `/v1/timestamps` | Cross-batch timing rows |
| `GET` | `/v1/batches/<id>/results[…]` | Result listing / single payload |
| `DELETE` | `/v1/batches/<id>/results/<result_id>` | Delete one job/error result (+ payload file) |
| `DELETE` | `/v1/batches/<id>/vms/<vm_name>` | Delete one VM (its results, payload files, policy and table row); it stays hidden until new cycle data arrives |
| `PATCH`/`DELETE` | `/v1/batches/<id>` | Notes/label/archive / delete batch |

Optional auth: `--token` / `TOKEN=` → Bearer required on `/v1/*` (not `/healthz`).

## Prerequisites

- Python 3 (stdlib only; no pip packages required for `server.py`)
- A writable data directory for SQLite + JSON payloads
- From a vstorm git checkout (this directory’s repo root)

## Quick start (foreground)

From the **vstorm repo root**:

```bash
python3 workload-hub/server.py \
  --listen 0.0.0.0:8080 \
  --data-dir workload-hub/workload-result-data
```

| URL | Purpose |
|-----|---------|
| `http://<host>:8080/` | Dashboard |
| `http://<host>:8080/v1/results` | Ingest (`POST`) |
| `http://<host>:8080/healthz` | Liveness (no auth) |

## Standalone dashboard (UI only)

Run the static UI on your laptop and point it at a local or remote collector API
(CORS is enabled on `server.py`):

```bash
# Terminal A — collector on the lab (or locally) with data
python3 workload-hub/server.py \
  --listen 0.0.0.0:8080 \
  --data-dir workload-hub/workload-result-data

# Terminal B — UI only on the laptop
./workload-hub/utils/run-dashboard.sh
# → http://127.0.0.1:5500/
```

In the header **API** field (defaults to
`http://n42-h01-b02-mx750c.rdu3.labs.perfscale.redhat.com:8080`), change the
collector URL and click **Apply**, or open
`http://127.0.0.1:5500/?api=http://127.0.0.1:8080` for a local collector.
Clear the field and Apply for same-origin (only useful when the UI is served by
`server.py` itself).

Optional auth:

```bash
python3 workload-hub/server.py \
  --listen 0.0.0.0:8080 \
  --data-dir workload-hub/workload-result-data \
  --token SECRET
```

Use the same secret as `RESULT_SERVER_TOKEN` in `vstorm --env` and as the
dashboard Bearer token.

Or via the wrapper (defaults `DATA_DIR` to `…/workload-hub/workload-result-data`):

```bash
export VSTORM_HOME=/path/to/vstorm
export LISTEN=0.0.0.0:8080
# export TOKEN=SECRET
./workload-hub/utils/run-server.sh
```

## Migrating from the old `data-collector` layout

Earlier releases lived under `monitoring/data-collector/` with different service,
env, and data-dir names. If you ran the collector before this rename, do a
one-time migration **after pulling** — otherwise the dashboard comes up against an
empty store.

**Data directory.** `git pull` moves tracked files but leaves the gitignored data
behind, so your SQLite index + JSON payloads stay at the old path. Move them to
the new location before the first restart (or point `DATA_DIR` / `--data-dir` at
the old path):

```bash
# systemd / run-server.sh default (was monitoring/data-collector/workload-result-data)
mv monitoring/data-collector/workload-result-data \
   workload-hub/workload-result-data

# repo-root foreground default (python3 workload-hub/server.py with no --data-dir)
mv ./data-collector-data ./workload-hub-data
```

**systemd unit + env file.** The unit was renamed
`vstorm-data-collector.service` → `workload-hub.service` and the env file
`/etc/vstorm/data-collector.env` → `/etc/vstorm/workload-hub.env`
(`restart-service.sh` now expects the new names):

```bash
sudo systemctl disable --now vstorm-data-collector.service
sudo rm -f /etc/systemd/system/vstorm-data-collector.service
sudo mv /etc/vstorm/data-collector.env /etc/vstorm/workload-hub.env
# Update DATA_DIR inside it if it referenced monitoring/data-collector/…
sudo cp workload-hub/utils/workload-hub.service \
   /etc/systemd/system/workload-hub.service
sudo systemctl daemon-reload
sudo systemctl enable --now workload-hub.service
```

## Install as a systemd service

Commands below assume you are in the **vstorm repo root** on the host that will
run the collector (for example the PerfScale lab machine that vstorm’s default
`RESULT_SERVER_URL` points at).

### 1. Create env file

```bash
sudo mkdir -p /etc/vstorm
sudo cp workload-hub/utils/workload-hub.env.example \
  /etc/vstorm/workload-hub.env
sudo edit /etc/vstorm/workload-hub.env
```

Set at least:

| Variable | Meaning | Example |
|----------|---------|---------|
| `VSTORM_HOME` | Absolute path to this git checkout (**required**) | `/root/workload-collector/vstorm` |
| `PYTHON` | Interpreter for `server.py` (**≥ 3.7**) | `/usr/bin/python3.11` |
| `LISTEN` | Bind `HOST:PORT` | `0.0.0.0:8080` |
| `DATA_DIR` | SQLite + JSON under this directory | `$VSTORM_HOME/workload-hub/workload-result-data` |
| `TOKEN` | Optional bearer token (empty = no auth) | leave blank or a secret |

On RHEL 8 lab hosts, `/usr/bin/python3` is often 3.6 and will fail with
`future feature annotations is not defined`. Set `PYTHON=/usr/bin/python3.11`
(or another ≥ 3.7 binary).

`DATA_DIR` stays inside the checkout’s `workload-hub/` tree (gitignored
as `workload-result-data/`). If unset, `run-server.sh` uses that path by default.

`EnvironmentFile=/etc/vstorm/workload-hub.env` is required by the unit; the
service will not start without that file.

### 2. Install and enable the unit

```bash
sudo cp workload-hub/utils/workload-hub.service \
  /etc/systemd/system/workload-hub.service
sudo systemctl daemon-reload
sudo systemctl enable --now workload-hub.service
```

### 3. Verify

```bash
systemctl status workload-hub.service
journalctl -u workload-hub.service -e
curl -sS http://127.0.0.1:8080/healthz
```

Expected health response includes a JSON body with `"ok": true` (or similar).
Open `http://<host>:8080/` for the dashboard.

### 4. Run as a non-root user (optional)

```bash
sudo chown -R otus:otus /root/workload-collector/vstorm/workload-hub/workload-result-data
# (use your real DATA_DIR path)

sudo systemctl edit workload-hub
```

Drop-in example:

```ini
[Service]
User=otus
Group=otus
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl restart workload-hub.service
```

### 5. Update after a git pull

The unit runs `server.py` and `run-server.sh` from `VSTORM_HOME`. Python code is
loaded at process start, so restart after updating the checkout:

```bash
# From the vstorm repo root (or any cwd):
./workload-hub/utils/restart-service.sh
```

That script:

1. Copies `workload-hub.service` into `/etc/systemd/system/` when it
   differs from the checkout, then `daemon-reload`
2. `systemctl restart workload-hub.service`
3. Probes `/healthz` with short retries (skip with `--no-health`; skip unit
   sync with `--no-sync-unit`). Override wait with `HEALTH_ATTEMPTS` /
   `HEALTH_INTERVAL_SEC` if needed.

Static dashboard JS/CSS is read from disk per request; a browser refresh is
enough for UI-only changes, but restarting still refreshes `server.py`.

Manual equivalent:

```bash
sudo systemctl restart workload-hub.service
```

### 5b. Auto-update from `main` (optional)

On a deploy host that should stay on `origin/main`, poll every minute and
restart only when the checkout actually moves:

```bash
# One-shot check (no restart if already up to date):
./workload-hub/utils/auto-update.sh
./workload-hub/utils/auto-update.sh --dry-run   # fetch + compare only
```

`auto-update.sh` refuses to run if the working tree is dirty or HEAD is not on
`main` (override with `BRANCH=` / `REMOTE=`). It uses `VSTORM_HOME` when set,
otherwise the repo root derived from the script path.

Enable the timer (reuses `/etc/vstorm/workload-hub.env` for `VSTORM_HOME`):

```bash
sudo cp workload-hub/utils/workload-hub-auto-update.service \
        workload-hub/utils/workload-hub-auto-update.timer \
        /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now workload-hub-auto-update.timer
systemctl list-timers workload-hub-auto-update.timer
```

Any new commit on `main` that lands in this repo will bounce `workload-hub`
(not only workload-hub-path changes). Prefer a clean deploy checkout owned by
the same user the oneshot runs as (the unit defaults to root).

### 6. Stop / disable

```bash
sudo systemctl stop workload-hub.service
sudo systemctl disable workload-hub.service

# If auto-update was enabled:
sudo systemctl disable --now workload-hub-auto-update.timer
```

## Wire vstorm to this collector

vstorm defaults `RESULT_SERVER_URL` to the lab collector ingest URL when unset.
Override or clear as needed:

```bash
# Override
vstorm --vms=5 --env RESULT_SERVER_URL=http://<this-host>:8080/v1/results

# Disable POSTs
vstorm --vms=5 --env RESULT_SERVER_URL=
```

With a token:

```bash
vstorm --vms=5 \
  --env RESULT_SERVER_URL=http://<this-host>:8080/v1/results \
  --env RESULT_SERVER_TOKEN=SECRET
```

## Seed dummy data (optional)

With the server running:

```bash
python3 workload-hub/utils/post_sample_data.py \
  --url http://127.0.0.1:8080/v1/results
# add --token SECRET if required
```

## Troubleshooting

| Symptom | Check |
|---------|--------|
| `bad-setting` / `WorkingDirectory= path is not absolute` | Re-copy the unit from the checkout (older units used `${VSTORM_HOME}` in `WorkingDirectory=`, which systemd rejects), then `daemon-reload` |
| `future feature annotations is not defined` / Python too old | Set `PYTHON=/usr/bin/python3.11` (or ≥ 3.7) in `/etc/vstorm/workload-hub.env`, then restart |
| `status=203/EXEC` or missing script | `VSTORM_HOME` in `/etc/vstorm/workload-hub.env` points at the real checkout; `run-server.sh` is executable |
| Permission denied on data dir | `chown` `DATA_DIR` to the service `User=` |
| Port already in use | Change `LISTEN` or stop the other process on that port |
| Guests / vstorm cannot POST | Firewall / security groups; URL must be reachable from guests and the create host |
| `401 Unauthorized` | `TOKEN` set on the server but client missing `RESULT_SERVER_TOKEN` / Bearer header |
| Empty dashboard | Confirm POSTs with `journalctl -u workload-hub` and files under `DATA_DIR/results/` |
