#!/usr/bin/env python3
"""Workload result collector: ingest guest/vstorm JSON, SQLite index, dashboard.

Usage:
  python3 workload-hub/server.py --listen 0.0.0.0:8080 --data-dir ./workload-hub-data
  python3 workload-hub/server.py --listen 127.0.0.1:8080 --data-dir ./data --token SECRET
"""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import re
import shutil
import sqlite3
import statistics
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

SCHEMA_VERSION = 1
HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "webui"
# Large /vms pages can OOM or reset the collector (empirically stable up to ~500).
VM_LIST_PAGE_MAX = 500
# Upper bound on results returned by a single bulk NDJSON export.
RESULTS_EXPORT_MAX = 50000


class ExportTooLarge(Exception):
    """A bulk export would exceed RESULTS_EXPORT_MAX matching records."""


class ExportPayloadMissing(Exception):
    """A matching result's stored payload file could not be loaded."""


def _is_manifest(record_type: str) -> bool:
    """Host run inventory (manifest) or legacy record_type=batch."""
    return record_type in ("manifest", "batch")


def _is_result(record_type: str) -> bool:
    """Completed workload invocation (result) or legacy record_type=cycle."""
    return record_type in ("result", "cycle")


def _is_error(record_type: str) -> bool:
    """Guest incident (error) or legacy record_type=event."""
    return record_type in ("error", "event")


def _is_heartbeat(record_type: str) -> bool:
    """Agent heartbeat or legacy record_type=status."""
    return record_type in ("heartbeat", "status")


def _normalize_record_type(record_type: str) -> str:
    return {
        "batch": "manifest",
        "cycle": "result",
        "event": "error",
        "status": "heartbeat",
    }.get(record_type, record_type)


def _day_bounds_utc(day: str) -> tuple[int, int]:
    """Return [start, end) unix bounds for a YYYY-MM-DD calendar day in UTC."""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = start.timestamp() + 86400
    return int(start.timestamp()), int(end)


def _payload_namespaces(bp: dict[str, Any] | None) -> list[str]:
    if not bp or not isinstance(bp.get("namespaces"), list):
        return []
    return [str(x) for x in bp["namespaces"] if x is not None and str(x).strip()]


def _merge_bound(pick: Any, old: float | None, new: float | None) -> float | None:
    """Combine a stored and incoming batch time bound, ignoring ``None`` on either side."""
    vals = [v for v in (old, new) if v is not None]
    return pick(vals) if vals else None


def _merge_basename_subtotals(
    existing_json: str | None,
    basename: Any,
    total_vms: Any,
    namespaces: list[str],
) -> tuple[str | None, int | None, list[str], str]:
    """Fold one manifest's (basename, total_vms, namespaces) into the batch's
    running per-basename subtotals.

    A batch_id reused across vstorm runs with different --basename values
    accumulates VM counts / namespaces across basenames instead of the latest
    manifest clobbering the others. Re-posting the same basename (progress ->
    final) only overwrites that basename's own subtotal.
    """
    subtotals: dict[str, dict[str, Any]] = {}
    if existing_json:
        try:
            parsed = json.loads(existing_json)
            if isinstance(parsed, dict):
                subtotals = parsed
        except json.JSONDecodeError:
            subtotals = {}
    key = str(basename) if basename else ""
    subtotals[key] = {
        "total_vms": int(total_vms) if total_vms is not None else None,
        "namespaces": namespaces,
    }
    merged_basename = ", ".join(sorted(k for k in subtotals if k)) or (key or None)
    vms_values = [
        int(v["total_vms"]) for v in subtotals.values() if v.get("total_vms") is not None
    ]
    merged_total_vms = sum(vms_values) if vms_values else None
    merged_namespaces = sorted(
        {ns for v in subtotals.values() for ns in (v.get("namespaces") or [])}
    )
    return merged_basename, merged_total_vms, merged_namespaces, json.dumps(subtotals)


def _payload_run_meta_json(bp: dict[str, Any] | None) -> str | None:
    """Per-run vstorm settings of a manifest (what differs between vstorm runs
    that reuse a batch_id), as a JSON object string; None when it has none."""
    if not bp:
        return None
    meta: dict[str, Any] = {}
    cmdline = bp.get("cmdline")
    if isinstance(cmdline, list) and cmdline:
        meta["cmdline"] = [str(a) for a in cmdline]
    for key in ("storage_class", "volume_mode"):
        if bp.get(key):
            meta[key] = str(bp[key])
    if isinstance(bp.get("guest_env"), dict) and bp["guest_env"]:
        meta["guest_env"] = bp["guest_env"]
    return json.dumps(meta) if meta else None


def _payload_api_server(bp: dict[str, Any] | None) -> str | None:
    if not bp:
        return None
    cluster = bp.get("cluster")
    if not isinstance(cluster, dict):
        return None
    raw = cluster.get("api_server")
    if raw is None:
        return None
    s = str(raw).strip()
    return s or None


# Large per-VM maps / inventory lists — kept on disk in manifest.json, not in list/summary APIs.
_HEAVY_MANIFEST_KEYS = frozenset(
    {
        "vms",
        "dv_created",
        "pvc_created",
        "snapshots",
        "vm_dv_created",
        "vm_dv_ready",
        "vm_pvc_created",
        "vm_pvc_bound",
        "vm_dv_bound",
        "vm_data_dv_created",
        "vm_data_dv_ready",
        "vm_data_pvc_created",
        "vm_data_pvc_bound",
        "vm_data_dv_bound",
        "vm_ssh_ready",
    }
)


def _manifest_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Small manifest subset for batch detail header (no per-VM maps)."""
    summary = {k: v for k, v in payload.items() if k not in _HEAVY_MANIFEST_KEYS}
    if "dv_count" not in summary and isinstance(payload.get("dv_created"), list):
        summary["dv_count"] = len(payload["dv_created"])
    if "pvc_count" not in summary and isinstance(payload.get("pvc_created"), list):
        summary["pvc_count"] = len(payload["pvc_created"])
    if "snapshot_count" not in summary and isinstance(payload.get("snapshots"), list):
        summary["snapshot_count"] = len(payload["snapshots"])
    return summary


def _unix_map_from_payload(payload: dict[str, Any] | None, key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    if not payload or not isinstance(payload.get(key), dict):
        return out
    for map_key, val in payload[key].items():
        parsed = _coerce_unix(val)
        if parsed is not None:
            out[str(map_key)] = parsed
    return out


def percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def _coerce_unix(val: Any) -> int | None:
    """Parse a payload timestamp to unix seconds (int, digit string, or ISO-8601)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
            return int(s)
        # ISO-8601: …Z or …±HH:MM (and bare datetime treated as UTC if no offset)
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return None


def _payload_unix(payload: dict[str, Any], *keys: str) -> int | None:
    """First parseable timestamp among keys (ISO preferred for new payloads; unix legacy)."""
    for key in keys:
        parsed = _coerce_unix(payload.get(key))
        if parsed is not None:
            return parsed
    return None


def _filename_timestamp(payload: dict[str, Any], reported_at_unix: int) -> str:
    """Filesystem-safe UTC ISO for result filenames (colons → dashes).

    Prefer payload reported_at ISO text when present; else format from unix.
    Example: 2026-07-22T05-52-03Z
    """
    raw = payload.get("reported_at")
    if isinstance(raw, str):
        s = raw.strip()
        if s and _coerce_unix(s) is not None and not (
            s.isdigit() or (s.startswith("-") and s[1:].isdigit())
        ):
            s = s.replace("+00:00", "Z")
            return _safe_name(s.replace(":", "-"))
    dt = datetime.fromtimestamp(reported_at_unix, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H-%M-%SZ")


def extract_fio_metrics(payload: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """Return (iops, bw_bytes, lat_ns) from nested fio JSON when present."""
    fio = payload.get("fio_group_reporting")
    if not isinstance(fio, dict):
        return None, None, None
    jobs = fio.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        return None, None, None
    job = jobs[0]
    if not isinstance(job, dict):
        return None, None, None

    iops = 0.0
    bw = 0.0
    lat_samples: list[float] = []
    for side in ("read", "write", "trim"):
        block = job.get(side)
        if not isinstance(block, dict):
            continue
        if "iops" in block:
            try:
                iops += float(block["iops"])
            except (TypeError, ValueError):
                pass
        if "bw_bytes" in block:
            try:
                bw += float(block["bw_bytes"])
            except (TypeError, ValueError):
                pass
        elif "bw" in block:
            # fio sometimes reports KiB/s as bw
            try:
                bw += float(block["bw"]) * 1024.0
            except (TypeError, ValueError):
                pass
        lat = block.get("lat_ns") or block.get("clat_ns")
        if isinstance(lat, dict) and "mean" in lat:
            try:
                lat_samples.append(float(lat["mean"]))
            except (TypeError, ValueError):
                pass

    lat_ns = statistics.mean(lat_samples) if lat_samples else None
    return (iops if iops else None), (bw if bw else None), lat_ns


def _fio_metric_bag(payload: dict[str, Any]) -> dict[str, float]:
    """fio metrics as a named bag: iops, bw_bytes, lat_ns (omit missing)."""
    iops, bw, lat = extract_fio_metrics(payload)
    bag: dict[str, float] = {}
    for name, val in (("iops", iops), ("bw_bytes", bw), ("lat_ns", lat)):
        if val is not None and math.isfinite(val):
            bag[name] = val
    return bag


# Per-transaction latency metrics, named e.g. neword_p95_ms.
HAMMERDB_LATENCY_METRICS = tuple(
    f"{txn}_{stat}_ms"
    for txn in ("neword", "payment", "delivery", "slev", "ostat")
    for stat in ("p50", "p95", "p99")
)


def _hammerdb_metric_bag(payload: dict[str, Any]) -> dict[str, float]:
    """HammerDB TPROC-C metrics: tpm, nopm, transaction latency (omit missing)."""
    bag: dict[str, float] = {}
    values = {"tpm": payload.get("tpm"), "nopm": payload.get("nopm")}
    for name in HAMMERDB_LATENCY_METRICS:
        txn, stat, _ = name.split("_")
        try:
            values[name] = dict(payload["hammerdb_report"]["latency"][txn.upper()]).get(f"{stat}_ms")
        except (KeyError, TypeError, ValueError):
            pass
    for key, val in values.items():
        if val is None:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num):
            bag[key] = num
    return bag


# Per-workload metric model. Each spec declares the ordered metric names the
# workload produces, the extractor that pulls them from a result payload, and
# the payload key carrying its process return code. Unknown workloads ingest
# with an empty metric bag (no extractor registered).
WORKLOAD_SPECS: dict[str, dict[str, Any]] = {
    "fio": {
        "metrics": ("iops", "bw_bytes", "lat_ns"),
        "extract": _fio_metric_bag,
        "rc_key": "fio_rc",
    },
    "hammerdb": {
        "metrics": ("tpm", "nopm", *HAMMERDB_LATENCY_METRICS),
        "extract": _hammerdb_metric_bag,
        "rc_key": "hdb_rc",
    },
}


def metric_names_for(workload_kind: str | None) -> tuple[str, ...]:
    """Ordered metric names a workload produces; empty for unknown workloads."""
    spec = WORKLOAD_SPECS.get(workload_kind or "")
    return tuple(spec["metrics"]) if spec else ()


def extract_metrics(workload_kind: str | None, payload: dict[str, Any]) -> dict[str, float]:
    """Return the named metric bag for a result payload (empty if unknown)."""
    spec = WORKLOAD_SPECS.get(workload_kind or "")
    if not spec:
        return {}
    bag = spec["extract"](payload)
    return bag if isinstance(bag, dict) else {}


def extract_rc(workload_kind: str | None, payload: dict[str, Any]) -> int | None:
    """Return the generic process return code for a result payload.

    Prefers the generic `rc`, then the workload's own rc key (e.g. fio_rc,
    hdb_rc), so new workloads only need to set `rc`.
    """
    keys: list[str] = ["rc"]
    spec = WORKLOAD_SPECS.get(workload_kind or "")
    if spec and spec.get("rc_key"):
        keys.append(str(spec["rc_key"]))
    keys.append("fio_rc")  # legacy fallback
    for key in keys:
        val = payload.get(key)
        if val is None:
            continue
        try:
            return int(val)
        except (TypeError, ValueError):
            pass
    return None


def aggregate_metric_bags(
    bags: list[dict[str, float]],
) -> dict[str, dict[str, float | None]]:
    """Aggregate a list of metric bags into per-metric {avg, p50, p99}.

    Metric names are discovered from the bags themselves, so this works for any
    workload. Missing values are skipped per metric (a bag need not carry every
    name). Metrics with no numeric samples are omitted entirely.
    """
    names: list[str] = []
    for bag in bags:
        for name in bag:
            if name not in names:
                names.append(name)
    out: dict[str, dict[str, float | None]] = {}
    for name in names:
        vals = sorted(
            float(bag[name])
            for bag in bags
            if isinstance(bag.get(name), (int, float))
            and math.isfinite(bag[name])
        )
        if not vals:
            continue
        out[name] = {
            "avg": statistics.mean(vals),
            "p50": percentile(vals, 50),
            "p99": percentile(vals, 99),
        }
    return out


def workload_fingerprint(payload: dict[str, Any]) -> str | None:
    wl = payload.get("workload")
    if isinstance(wl, dict) and wl:
        parts = [
            str(wl.get("WORKLOAD_TYPE") or wl.get("FIO_RW") or ""),
            str(wl.get("FIO_SIZE") or ""),
            str(wl.get("FIO_BS") or ""),
        ]
        fp = "/".join(p for p in parts if p)
        return fp or None
    if payload.get("cloudinit"):
        return str(payload["cloudinit"])
    return None


def payload_db_engine(payload: dict[str, Any]) -> str | None:
    """Database engine a HammerDB payload ran against (pg, mssql, ...)."""
    wl = payload.get("workload")
    name = str(wl.get("HDB_DB") or "") if isinstance(wl, dict) else ""
    name = name.strip().lower()
    return name if name.isascii() and name.isalnum() else None


def type_label(workload_kind: str | None, db_engine: str | None) -> str | None:
    """Displayed Type: the workload kind, plus "-<db>" when the engine is known."""
    return f"{workload_kind}-{db_engine}" if db_engine else workload_kind


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.results_dir = data_dir / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "index.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS batches (
                    batch_id TEXT PRIMARY KEY,
                    basename TEXT,
                    total_vms INTEGER,
                    total_namespaces INTEGER,
                    started_at INTEGER,
                    stopped_at INTEGER,
                    cloudinit TEXT,
                    cores INTEGER,
                    memory TEXT,
                    label TEXT,
                    notes TEXT,
                    archived INTEGER NOT NULL DEFAULT 0,
                    batch_result_id TEXT,
                    api_server TEXT,
                    namespaces_json TEXT,
                    summary_json TEXT,
                    updated_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS results (
                    result_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    source TEXT,
                    workload_kind TEXT,
                    record_type TEXT,
                    hostname TEXT,
                    vm_name TEXT,
                    cycle INTEGER,
                    started_at INTEGER,
                    stopped_at INTEGER,
                    reported_at INTEGER,
                    boot_timestamp_unix INTEGER,
                    cpu_count INTEGER,
                    mem_total_kb INTEGER,
                    os_release TEXT,
                    kernel_version TEXT,
                    db_engine TEXT,
                    fio_rc INTEGER,
                    status TEXT,
                    error_message TEXT,
                    iops REAL,
                    bw_bytes REAL,
                    lat_ns REAL,
                    rc INTEGER,
                    metrics_json TEXT,
                    fingerprint TEXT,
                    file_path TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_results_batch ON results(batch_id);
                CREATE INDEX IF NOT EXISTS idx_results_vm ON results(batch_id, vm_name);
                CREATE INDEX IF NOT EXISTS idx_results_kind ON results(workload_kind);
                CREATE INDEX IF NOT EXISTS idx_results_type ON results(record_type);

                CREATE TABLE IF NOT EXISTS vm_policies (
                    batch_id TEXT NOT NULL,
                    vm_name TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'idle',
                    remaining INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER,
                    PRIMARY KEY (batch_id, vm_name)
                );

                CREATE TABLE IF NOT EXISTS batch_vms (
                    batch_id TEXT NOT NULL,
                    vm_name TEXT NOT NULL,
                    namespace TEXT,
                    dv_created_at INTEGER,
                    dv_ready_at INTEGER,
                    pvc_created_at INTEGER,
                    pvc_bound_at INTEGER,
                    data_dv_created_at INTEGER,
                    data_dv_ready_at INTEGER,
                    data_pvc_created_at INTEGER,
                    data_pvc_bound_at INTEGER,
                    ssh_ready_at INTEGER,
                    run_meta_json TEXT,
                    PRIMARY KEY (batch_id, vm_name)
                );
                CREATE INDEX IF NOT EXISTS idx_batch_vms_batch ON batch_vms(batch_id, vm_name);

                CREATE TABLE IF NOT EXISTS deleted_vms (
                    batch_id TEXT NOT NULL,
                    vm_name TEXT NOT NULL,
                    PRIMARY KEY (batch_id, vm_name)
                );
                """
            )
            self._conn.commit()
            self._ensure_columns()

    def _ensure_columns(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(results)")}
        batch_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(batches)")}
        for col in ("gate_start_at", "gate_first_ready_at"):
            if col not in batch_cols:
                self._conn.execute(f"ALTER TABLE batches ADD COLUMN {col} INTEGER")
        if "status" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN status TEXT")
        if "error_message" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN error_message TEXT")
        if "source" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN source TEXT")
        if "rc" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN rc INTEGER")
            # Backfill generic rc from the legacy fio_rc column where present.
            if "fio_rc" in cols:
                self._conn.execute(
                    "UPDATE results SET rc = fio_rc WHERE rc IS NULL AND fio_rc IS NOT NULL"
                )
        if "metrics_json" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN metrics_json TEXT")
            self._backfill_results_metrics_json()
        if "os_release" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN os_release TEXT")
        if "kernel_version" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN kernel_version TEXT")
        if "db_engine" not in cols:
            self._conn.execute("ALTER TABLE results ADD COLUMN db_engine TEXT")
        vm_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(batch_vms)")}
        if "run_meta_json" not in vm_cols:
            if "cmdline_json" in vm_cols:
                # Same column, widened from the cmdline alone to all per-run settings.
                self._conn.execute(
                    "ALTER TABLE batch_vms RENAME COLUMN cmdline_json TO run_meta_json"
                )
            else:
                self._conn.execute("ALTER TABLE batch_vms ADD COLUMN run_meta_json TEXT")
        batch_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(batches)")}
        # List-view metadata (avoid loading full manifest JSON on GET /v1/batches).
        if "api_server" not in batch_cols:
            self._conn.execute("ALTER TABLE batches ADD COLUMN api_server TEXT")
        if "namespaces_json" not in batch_cols:
            self._conn.execute("ALTER TABLE batches ADD COLUMN namespaces_json TEXT")
        if "summary_json" not in batch_cols:
            self._conn.execute("ALTER TABLE batches ADD COLUMN summary_json TEXT")
        if "basenames_json" not in batch_cols:
            # Per-basename {total_vms, namespaces} subtotals, so a batch_id reused
            # across runs with different --basename values (vstorm) accumulates
            # VM counts / namespaces instead of the latest manifest clobbering them.
            self._conn.execute("ALTER TABLE batches ADD COLUMN basenames_json TEXT")
        list_stat_cols = {
            "cycle_count": "INTEGER",
            "event_count": "INTEGER",
            "error_count": "INTEGER",
            "vms_reporting": "INTEGER",
            "iops_avg": "REAL",
            "iops_p50": "REAL",
            "iops_p99": "REAL",
            "bw_avg": "REAL",
            "bw_p50": "REAL",
            "bw_p99": "REAL",
            "batch_metrics_json": "TEXT",
            "fingerprint": "TEXT",
            "first_cycle_at": "INTEGER",
            "last_cycle_at": "INTEGER",
            "vm_summary_json": "TEXT",
            "list_sort_at": "INTEGER",
        }
        added_list_stats = False
        for col, col_type in list_stat_cols.items():
            if col not in batch_cols:
                self._conn.execute(f"ALTER TABLE batches ADD COLUMN {col} {col_type}")
                added_list_stats = True
        if added_list_stats or self._conn.execute(
            "SELECT 1 FROM batches WHERE list_sort_at IS NULL LIMIT 1"
        ).fetchone():
            self._backfill_batch_list_stats_columns()
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_batches_list ON batches(archived, list_sort_at)"
        )
        pol_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(vm_policies)")}
        if "last_poll_at" not in pol_cols:
            self._conn.execute("ALTER TABLE vm_policies ADD COLUMN last_poll_at INTEGER")
        if "agent_state" not in pol_cols:
            self._conn.execute("ALTER TABLE vm_policies ADD COLUMN agent_state TEXT")
        if "last_status_at" not in pol_cols:
            self._conn.execute("ALTER TABLE vm_policies ADD COLUMN last_status_at INTEGER")
        if "vmi_phase" not in pol_cols:
            self._conn.execute("ALTER TABLE vm_policies ADD COLUMN vmi_phase TEXT")
        self._conn.commit()
        # One-time (user_version 0 -> 1): recompute error_count for every batch
        # under the current predicate. The list-stats backfill above only touches
        # rows with list_sort_at IS NULL, so batches whose columns were populated
        # before standalone error/event records counted toward error_count keep a
        # stale (under-counted) value. Refresh them once; the version gate then
        # skips this on every later startup.
        if int(self._conn.execute("PRAGMA user_version").fetchone()[0]) < 1:
            self._recount_all_error_counts()
            self._conn.execute("PRAGMA user_version = 1")
            self._conn.commit()
        # One-time (user_version 1 -> 2): tag VMs with their manifest's run settings.
        # Tracked apart from the column's existence so a startup interrupted after
        # the ALTER retries the backfill; it only fills VMs still untagged.
        if int(self._conn.execute("PRAGMA user_version").fetchone()[0]) < 2:
            self._backfill_vm_run_meta()
            self._conn.execute("PRAGMA user_version = 2")
            self._conn.commit()
        # One-time (user_version 2 -> 3): read db_engine from stored payloads.
        # Version-gated so an interrupted startup retries it.
        if int(self._conn.execute("PRAGMA user_version").fetchone()[0]) < 3:
            self._backfill_results_db_engine()
            self._conn.execute("PRAGMA user_version = 3")
        policy_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(vm_policies)")}
        if "run_started_at" not in policy_cols:
            self._conn.execute("ALTER TABLE vm_policies ADD COLUMN run_started_at INTEGER")
        if "start_gate" not in policy_cols:
            self._conn.execute("ALTER TABLE vm_policies ADD COLUMN start_gate TEXT")
            self._conn.commit()

    def _backfill_vm_run_meta(self) -> None:
        """Tag each batch's VMs with the run settings of its surviving manifest.

        Only the latest manifest per batch is kept, so VMs created by earlier
        vstorm runs of a reused batch_id keep no settings (not recoverable).
        """
        for brow in self._conn.execute(
            "SELECT batch_id, batch_result_id FROM batches WHERE batch_result_id IS NOT NULL"
        ).fetchall():
            bp = self._load_result_payload(brow["batch_result_id"])
            run_meta = _payload_run_meta_json(bp)
            if not run_meta or not isinstance(bp.get("vms"), list):
                continue
            names = [str(e).partition("/")[2] or str(e) for e in bp["vms"]]
            self._conn.executemany(
                "UPDATE batch_vms SET run_meta_json = ?"
                " WHERE batch_id = ? AND vm_name = ? AND run_meta_json IS NULL",
                [(run_meta, brow["batch_id"], n) for n in names],
            )

    def _backfill_results_metrics_json(self) -> None:
        """Populate metrics_json for pre-existing rows from the legacy fio columns.

        Older rows only carry iops/bw_bytes/lat_ns. Rebuild the named metric bag
        from them so generic aggregation sees historical fio results too.
        """
        rows = self._conn.execute(
            """
            SELECT result_id, iops, bw_bytes, lat_ns FROM results
            WHERE metrics_json IS NULL
              AND (iops IS NOT NULL OR bw_bytes IS NOT NULL OR lat_ns IS NOT NULL)
            """
        ).fetchall()
        for row in rows:
            bag: dict[str, float] = {}
            for name in ("iops", "bw_bytes", "lat_ns"):
                if row[name] is not None:
                    bag[name] = float(row[name])
            self._conn.execute(
                "UPDATE results SET metrics_json = ? WHERE result_id = ?",
                (json.dumps(bag, sort_keys=True), row["result_id"]),
            )

    def _backfill_results_db_engine(self) -> None:
        """Read the database engine of pre-existing HammerDB rows from their payloads."""
        rows = self._conn.execute(
            "SELECT result_id, file_path FROM results WHERE workload_kind = 'hammerdb'"
        ).fetchall()
        for row in rows:
            try:
                raw = (self.data_dir / row["file_path"]).read_text(encoding="utf-8")
                payload = json.loads(raw)
            except (OSError, ValueError):
                continue
            engine = payload_db_engine(payload) if isinstance(payload, dict) else None
            if engine:
                self._conn.execute(
                    "UPDATE results SET db_engine = ? WHERE result_id = ?",
                    (engine, row["result_id"]),
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("schema_version") not in (None, SCHEMA_VERSION, 1):
            raise ValueError(f"unsupported schema_version: {payload.get('schema_version')}")

        batch_id = payload.get("batch_id")
        if not batch_id or not isinstance(batch_id, str):
            raise ValueError("batch_id is required")

        # record_type is the primary discriminator.
        # Legacy aliases: batch→manifest, cycle→result, event→error, status→heartbeat.
        legacy_kind = payload.get("workload_kind")
        record_type = str(payload.get("record_type") or "")
        if not record_type:
            if legacy_kind == "vstorm" or payload.get("source") == "vstorm":
                record_type = "manifest"
            else:
                record_type = "result"
        record_type = _normalize_record_type(record_type)
        # Persist normalized type on the stored payload
        payload = {**payload, "record_type": record_type}

        source = payload.get("source")
        if not source:
            source = "vstorm" if _is_manifest(record_type) else "guest"
        source = str(source)

        # workload_kind is guest-workload only (fio, stress-ng, …); omit on manifest.
        if _is_manifest(record_type):
            workload_kind = None if legacy_kind in (None, "vstorm") else str(legacy_kind)
        else:
            workload_kind = str(legacy_kind or "unknown")

        now = int(time.time())
        # Prefer ISO strings (…Z / offset); accept legacy *_unix ints.
        reported_at = _payload_unix(payload, "reported_at", "reported_at_unix") or now
        started_at = _payload_unix(payload, "fio_start", "hdb_start", "started_at", "fio_start_unix")
        stopped_at = _payload_unix(payload, "fio_stop", "hdb_stop", "stopped_at", "fio_stop_unix")
        boot_ts = _payload_unix(payload, "boot_timestamp", "boot_timestamp_unix")

        result_id = str(uuid.uuid4())
        batch_dir = self.results_dir / _safe_name(batch_id)
        batch_dir.mkdir(parents=True, exist_ok=True)

        ts_name = _filename_timestamp(payload, reported_at)

        if _is_manifest(record_type):
            rel_name = "manifest.json"
            file_path = batch_dir / rel_name
            # Drop legacy filename if present
            legacy_batch = batch_dir / "batch.json"
            if legacy_batch.exists() and legacy_batch != file_path:
                try:
                    legacy_batch.unlink()
                except OSError:
                    pass
        elif _is_error(record_type):
            vm = _safe_name(str(payload.get("vm_name") or payload.get("hostname") or "unknown"))
            cycle = payload.get("cycle")
            cycle_s = str(int(cycle)) if cycle is not None else "na"
            status_s = _safe_name(str(payload.get("status") or "error"))
            rel_name = f"error-{vm}-{cycle_s}-{status_s}-{ts_name}-{result_id[:8]}.json"
            file_path = batch_dir / rel_name
        elif _is_heartbeat(record_type):
            vm = _safe_name(str(payload.get("vm_name") or payload.get("hostname") or "unknown"))
            rel_name = f"heartbeat-{vm}-{ts_name}-{result_id[:8]}.json"
            file_path = batch_dir / rel_name
        else:
            # result (legacy: cycle)
            vm = _safe_name(str(payload.get("vm_name") or payload.get("hostname") or "unknown"))
            cycle = payload.get("cycle")
            cycle_s = str(int(cycle)) if cycle is not None else "na"
            rel_name = f"result-{vm}-{cycle_s}-{ts_name}-{result_id[:8]}.json"
            file_path = batch_dir / rel_name

        file_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        rel_path = str(file_path.relative_to(self.data_dir))

        iops, bw_bytes, lat_ns = extract_fio_metrics(payload)
        metrics = extract_metrics(workload_kind, payload)
        metrics_json = json.dumps(metrics, sort_keys=True) if metrics else None
        rc = extract_rc(workload_kind, payload)
        fingerprint = workload_fingerprint(payload)
        vm_name = payload.get("vm_name") or payload.get("hostname")
        hostname = payload.get("hostname")
        status = payload.get("status") or payload.get("agent_state") or (
            "ok" if rc in (0, None) else "error"
        )
        error_message = payload.get("error_message")

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO results (
                    result_id, batch_id, source, workload_kind, record_type, hostname, vm_name,
                    cycle, started_at, stopped_at, reported_at, boot_timestamp_unix,
                    cpu_count, mem_total_kb, os_release, kernel_version,
                    fio_rc, status, error_message, iops, bw_bytes, lat_ns,
                    rc, metrics_json, fingerprint, file_path, created_at, db_engine
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result_id,
                    batch_id,
                    source,
                    workload_kind,
                    record_type,
                    hostname,
                    vm_name,
                    int(payload["cycle"]) if payload.get("cycle") is not None else None,
                    started_at,
                    stopped_at,
                    reported_at,
                    boot_ts,
                    int(payload["cpu_count"]) if payload.get("cpu_count") is not None else None,
                    int(payload["mem_total_kb"])
                    if payload.get("mem_total_kb") is not None
                    else None,
                    payload.get("os_release"),
                    payload.get("kernel_version"),
                    int(payload["fio_rc"]) if payload.get("fio_rc") is not None else None,
                    status,
                    error_message,
                    iops,
                    bw_bytes,
                    lat_ns,
                    rc,
                    metrics_json,
                    fingerprint,
                    rel_path,
                    now,
                    payload_db_engine(payload) if workload_kind == "hammerdb" else None,
                ),
            )

            if _is_manifest(record_type):
                # Replace previous manifest result link if any
                old = self._conn.execute(
                    """
                    SELECT batch_result_id, basenames_json, started_at, stopped_at
                    FROM batches WHERE batch_id = ?
                    """,
                    (batch_id,),
                ).fetchone()
                if old and old["batch_result_id"]:
                    self._conn.execute(
                        """
                        DELETE FROM results
                        WHERE result_id = ? AND record_type IN ('manifest', 'batch')
                        """,
                        (old["batch_result_id"],),
                    )
                namespaces = _payload_namespaces(payload)
                api_server = _payload_api_server(payload)
                summary = _manifest_summary(payload)
                merged_basename, merged_total_vms, merged_namespaces, basenames_json = (
                    _merge_basename_subtotals(
                        old["basenames_json"] if old else None,
                        payload.get("basename"),
                        payload.get("total_vms"),
                        namespaces,
                    )
                )
                merged_total_namespaces = (
                    len(merged_namespaces) if merged_namespaces else payload.get("total_namespaces")
                )
                # Span the whole batch (all basenames), not just the latest manifest.
                merged_started_at = _merge_bound(
                    min, old["started_at"] if old else None, started_at
                )
                merged_stopped_at = _merge_bound(
                    max, old["stopped_at"] if old else None, stopped_at
                )
                self._conn.execute(
                    """
                    INSERT INTO batches (
                        batch_id, basename, total_vms, total_namespaces, started_at, stopped_at,
                        cloudinit, cores, memory, batch_result_id, api_server, namespaces_json,
                        summary_json, basenames_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET
                        basename=excluded.basename,
                        total_vms=excluded.total_vms,
                        total_namespaces=excluded.total_namespaces,
                        started_at=excluded.started_at,
                        stopped_at=excluded.stopped_at,
                        cloudinit=excluded.cloudinit,
                        cores=excluded.cores,
                        memory=excluded.memory,
                        batch_result_id=excluded.batch_result_id,
                        api_server=excluded.api_server,
                        namespaces_json=excluded.namespaces_json,
                        summary_json=excluded.summary_json,
                        basenames_json=excluded.basenames_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        batch_id,
                        merged_basename,
                        merged_total_vms,
                        merged_total_namespaces,
                        merged_started_at,
                        merged_stopped_at,
                        payload.get("cloudinit"),
                        payload.get("cores"),
                        payload.get("memory"),
                        result_id,
                        api_server,
                        json.dumps(merged_namespaces),
                        json.dumps(summary),
                        basenames_json,
                        now,
                    ),
                )
                self._replace_batch_vms(batch_id, payload)
            else:
                if vm_name and not (_is_heartbeat(record_type) or _is_error(record_type)):
                    # Fresh cycle data for a deleted VM name: it is live again.
                    self._conn.execute(
                        "DELETE FROM deleted_vms WHERE batch_id = ? AND vm_name = ?",
                        (batch_id, str(vm_name)),
                    )
                # Ensure batch row exists even if only cycles arrived
                self._conn.execute(
                    """
                    INSERT INTO batches (batch_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET updated_at=excluded.updated_at
                    """,
                    (batch_id, now),
                )

            self._conn.commit()

        if _is_result(record_type):
            vm_for_policy = str(payload.get("vm_name") or payload.get("hostname") or "")
            if vm_for_policy:
                self._consume_cycle_policy(batch_id, vm_for_policy)
                # Result means the cycle finished; clear mid-run "running" so the UI
                # does not stay stuck after a one-shot guest that only heartbeats once.
                # Any non-ok status or nonzero rc is an error, generically across
                # workloads (fio, hammerdb, …) -- not just the fio status strings.
                agent_state = (
                    "error"
                    if str(status) != "ok" or (rc is not None and rc != 0)
                    else "idle"
                )
                self._touch_agent_status(batch_id, vm_for_policy, agent_state)
        elif _is_heartbeat(record_type):
            vm_for_policy = str(payload.get("vm_name") or payload.get("hostname") or "")
            agent_state = str(payload.get("agent_state") or payload.get("status") or "idle")
            vmi_phase = payload.get("vmi_phase")
            vmi_phase_s = str(vmi_phase).strip() if vmi_phase is not None else None
            if vm_for_policy:
                self._touch_agent_status(
                    batch_id, vm_for_policy, agent_state, vmi_phase=vmi_phase_s
                )
                self._track_job_start(batch_id, vm_for_policy, agent_state, payload)

        if _is_manifest(record_type) or _is_result(record_type) or _is_error(record_type):
            self._refresh_batch_list_stats(batch_id)
        elif _is_heartbeat(record_type):
            self._refresh_batch_vm_summary(batch_id)

        return {"result_id": result_id, "batch_id": batch_id, "file_path": rel_path}

    def _policy_row_to_dict(self, row: sqlite3.Row | None, batch_id: str, vm_name: str) -> dict[str, Any]:
        if row is None:
            return {
                "batch_id": batch_id,
                "vm_name": vm_name,
                "mode": "idle",
                "remaining": 0,
                "revision": 0,
                "updated_at": None,
                "run": False,
                "agent_state": None,
                "last_poll_at": None,
                "last_status_at": None,
                "vmi_phase": None,
            }
        mode = str(row["mode"] or "idle")
        remaining = int(row["remaining"] or 0)
        run = mode == "forever" or (mode in ("once", "count") and remaining > 0)
        keys = row.keys()
        return {
            "batch_id": batch_id,
            "vm_name": vm_name,
            "mode": mode,
            "remaining": remaining,
            "revision": int(row["revision"] or 0),
            "updated_at": row["updated_at"],
            "run": run,
            "agent_state": row["agent_state"] if "agent_state" in keys else None,
            "last_poll_at": row["last_poll_at"] if "last_poll_at" in keys else None,
            "last_status_at": row["last_status_at"] if "last_status_at" in keys else None,
            "vmi_phase": row["vmi_phase"] if "vmi_phase" in keys else None,
        }

    def get_policy(
        self,
        batch_id: str,
        vm_name: str,
        *,
        default_mode: str | None = None,
        default_remaining: int | None = None,
    ) -> dict[str, Any]:
        """Return policy for a VM; create row on first poll using optional defaults."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                (batch_id, vm_name),
            ).fetchone()
            if row is None and vm_name in self._deleted_vm_names(batch_id):
                # A still-running agent polls a deleted VM: answer idle, but
                # do not recreate the vm_policies row.
                return self._policy_row_to_dict(None, batch_id, vm_name)
            if row is None:
                mode = (default_mode or "idle").strip().lower()
                if mode not in ("idle", "once", "count", "forever", "stop"):
                    mode = "idle"
                remaining = 0
                if mode == "once":
                    remaining = 1
                    mode = "count"
                elif mode == "count":
                    remaining = max(0, int(default_remaining or 0))
                elif mode == "forever":
                    remaining = 0
                elif mode == "stop":
                    mode = "idle"
                    remaining = 0
                now = int(time.time())
                self._conn.execute(
                    """
                    INSERT INTO vm_policies (
                        batch_id, vm_name, mode, remaining, revision, updated_at, last_poll_at
                    ) VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (batch_id, vm_name, mode, remaining, now, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO batches (batch_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET updated_at=excluded.updated_at
                    """,
                    (batch_id, now),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                    (batch_id, vm_name),
                ).fetchone()
            else:
                now = int(time.time())
                self._conn.execute(
                    "UPDATE vm_policies SET last_poll_at = ? WHERE batch_id = ? AND vm_name = ?",
                    (now, batch_id, vm_name),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                    (batch_id, vm_name),
                ).fetchone()
            return self._policy_row_to_dict(row, batch_id, vm_name)

    def _touch_agent_status(
        self,
        batch_id: str,
        vm_name: str,
        agent_state: str,
        *,
        vmi_phase: str | None = None,
    ) -> None:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                (batch_id, vm_name),
            ).fetchone()
            if row is None and vm_name in self._deleted_vm_names(batch_id):
                return  # deleted from the run page; heartbeats must not revive it
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO vm_policies (
                        batch_id, vm_name, mode, remaining, revision, updated_at,
                        agent_state, last_status_at, last_poll_at, vmi_phase
                    ) VALUES (?, ?, 'idle', 0, 1, ?, ?, ?, ?, ?)
                    """,
                    (batch_id, vm_name, now, agent_state, now, now, vmi_phase),
                )
            elif vmi_phase is not None:
                self._conn.execute(
                    """
                    UPDATE vm_policies
                    SET agent_state = ?, last_status_at = ?, last_poll_at = ?, vmi_phase = ?
                    WHERE batch_id = ? AND vm_name = ?
                    """,
                    (agent_state, now, now, vmi_phase, batch_id, vm_name),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE vm_policies
                    SET agent_state = ?, last_status_at = ?, last_poll_at = ?
                    WHERE batch_id = ? AND vm_name = ?
                    """,
                    (agent_state, now, now, batch_id, vm_name),
                )
            self._conn.execute(
                """
                INSERT INTO batches (batch_id, updated_at)
                VALUES (?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET updated_at=excluded.updated_at
                """,
                (batch_id, now),
            )
            self._conn.commit()

    def set_policy(
        self,
        batch_id: str,
        vm_name: str,
        *,
        mode: str,
        remaining: int | None = None,
        _refresh_list: bool = True,
    ) -> dict[str, Any]:
        mode = mode.strip().lower()
        if mode not in ("idle", "once", "count", "forever", "stop"):
            raise ValueError(f"invalid mode: {mode}")
        if mode == "stop":
            mode = "idle"
            remaining = 0
        elif mode == "once":
            mode = "count"
            remaining = 1
        elif mode == "idle":
            remaining = 0
        elif mode == "forever":
            remaining = 0
        elif mode == "count":
            if remaining is None:
                raise ValueError("remaining is required for mode=count")
            remaining = max(0, int(remaining))
            if remaining == 0:
                mode = "idle"

        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                (batch_id, vm_name),
            ).fetchone()
            rev = int(row["revision"] or 0) + 1 if row else 1
            self._conn.execute(
                """
                INSERT INTO vm_policies (batch_id, vm_name, mode, remaining, revision, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id, vm_name) DO UPDATE SET
                    mode=excluded.mode,
                    remaining=excluded.remaining,
                    revision=excluded.revision,
                    updated_at=excluded.updated_at
                """,
                (batch_id, vm_name, mode, int(remaining or 0), rev, now),
            )
            self._conn.execute(
                """
                INSERT INTO batches (batch_id, updated_at)
                VALUES (?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET updated_at=excluded.updated_at
                """,
                (batch_id, now),
            )
            self._conn.commit()
        if _refresh_list:
            self._refresh_batch_vm_summary(batch_id)
        return self.get_policy(batch_id, vm_name)

    def set_batch_policy(
        self,
        batch_id: str,
        *,
        mode: str,
        remaining: int | None = None,
        vm_names: list[str] | None = None,
    ) -> dict[str, Any]:
        """Set policy on selected VMs, or all known VMs when vm_names is omitted."""
        names: set[str] = set()
        if vm_names is not None:
            if not isinstance(vm_names, list):
                raise ValueError("vm_names must be a list of VM names")
            for name in vm_names:
                n = str(name or "").strip()
                if n:
                    names.add(n)
            if not names:
                raise ValueError("vm_names is empty")
        else:
            with self._lock:
                for r in self._conn.execute(
                    "SELECT vm_name FROM vm_policies WHERE batch_id = ?", (batch_id,)
                ):
                    if r["vm_name"]:
                        names.add(str(r["vm_name"]))
                for r in self._conn.execute(
                    "SELECT DISTINCT vm_name, hostname FROM results WHERE batch_id = ?",
                    (batch_id,),
                ):
                    if r["vm_name"]:
                        names.add(str(r["vm_name"]))
                    elif r["hostname"]:
                        names.add(str(r["hostname"]))
                batch_row = self._conn.execute(
                    "SELECT batch_result_id FROM batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if batch_row and batch_row["batch_result_id"]:
                    bp = self._load_result_payload(batch_row["batch_result_id"])
                    if bp and isinstance(bp.get("vms"), list):
                        for entry in bp["vms"]:
                            entry_s = str(entry)
                            _, _, name = entry_s.partition("/")
                            names.add(name or entry_s)
        if not names:
            raise ValueError("no VMs known for this batch yet")
        items = [
            self.set_policy(
                batch_id,
                name,
                mode=mode,
                remaining=remaining,
                _refresh_list=False,
            )
            for name in sorted(names)
        ]
        self._refresh_batch_vm_summary(batch_id)
        return {"batch_id": batch_id, "updated": len(items), "items": items}

    def _consume_cycle_policy(self, batch_id: str, vm_name: str) -> None:
        """After a successful cycle ingest, decrement count/once remaining."""
        with self._lock:
            row = self._conn.execute(
                "SELECT mode, remaining, revision FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                (batch_id, vm_name),
            ).fetchone()
            if not row:
                return
            mode = str(row["mode"] or "idle")
            if mode not in ("once", "count"):
                return
            remaining = max(0, int(row["remaining"] or 0) - 1)
            new_mode = "idle" if remaining == 0 else "count"
            now = int(time.time())
            self._conn.execute(
                """
                UPDATE vm_policies
                SET mode = ?, remaining = ?, revision = ?, updated_at = ?
                WHERE batch_id = ? AND vm_name = ?
                """,
                (new_mode, remaining, int(row["revision"] or 0) + 1, now, batch_id, vm_name),
            )
            self._conn.commit()

    _LIST_STAT_KEYS = (
        "cycle_count",
        "event_count",
        "error_count",
        "vms_reporting",
        "iops_avg",
        "iops_p50",
        "iops_p99",
        "bw_avg",
        "bw_p50",
        "bw_p99",
        "fingerprint",
        "first_cycle_at",
        "last_cycle_at",
    )
    _LIST_ITEM_DROP_KEYS = frozenset(
        {
            "namespaces_json",
            "summary_json",
            "vm_summary_json",
            "list_sort_at",
        }
    )

    def _row_val(self, row: sqlite3.Row | dict[str, Any], key: str) -> Any:
        if isinstance(row, sqlite3.Row):
            return row[key] if key in row.keys() else None
        return row.get(key)

    def _stats_from_batch_row(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        return {key: self._row_val(row, key) for key in self._LIST_STAT_KEYS}

    def _backfill_batch_list_stats_columns(self) -> None:
        """Populate denormalized list columns from results (bulk SQL, no manifest reads)."""
        self._conn.execute(
            """
            UPDATE batches SET
                cycle_count = (
                    SELECT COUNT(*) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                ),
                event_count = (
                    SELECT COUNT(*) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('error', 'event')
                ),
                error_count = (
                    SELECT COUNT(*) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND (
                        (r.record_type IN ('result', 'cycle') AND (
                            (r.status IS NOT NULL AND r.status != 'ok')
                            OR (COALESCE(r.rc, r.fio_rc) IS NOT NULL
                                AND COALESCE(r.rc, r.fio_rc) != 0)
                        ))
                        OR r.record_type IN ('error', 'event')
                      )
                ),
                vms_reporting = (
                    SELECT COUNT(DISTINCT r.vm_name) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                      AND r.vm_name IS NOT NULL
                ),
                iops_avg = (
                    SELECT AVG(r.iops) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                      AND r.iops IS NOT NULL
                ),
                bw_avg = (
                    SELECT AVG(r.bw_bytes) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                      AND r.bw_bytes IS NOT NULL
                ),
                first_cycle_at = (
                    SELECT MIN(r.started_at) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                      AND r.started_at IS NOT NULL
                ),
                last_cycle_at = (
                    SELECT MAX(COALESCE(r.stopped_at, r.started_at, 0)) FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                ),
                fingerprint = (
                    SELECT r.fingerprint FROM results r
                    WHERE r.batch_id = batches.batch_id
                      AND r.record_type IN ('result', 'cycle')
                      AND r.fingerprint IS NOT NULL
                    ORDER BY COALESCE(r.stopped_at, r.started_at, r.created_at) DESC
                    LIMIT 1
                ),
                list_sort_at = COALESCE(
                    started_at,
                    (
                        SELECT MIN(r.started_at) FROM results r
                        WHERE r.batch_id = batches.batch_id
                          AND r.record_type IN ('result', 'cycle')
                          AND r.started_at IS NOT NULL
                    ),
                    updated_at,
                    0
                )
            WHERE list_sort_at IS NULL
            """
        )
        self._conn.commit()
        # batch_metrics_json isn't expressible in the bulk SQL above (per-metric
        # percentiles), so backfill it in Python for batches that have result
        # metrics; batches with none keep it NULL.
        for row in self._conn.execute(
            "SELECT batch_id FROM batches WHERE batch_metrics_json IS NULL"
        ).fetchall():
            bid = row["batch_id"]
            bags: list[dict[str, float]] = []
            for r in self._conn.execute(
                """
                SELECT metrics_json FROM results
                WHERE batch_id = ? AND record_type IN ('result', 'cycle')
                  AND metrics_json IS NOT NULL
                """,
                (bid,),
            ):
                try:
                    bag = json.loads(r["metrics_json"])
                except (TypeError, ValueError):
                    continue
                if isinstance(bag, dict):
                    bags.append(bag)
            agg = aggregate_metric_bags(bags)
            if agg:
                self._conn.execute(
                    "UPDATE batches SET batch_metrics_json = ? WHERE batch_id = ?",
                    (json.dumps(agg, sort_keys=True), bid),
                )
        self._conn.commit()

    def _recount_all_error_counts(self) -> None:
        """Recompute error_count for every batch under the current predicate.

        Counts failed result cycles plus standalone error/event records, matching
        the error_count SQL in _backfill_batch_list_stats_columns. Run once on
        upgrade so batches populated before standalone error/event records counted
        stop under-reporting their error_count.
        """
        self._conn.execute(
            """
            UPDATE batches SET error_count = (
                SELECT COUNT(*) FROM results r
                WHERE r.batch_id = batches.batch_id
                  AND (
                    (r.record_type IN ('result', 'cycle') AND (
                        (r.status IS NOT NULL AND r.status != 'ok')
                        OR (COALESCE(r.rc, r.fio_rc) IS NOT NULL
                            AND COALESCE(r.rc, r.fio_rc) != 0)
                    ))
                    OR r.record_type IN ('error', 'event')
                  )
            )
            """
        )
        self._conn.commit()

    def _refresh_batch_vm_summary(self, batch_id: str) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT total_vms FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            total_vms = row["total_vms"] if row else None
            vm_summary = self._list_vm_summary(batch_id, total_vms)
            self._conn.execute(
                "UPDATE batches SET vm_summary_json = ? WHERE batch_id = ?",
                (json.dumps(vm_summary), batch_id),
            )
            self._conn.commit()

    def _refresh_batch_list_stats(self, batch_id: str) -> None:
        with self._lock:
            stats = self._cycle_stats(batch_id)
            row = self._conn.execute(
                "SELECT total_vms, started_at, updated_at FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            total_vms = row["total_vms"] if row else None
            vm_summary = self._list_vm_summary(batch_id, total_vms)
            sort_at = (
                (row["started_at"] if row else None)
                or stats.get("first_cycle_at")
                or (row["updated_at"] if row else None)
                or 0
            )
            self._conn.execute(
                """
                UPDATE batches SET
                    cycle_count = ?, event_count = ?, error_count = ?, vms_reporting = ?,
                    iops_avg = ?, iops_p50 = ?, iops_p99 = ?,
                    bw_avg = ?, bw_p50 = ?, bw_p99 = ?,
                    batch_metrics_json = ?,
                    fingerprint = ?, first_cycle_at = ?, last_cycle_at = ?,
                    vm_summary_json = ?, list_sort_at = ?
                WHERE batch_id = ?
                """,
                (
                    stats["cycle_count"],
                    stats["event_count"],
                    stats["error_count"],
                    stats["vms_reporting"],
                    stats["iops_avg"],
                    stats["iops_p50"],
                    stats["iops_p99"],
                    stats["bw_avg"],
                    stats["bw_p50"],
                    stats["bw_p99"],
                    stats["batch_metrics_json"],
                    stats["fingerprint"],
                    stats["first_cycle_at"],
                    stats["last_cycle_at"],
                    json.dumps(vm_summary),
                    int(sort_at),
                    batch_id,
                ),
            )
            self._conn.commit()

    def _batch_list_date_bounds(
        self,
        *,
        today: str | None,
        date: str | None,
        date_from: str | None,
        date_to: str | None,
    ) -> tuple[int | None, int | None]:
        start_bound: int | None = None
        end_bound: int | None = None
        today_flag = str(today or "").strip().lower() in ("1", "true", "yes")
        if today_flag:
            day = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
            start_bound, end_bound = _day_bounds_utc(day)
        elif date and str(date).strip():
            try:
                start_bound, end_bound = _day_bounds_utc(str(date).strip())
            except ValueError:
                pass
        else:
            if date_from and str(date_from).strip():
                try:
                    start_bound, _ = _day_bounds_utc(str(date_from).strip())
                except ValueError:
                    pass
            if date_to and str(date_to).strip():
                try:
                    _, end_bound = _day_bounds_utc(str(date_to).strip())
                except ValueError:
                    pass
        return start_bound, end_bound

    def _batch_list_sql_filters(
        self,
        *,
        q: str | None,
        archived: str | None,
        basename: str | None,
        batch_id: str | None,
        namespace: str | None,
        api_server: str | None,
        start_bound: int | None,
        end_bound: int | None,
    ) -> tuple[str, list[Any]]:
        clauses = ["1=1"]
        args: list[Any] = []
        if archived == "1":
            clauses.append("archived = 1")
        elif archived == "0":
            clauses.append("archived = 0")
        if basename:
            clauses.append("basename = ?")
            args.append(basename)
        if batch_id:
            clauses.append("LOWER(batch_id) LIKE ?")
            args.append(f"%{batch_id.lower()}%")
        if namespace:
            clauses.append("LOWER(COALESCE(namespaces_json, '')) LIKE ?")
            args.append(f"%{namespace.lower()}%")
        if api_server:
            clauses.append("LOWER(COALESCE(api_server, '')) LIKE ?")
            args.append(f"%{api_server.lower()}%")
        if q:
            like = f"%{q.lower()}%"
            clauses.append(
                """(
                    LOWER(batch_id) LIKE ? OR LOWER(COALESCE(basename, '')) LIKE ?
                    OR LOWER(COALESCE(cloudinit, '')) LIKE ? OR LOWER(COALESCE(label, '')) LIKE ?
                    OR LOWER(COALESCE(api_server, '')) LIKE ?
                    OR LOWER(COALESCE(namespaces_json, '')) LIKE ?
                )"""
            )
            args.extend([like, like, like, like, like, like])
        sort_expr = "COALESCE(started_at, first_cycle_at, updated_at, 0)"
        if start_bound is not None:
            clauses.append(f"{sort_expr} >= ?")
            args.append(start_bound)
        if end_bound is not None:
            clauses.append(f"{sort_expr} < ?")
            args.append(end_bound)
        return " AND ".join(clauses), args

    def _batch_list_facets(self) -> dict[str, list[str]]:
        facet_api: set[str] = set()
        facet_ns: set[str] = set()
        facet_batch: set[str] = set()
        for row in self._conn.execute(
            "SELECT batch_id, api_server, namespaces_json FROM batches"
        ):
            facet_batch.add(str(row["batch_id"]))
            if row["api_server"]:
                facet_api.add(str(row["api_server"]).strip())
            raw_ns = row["namespaces_json"]
            if isinstance(raw_ns, str) and raw_ns.strip():
                try:
                    parsed = json.loads(raw_ns)
                    if isinstance(parsed, list):
                        for ns in parsed:
                            if ns is not None and str(ns).strip():
                                facet_ns.add(str(ns))
                except json.JSONDecodeError:
                    pass
        return {
            "batch_ids": sorted(facet_batch),
            "namespaces": sorted(facet_ns),
            "api_servers": sorted(facet_api),
        }

    def _vm_summary_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        raw = row["vm_summary_json"] if "vm_summary_json" in row.keys() else None
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return {}

    def _batch_list_item(self, row: sqlite3.Row) -> dict[str, Any]:
        batch_id = row["batch_id"]
        if "vm_summary_json" in row.keys() and row["vm_summary_json"] is None:
            self._refresh_batch_vm_summary(batch_id)
            row = self._conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            assert row is not None
        namespaces, api = self._batch_list_meta(row)
        item = dict(row)
        item["archived"] = bool(row["archived"])
        item.update(self._stats_from_batch_row(row))
        item["namespaces"] = namespaces
        item["api_server"] = api
        item["vm_summary"] = self._vm_summary_from_row(row)
        for key in self._LIST_ITEM_DROP_KEYS:
            item.pop(key, None)
        return item

    def list_batches(
        self,
        *,
        q: str | None = None,
        archived: str | None = None,
        basename: str | None = None,
        batch_id: str | None = None,
        namespace: str | None = None,
        api_server: str | None = None,
        today: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Return filtered batch list plus filter facets from the full inventory.

        Uses denormalized list columns (cycle stats + vm_summary_json) and SQL
        filters so listing never scans all results or loads manifest payloads.
        """
        with self._lock:
            facets = self._batch_list_facets()
            start_bound, end_bound = self._batch_list_date_bounds(
                today=today,
                date=date,
                date_from=date_from,
                date_to=date_to,
            )
            where_sql, where_args = self._batch_list_sql_filters(
                q=q,
                archived=archived,
                basename=basename,
                batch_id=batch_id,
                namespace=namespace,
                api_server=api_server,
                start_bound=start_bound,
                end_bound=end_bound,
            )
            rows = self._conn.execute(
                f"""
                SELECT * FROM batches
                WHERE {where_sql}
                ORDER BY COALESCE(list_sort_at, started_at, first_cycle_at, updated_at, 0) DESC
                """,
                where_args,
            ).fetchall()
            return {
                "items": [self._batch_list_item(row) for row in rows],
                "facets": facets,
            }

    def _batch_list_meta(self, row: sqlite3.Row) -> tuple[list[str], str | None]:
        """Return (namespaces, api_server) for a batches row; backfill once if missing."""
        keys = row.keys()
        namespaces: list[str] = []
        api: str | None = None
        raw_ns = row["namespaces_json"] if "namespaces_json" in keys else None
        if isinstance(raw_ns, str) and raw_ns.strip():
            try:
                parsed = json.loads(raw_ns)
                if isinstance(parsed, list):
                    namespaces = [str(x) for x in parsed if x is not None and str(x).strip()]
            except json.JSONDecodeError:
                namespaces = []
        if "api_server" in keys and row["api_server"]:
            api = str(row["api_server"]).strip() or None

        # Legacy rows (namespaces_json NULL): extract from manifest once and persist.
        # namespaces_json set (including "[]") means list meta is already populated.
        if raw_ns is None:
            if row["batch_result_id"]:
                bp = self._load_result_payload(row["batch_result_id"])
                if bp is not None:
                    namespaces = _payload_namespaces(bp)
                    api = _payload_api_server(bp)
            self._conn.execute(
                """
                UPDATE batches
                SET api_server = ?, namespaces_json = ?
                WHERE batch_id = ?
                """,
                (api, json.dumps(namespaces), row["batch_id"]),
            )
            self._conn.commit()
        return namespaces, api

    def _list_vm_summary(
        self, batch_id: str, total_vms: int | None
    ) -> dict[str, Any]:
        """Workload status counts for the batch list without loading the manifest."""
        now = int(time.time())
        known: dict[str, str] = {}
        vmi_known = 0
        vmi_running = 0

        for pol in self._conn.execute(
            "SELECT * FROM vm_policies WHERE batch_id = ?", (batch_id,)
        ):
            name = pol["vm_name"]
            if not name:
                continue
            p = self._policy_row_to_dict(pol, batch_id, name)
            phase = p.get("vmi_phase")
            if phase:
                vmi_known += 1
                if str(phase).strip().lower() == "running":
                    vmi_running += 1
            known[name] = self._policy_ui_status(p, now)

        for r in self._conn.execute(
            """
            SELECT DISTINCT COALESCE(vm_name, hostname) AS name
            FROM results
            WHERE batch_id = ?
              AND record_type IN ('result', 'cycle', 'heartbeat', 'status')
              AND COALESCE(vm_name, hostname) IS NOT NULL
            """,
            (batch_id,),
        ):
            name = r["name"]
            if name and name not in known:
                known[name] = "waiting"

        configured = int(total_vms) if total_vms is not None else len(known)
        counts = {
            "configured": configured,
            "checked_in": 0,
            "idle": 0,
            "running": 0,
            "ready": 0,
            "queued": 0,
            "waiting": 0,
            "error": 0,
            "stale": 0,
            "vmi_running": None,
        }
        for st in known.values():
            if st in counts:
                counts[st] += 1
            if st != "waiting":
                counts["checked_in"] += 1
        waiting_extra = max(0, configured - len(known))
        counts["waiting"] += waiting_extra
        if vmi_known:
            counts["vmi_running"] = vmi_running
        return counts

    def list_vm_timestamps(
        self,
        *,
        q: str | None = None,
        archived: str | None = None,
        basename: str | None = None,
        batch_id: str | None = None,
        namespace: str | None = None,
        api_server: str | None = None,
        today: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Flat VM timing rows across batches matching list_batches filters."""
        batches = self.list_batches(
            q=q,
            archived=archived,
            basename=basename,
            batch_id=batch_id,
            namespace=namespace,
            api_server=api_server,
            today=today,
            date=date,
            date_from=date_from,
            date_to=date_to,
        )
        items: list[dict[str, Any]] = []
        for b in batches.get("items") or []:
            bid = b.get("batch_id")
            if not bid:
                continue
            detail = self.get_batch(str(bid))
            if not detail:
                continue
            bp = detail.get("batch_payload") or {}
            cloudinit = bp.get("cloudinit") or detail.get("cloudinit")
            batch_started = detail.get("started_at")
            for v in detail.get("vms") or []:
                boot = v.get("boot_timestamp_unix")
                base_dv = v.get("base_dv_created_at_unix")
                base_dv_ready = v.get("base_dv_ready_at_unix")
                base_dv_bound = v.get("base_dv_bound_at_unix")
                snap = v.get("snapshot_created_at_unix")
                snap_ready = v.get("snapshot_ready_at_unix")
                dv = v.get("dv_created_at_unix")
                dv_ready = v.get("dv_ready_at_unix")
                pvc = v.get("pvc_created_at_unix")
                pvc_bound = v.get("pvc_bound_at_unix")
                data_dv = v.get("data_dv_created_at_unix")
                data_dv_ready = v.get("data_dv_ready_at_unix")
                data_pvc = v.get("data_pvc_created_at_unix")
                data_pvc_bound = v.get("data_pvc_bound_at_unix")
                ssh_ready = v.get("ssh_ready_at_unix")
                items.append(
                    {
                        "batch_id": bid,
                        "basename": detail.get("basename") or b.get("basename"),
                        "cloudinit": cloudinit,
                        "namespace": v.get("namespace"),
                        "vm_name": v.get("vm_name"),
                        "batch_started_at": batch_started,
                        "base_dv_created_at": base_dv,
                        "base_dv_ready_at": base_dv_ready,
                        "base_dv_bound_at": base_dv_bound,
                        "snapshot_created_at": snap,
                        "snapshot_ready_at": snap_ready,
                        "dv_created_at": dv,
                        "dv_ready_at": dv_ready,
                        "pvc_created_at": pvc,
                        "pvc_bound_at": pvc_bound,
                        "data_dv_created_at": data_dv,
                        "data_dv_ready_at": data_dv_ready,
                        "data_pvc_created_at": data_pvc,
                        "data_pvc_bound_at": data_pvc_bound,
                        "ssh_ready_at": ssh_ready,
                        "boot_timestamp": boot,
                    }
                )
        return {"items": items, "total": len(items)}

    def _cycle_stats(self, batch_id: str) -> dict[str, Any]:
        cycles = self._conn.execute(
            """
            SELECT iops, bw_bytes, lat_ns, metrics_json, vm_name, started_at, stopped_at,
                   fingerprint, status, fio_rc, rc
            FROM results
            WHERE batch_id = ? AND record_type IN ('result', 'cycle')
            """,
            (batch_id,),
        ).fetchall()
        events = self._conn.execute(
            """
            SELECT COUNT(*) AS c FROM results
            WHERE batch_id = ? AND record_type IN ('error', 'event')
            """,
            (batch_id,),
        ).fetchone()["c"]
        iops_vals = sorted(float(r["iops"]) for r in cycles if r["iops"] is not None)
        bw_vals = sorted(float(r["bw_bytes"]) for r in cycles if r["bw_bytes"] is not None)
        metric_bags: list[dict[str, float]] = []
        for r in cycles:
            raw = r["metrics_json"]
            if not raw:
                continue
            try:
                bag = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(bag, dict):
                metric_bags.append(bag)
        batch_metrics = aggregate_metric_bags(metric_bags)
        vms = {r["vm_name"] for r in cycles if r["vm_name"]}
        fingerprints = [r["fingerprint"] for r in cycles if r["fingerprint"]]
        started = [r["started_at"] for r in cycles if r["started_at"] is not None]
        error_count = 0
        for r in cycles:
            effective_rc = r["rc"] if r["rc"] is not None else r["fio_rc"]
            if (r["status"] and r["status"] != "ok") or (
                effective_rc is not None and int(effective_rc) != 0
            ):
                error_count += 1
        return {
            "cycle_count": len(cycles),
            "event_count": events,
            # Count failed result cycles plus standalone error records (e.g. a
            # guest-side setup_error) so the runs list flags the batch.
            "error_count": error_count + events,
            "vms_reporting": len(vms),
            "iops_avg": statistics.mean(iops_vals) if iops_vals else None,
            "iops_p50": percentile(iops_vals, 50),
            "iops_p99": percentile(iops_vals, 99),
            "bw_avg": statistics.mean(bw_vals) if bw_vals else None,
            "bw_p50": percentile(bw_vals, 50),
            "bw_p99": percentile(bw_vals, 99),
            "batch_metrics_json": json.dumps(batch_metrics, sort_keys=True)
            if batch_metrics
            else None,
            "fingerprint": fingerprints[-1] if fingerprints else None,
            "first_cycle_at": min(started) if started else None,
            "last_cycle_at": max(
                (r["stopped_at"] or r["started_at"] or 0) for r in cycles
            )
            if cycles
            else None,
        }

    def get_batch(
        self, batch_id: str, *, view: str = "full"
    ) -> dict[str, Any] | None:
        """Return batch detail.

        view=full: include full manifest payload, all VMs, and result series
          (timestamps page / payload inspection).
        view=summary: lightweight header for the batch run page (no heavy maps,
          no VM list, no series). Pair with GET .../vms?limit=&offset=.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if not row:
                # Still allow viewing if only cycles exist
                any_res = self._conn.execute(
                    "SELECT 1 FROM results WHERE batch_id = ? LIMIT 1", (batch_id,)
                ).fetchone()
                if not any_res:
                    return None
                meta: dict[str, Any] = {
                    "batch_id": batch_id,
                    "archived": False,
                    "basename": None,
                    "batch_result_id": None,
                }
            else:
                meta = dict(row)
                meta["archived"] = bool(row["archived"])

            view_s = (view or "full").strip().lower()
            if view_s == "summary":
                return self._batch_summary_dict(meta)

            batch_payload = None
            if meta.get("batch_result_id"):
                batch_payload = self._load_result_payload(meta["batch_result_id"])

            stats = self._cycle_stats(batch_id)
            vms = self._vms_for_batch(batch_id, batch_payload)
            series = self._conn.execute(
                """
                SELECT result_id, vm_name, cycle, started_at, stopped_at, iops, bw_bytes, lat_ns,
                       fio_rc, status, error_message, record_type
                FROM results
                WHERE batch_id = ? AND record_type IN ('result', 'cycle', 'error', 'event')
                ORDER BY started_at ASC, cycle ASC, created_at ASC
                """,
                (batch_id,),
            ).fetchall()

            summary = self._vm_summary(vms, meta.get("total_vms"))
            timing = self._batch_timing_fields(batch_payload)
            out = {
                **meta,
                **stats,
                "batch_payload": batch_payload,
                **timing,
                "vms": vms,
                "vm_summary": summary,
                "series": [dict(r) for r in series],
            }
            out.pop("namespaces_json", None)
            out.pop("summary_json", None)
            return out

    def _load_summary_payload(self, meta: dict[str, Any]) -> dict[str, Any] | None:
        raw = meta.get("summary_json")
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        if meta.get("batch_result_id"):
            bp = self._load_result_payload(meta["batch_result_id"])
            if bp is not None:
                summary = _manifest_summary(bp)
                self._conn.execute(
                    "UPDATE batches SET summary_json = ? WHERE batch_id = ?",
                    (json.dumps(summary), meta["batch_id"]),
                )
                self._conn.commit()
                return summary
        return None

    def _batch_timing_fields(self, batch_payload: dict[str, Any] | None) -> dict[str, Any]:
        dv_created_at = None
        dv_ready_at = None
        pvc_created_at = None
        pvc_bound_at = None
        base_dv_created_at = None
        base_dv_ready_at = None
        base_dv_bound_at = None
        snapshot_created_at = None
        snapshot_ready_at = None
        dv_count = None
        pvc_count = None
        snapshot_count = None
        if batch_payload:
            dv_created_at = _payload_unix(batch_payload, "dv_created_at")
            dv_ready_at = _payload_unix(batch_payload, "dv_ready_at")
            pvc_created_at = _payload_unix(batch_payload, "pvc_created_at")
            pvc_bound_at = _payload_unix(batch_payload, "pvc_bound_at") or _payload_unix(
                batch_payload, "dv_bound_at"
            )
            base_dv_created_at = _payload_unix(batch_payload, "base_dv_created_at")
            base_dv_ready_at = _payload_unix(batch_payload, "base_dv_ready_at")
            base_dv_bound_at = _payload_unix(batch_payload, "base_dv_bound_at")
            snapshot_created_at = _payload_unix(batch_payload, "snapshot_created_at")
            snapshot_ready_at = _payload_unix(batch_payload, "snapshot_ready_at")
            if isinstance(batch_payload.get("dv_created"), list):
                dv_count = len(batch_payload["dv_created"])
            elif isinstance(batch_payload.get("dv_count"), int):
                dv_count = batch_payload["dv_count"]
            if isinstance(batch_payload.get("pvc_created"), list):
                pvc_count = len(batch_payload["pvc_created"])
            elif isinstance(batch_payload.get("pvc_count"), int):
                pvc_count = batch_payload["pvc_count"]
            if isinstance(batch_payload.get("snapshots"), list):
                snapshot_count = len(batch_payload["snapshots"])
            elif isinstance(batch_payload.get("snapshot_count"), int):
                snapshot_count = batch_payload["snapshot_count"]
        return {
            "dv_created_at": dv_created_at,
            "dv_ready_at": dv_ready_at,
            "pvc_created_at": pvc_created_at,
            "pvc_bound_at": pvc_bound_at,
            "base_dv_created_at": base_dv_created_at,
            "base_dv_ready_at": base_dv_ready_at,
            "base_dv_bound_at": base_dv_bound_at,
            "snapshot_created_at": snapshot_created_at,
            "snapshot_ready_at": snapshot_ready_at,
            "dv_count": dv_count,
            "pvc_count": pvc_count,
            "snapshot_count": snapshot_count,
        }

    def _batch_workload_kind(self, batch_id: str) -> str | None:
        """Distinct guest-workload kind(s) for the batch (fio, stress-ng, …).

        Reads from result records (workload_kind is guest-workload only, never on
        the manifest). Returns a single kind, or "/"-joined kinds when a batch
        ran more than one; None when no guest workload has reported. "boot" is
        every VM's baseline heartbeat, so it is dropped once another kind is
        present and only shown on its own for boot-only batches.
        """
        rows = self._conn.execute(
            """
            SELECT DISTINCT workload_kind, db_engine FROM results
            WHERE batch_id = ? AND workload_kind IS NOT NULL
              AND workload_kind != ''
            """,
            (batch_id,),
        ).fetchall()
        # Error records may not name the database; drop that bare kind then.
        with_engine = {r["workload_kind"] for r in rows if r["db_engine"]}
        kinds = sorted(
            type_label(r["workload_kind"], r["db_engine"])
            for r in rows
            if r["db_engine"] or r["workload_kind"] not in with_engine
        )
        non_boot_kinds = [k for k in kinds if k != "boot"]
        if non_boot_kinds:
            return "/".join(non_boot_kinds)
        return kinds[0] if kinds else None

    def _parse_metrics_bag(self, raw: Any) -> dict[str, float]:
        """Parse a metrics_json / batch_metrics_json blob into a float bag."""
        if not raw:
            return {}
        if isinstance(raw, dict):
            bag = raw
        else:
            try:
                bag = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                return {}
            if not isinstance(bag, dict):
                return {}
        out: dict[str, float] = {}
        for key, val in bag.items():
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(num):
                out[str(key)] = num
        return out

    def _latest_run_metrics(self, batch_id: str) -> dict[str, dict[str, float | int]]:
        """Sum metrics across each VM's newest result.

        "Latest" is per VM by stopped_at/started_at/created_at. Returns
        ``{metric: {"sum": total, "vms": n}}`` for the Workload panel (TPM/NOPM/IOPS).
        """
        rows = self._conn.execute(
            """
            SELECT vm_name, hostname, metrics_json, iops, bw_bytes, lat_ns,
                   stopped_at, started_at, created_at, cycle
            FROM results
            WHERE batch_id = ? AND record_type IN ('result', 'cycle')
            ORDER BY COALESCE(stopped_at, started_at, created_at) DESC,
                     cycle DESC, created_at DESC
            """,
            (batch_id,),
        ).fetchall()
        seen: set[str] = set()
        totals: dict[str, float] = {}
        counts: dict[str, int] = {}
        for r in rows:
            vm = str(r["vm_name"] or r["hostname"] or "").strip() or "__unknown__"
            if vm in seen:
                continue
            seen.add(vm)
            bag = self._parse_metrics_bag(r["metrics_json"])
            for key, col in (("iops", "iops"), ("bw_bytes", "bw_bytes"), ("lat_ns", "lat_ns")):
                if key not in bag and r[col] is not None:
                    try:
                        num = float(r[col])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(num):
                        bag[key] = num
            for key, val in bag.items():
                totals[key] = totals.get(key, 0.0) + float(val)
                counts[key] = counts.get(key, 0) + 1
        # Each value is finite, but a sum can still overflow to inf (e.g. two
        # 1e308 TPMs). json.dumps would then emit the nonstandard `Infinity`,
        # which breaks the dashboard's JSON.parse -- omit such metrics instead.
        return {
            key: {"sum": totals[key], "vms": counts[key]}
            for key in totals
            if math.isfinite(totals[key])
        }

    def _batch_metrics_object(self, meta: dict[str, Any]) -> dict[str, Any]:
        """Parsed batch_metrics_json (all-results agg) for the summary payload."""
        raw = meta.get("batch_metrics_json")
        if not raw:
            return {}
        if isinstance(raw, dict):
            return raw
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _batch_summary_dict(self, meta: dict[str, Any]) -> dict[str, Any]:
        batch_id = str(meta["batch_id"])
        summary_payload = self._load_summary_payload(meta)
        # Preserve counts when summary was stripped of heavy lists.
        if summary_payload is not None:
            timing_src = dict(summary_payload)
            row_total = meta.get("total_vms")
            if timing_src.get("dv_count") is None and row_total is not None:
                timing_src["dv_count"] = row_total
            if timing_src.get("pvc_count") is None and row_total is not None:
                timing_src["pvc_count"] = row_total
        else:
            timing_src = None
        if meta.get("list_sort_at") is not None:
            stats = self._stats_from_batch_row(meta)
        else:
            stats = self._cycle_stats(batch_id)
        # Always computed live (not from the write-triggered vm_summary_json cache):
        # per-VM status like "stale" depends on elapsed time since last contact, which
        # can change with no new ingest/policy call to trigger a cache refresh.
        vm_summary = self._list_vm_summary(batch_id, meta.get("total_vms"))
        timing = self._batch_timing_fields(timing_src)
        namespaces = _payload_namespaces(summary_payload)
        if not namespaces:
            raw_ns = meta.get("namespaces_json")
            if isinstance(raw_ns, str) and raw_ns.strip():
                try:
                    parsed = json.loads(raw_ns)
                    if isinstance(parsed, list):
                        namespaces = [
                            str(x) for x in parsed if x is not None and str(x).strip()
                        ]
                except json.JSONDecodeError:
                    pass
        api = meta.get("api_server") or _payload_api_server(summary_payload)
        if isinstance(api, str):
            api = api.strip() or None
        # Keep summary tiny: no per-VM boot stubs (those load via the paginated VMs list).
        out = {
            **meta,
            **stats,
            "batch_payload": summary_payload or {},
            **timing,
            "namespaces": namespaces,
            "api_server": api,
            "vms": [],
            "boot_stats": None,
            "vm_summary": vm_summary,
            "gate": self.gate_summary(batch_id),
            "workload_kind": self._batch_workload_kind(batch_id),
            "batch_metrics": self._batch_metrics_object(meta),
            "latest_metrics": self._latest_run_metrics(batch_id),
            "series": [],
            "view": "summary",
        }
        out.pop("namespaces_json", None)
        out.pop("summary_json", None)
        return out

    def _replace_batch_vms(self, batch_id: str, payload: dict[str, Any]) -> None:
        """Upsert this manifest's per-VM index rows (caller holds lock).

        Scoped to the VM names in this payload only (INSERT OR REPLACE, keyed on
        (batch_id, vm_name)) rather than wiping every batch_vms row for batch_id
        first: a batch_id reused across vstorm runs with different --basename
        values posts a separate manifest per run, and a blanket delete would
        erase the DV/PVC/SSH timing already recorded for other basenames' VMs.
        """
        named: dict[str, str | None] = {}
        if isinstance(payload.get("vms"), list):
            for entry in payload["vms"]:
                entry_s = str(entry)
                ns, _, name = entry_s.partition("/")
                if not name:
                    name = entry_s
                    ns = ""
                if name:
                    named[name] = ns or None

        vm_dv_map = _unix_map_from_payload(payload, "vm_dv_created")
        vm_dv_ready_map = _unix_map_from_payload(payload, "vm_dv_ready")
        vm_pvc_map = _unix_map_from_payload(payload, "vm_pvc_created")
        vm_pvc_bound_map = _unix_map_from_payload(payload, "vm_pvc_bound")
        if not vm_pvc_bound_map:
            vm_pvc_bound_map = _unix_map_from_payload(payload, "vm_dv_bound")
        vm_data_dv_map = _unix_map_from_payload(payload, "vm_data_dv_created")
        vm_data_dv_ready_map = _unix_map_from_payload(payload, "vm_data_dv_ready")
        vm_data_pvc_map = _unix_map_from_payload(payload, "vm_data_pvc_created")
        vm_data_pvc_bound_map = _unix_map_from_payload(payload, "vm_data_pvc_bound")
        if not vm_data_pvc_bound_map:
            vm_data_pvc_bound_map = _unix_map_from_payload(payload, "vm_data_dv_bound")
        vm_ssh_ready_map = _unix_map_from_payload(payload, "vm_ssh_ready")

        batch_dv = _payload_unix(payload, "dv_created_at")
        batch_dv_ready = _payload_unix(payload, "dv_ready_at")
        batch_pvc = _payload_unix(payload, "pvc_created_at")
        batch_pvc_bound = _payload_unix(payload, "pvc_bound_at") or _payload_unix(
            payload, "dv_bound_at"
        )
        batch_ssh = _payload_unix(payload, "ssh_ready_at")
        run_meta_json = _payload_run_meta_json(payload)

        listed = set(named)
        # VMs this run found already existing were not recreated: their stored
        # creation settings stay, not this invocation's.
        skipped = (
            {str(e).partition("/")[2] or str(e) for e in payload["skipped_vms"]}
            if isinstance(payload.get("skipped_vms"), list)
            else set()
        )
        kept_meta = {
            r["vm_name"]: r["run_meta_json"]
            for r in self._conn.execute(
                "SELECT vm_name, run_meta_json FROM batch_vms WHERE batch_id = ?", (batch_id,)
            )
        }
        # Include map-only names (inventory missing) so timings stay queryable.
        for name in (
            set(vm_dv_map)
            | set(vm_pvc_bound_map)
            | set(vm_data_dv_map)
            | set(vm_ssh_ready_map)
        ):
            named.setdefault(name, None)
        # Names deleted from the run page stay deleted across manifest re-posts.
        for dname in self._deleted_vm_names(batch_id):
            named.pop(dname, None)

        rows = []
        for name, ns in named.items():
            rows.append(
                (
                    batch_id,
                    name,
                    ns,
                    vm_dv_map.get(name),
                    vm_dv_ready_map.get(name, batch_dv_ready),
                    vm_pvc_map.get(name, batch_pvc),
                    vm_pvc_bound_map.get(name, batch_pvc_bound),
                    vm_data_dv_map.get(name),
                    vm_data_dv_ready_map.get(name),
                    vm_data_pvc_map.get(name),
                    vm_data_pvc_bound_map.get(name),
                    vm_ssh_ready_map.get(name, batch_ssh),
                    # Only VMs this run created get its settings; others keep theirs.
                    run_meta_json
                    if name in listed and name not in skipped
                    else kept_meta.get(name),
                )
            )
        if rows:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO batch_vms (
                    batch_id, vm_name, namespace,
                    dv_created_at, dv_ready_at, pvc_created_at, pvc_bound_at,
                    data_dv_created_at, data_dv_ready_at, data_pvc_created_at, data_pvc_bound_at,
                    ssh_ready_at, run_meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def _deleted_vm_names(self, batch_id: str) -> set[str]:
        return {
            r["vm_name"]
            for r in self._conn.execute(
                "SELECT vm_name FROM deleted_vms WHERE batch_id = ?", (batch_id,)
            )
        }

    def _ensure_batch_vm_index(self, batch_id: str) -> None:
        """Backfill batch_vms from manifest once for legacy rows."""
        count = self._conn.execute(
            "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", (batch_id,)
        ).fetchone()["c"]
        if count:
            return
        row = self._conn.execute(
            "SELECT batch_result_id FROM batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if not row or not row["batch_result_id"]:
            return
        bp = self._load_result_payload(row["batch_result_id"])
        if not bp:
            return
        self._replace_batch_vms(batch_id, bp)
        brows = self._conn.execute(
            "SELECT summary_json FROM batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if brows is not None and brows["summary_json"] is None:
            self._conn.execute(
                "UPDATE batches SET summary_json = ? WHERE batch_id = ?",
                (json.dumps(_manifest_summary(bp)), batch_id),
            )
        self._conn.commit()

    _VM_LIST_SORTS = frozenset(
        {
            "vm_name",
            "dv_creation_s",
            "vm_ready_s",
            "vm_provision_s",
            "boot_timestamp",
            "job_stop",
        }
    )

    # One row per VM: its most recent fio/hammerdb result (the "latest job"),
    # newest-first by the same ordering get_vm() uses for a VM's cycles.
    _LATEST_JOB_CTE = """
        WITH latest_job AS (
            SELECT
                COALESCE(vm_name, hostname) AS vm_key,
                result_id, workload_kind, db_engine, status, rc, fio_rc, started_at, stopped_at, metrics_json,
                iops, bw_bytes, error_message,
                ROW_NUMBER() OVER (
                    PARTITION BY COALESCE(vm_name, hostname)
                    ORDER BY COALESCE(stopped_at, started_at, created_at) DESC,
                             cycle DESC, created_at DESC
                ) AS rn
            FROM results
            WHERE batch_id = ? AND record_type IN ('result', 'cycle', 'error', 'event')
                AND rowid <= ?
        )
    """
    _LATEST_JOB_FAILED_CLAUSE = """
        AND (
            (lj.status IS NOT NULL AND lj.status != 'ok')
            OR (COALESCE(lj.rc, lj.fio_rc) IS NOT NULL AND COALESCE(lj.rc, lj.fio_rc) != 0)
        )
    """

    def list_batch_vms(
        self,
        batch_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        sort: str = "vm_name",
        order: str = "asc",
        failed_only: bool = False,
        snapshot: int | None = None,
    ) -> dict[str, Any] | None:
        """Paginated VM rows for a batch (from batch_vms index + live policy/status).

        ``snapshot`` is the value an earlier page returned: job columns, their
        sort order and ``failed_only`` then ignore results ingested since, so
        VMs do not move between pages.
        """
        with self._lock:
            exists = self._conn.execute(
                "SELECT total_vms FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if not exists:
                any_res = self._conn.execute(
                    "SELECT 1 FROM results WHERE batch_id = ? LIMIT 1", (batch_id,)
                ).fetchone()
                if not any_res:
                    return None

            self._ensure_batch_vm_index(batch_id)
            # Merge policy-only / result-only names into the index for complete paging.
            self._sync_extra_vm_names(batch_id)

            if snapshot is None:
                snapshot = self._conn.execute(
                    "SELECT COALESCE(MAX(rowid), 0) AS s FROM results"
                ).fetchone()["s"]

            failed_clause = self._LATEST_JOB_FAILED_CLAUSE if failed_only else ""
            if failed_only:
                total = self._conn.execute(
                    f"""
                    {self._LATEST_JOB_CTE}
                    SELECT COUNT(*) AS c
                    FROM batch_vms b
                    LEFT JOIN latest_job lj ON lj.vm_key = b.vm_name AND lj.rn = 1
                    WHERE b.batch_id = ?
                    {failed_clause}
                    """,
                    (batch_id, snapshot, batch_id),
                ).fetchone()["c"]
            else:
                # Unfiltered: the join can only narrow matches (failed_only), never
                # widen them (lj.rn = 1 is at most one row per vm_key), so the total
                # is just the inventory count -- skip ranking/joining job history for it.
                total = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()["c"]

            lim = max(1, min(int(limit), VM_LIST_PAGE_MAX))
            off = max(0, int(offset))
            sort_key = sort if sort in self._VM_LIST_SORTS else "vm_name"
            sort_dir = "DESC" if str(order).lower() == "desc" else "ASC"
            needs_boot = sort_key in ("vm_ready_s", "vm_provision_s", "boot_timestamp")
            boot_join = """
                LEFT JOIN (
                    SELECT COALESCE(vm_name, hostname) AS vm_name,
                           MIN(boot_timestamp_unix) AS boot_ts
                    FROM results
                    WHERE batch_id = ? AND boot_timestamp_unix IS NOT NULL
                    GROUP BY COALESCE(vm_name, hostname)
                ) boot ON boot.vm_name = b.vm_name
            """ if needs_boot else ""
            if sort_key == "vm_name":
                order_sql = f"b.vm_name {sort_dir}"
            elif sort_key == "job_stop":
                order_sql = (
                    "(lj.stopped_at IS NULL), "
                    f"lj.stopped_at {sort_dir}, b.vm_name ASC"
                )
            elif sort_key == "dv_creation_s":
                order_sql = (
                    "(b.pvc_bound_at IS NULL OR b.dv_created_at IS NULL), "
                    f"(b.pvc_bound_at - b.dv_created_at) {sort_dir}, b.vm_name ASC"
                )
            elif sort_key == "vm_ready_s":
                order_sql = (
                    "(boot.boot_ts IS NULL OR b.dv_created_at IS NULL), "
                    f"(boot.boot_ts - b.dv_created_at) {sort_dir}, b.vm_name ASC"
                )
            elif sort_key == "boot_timestamp":
                order_sql = (
                    "(boot.boot_ts IS NULL), "
                    f"boot.boot_ts {sort_dir}, b.vm_name ASC"
                )
            else:
                order_sql = (
                    "(boot.boot_ts IS NULL OR b.pvc_bound_at IS NULL), "
                    f"(boot.boot_ts - b.pvc_bound_at) {sort_dir}, b.vm_name ASC"
                )
            query_params: list[Any] = [batch_id, snapshot]
            if needs_boot:
                query_params.append(batch_id)
            query_params.append(batch_id)
            query_params.extend([lim, off])
            rows = self._conn.execute(
                f"""
                {self._LATEST_JOB_CTE}
                SELECT b.*,
                       lj.result_id AS lj_result_id,
                       lj.workload_kind AS lj_workload_kind,
                       lj.db_engine AS lj_db_engine,
                       lj.status AS lj_status,
                       lj.rc AS lj_rc,
                       lj.fio_rc AS lj_fio_rc,
                       lj.started_at AS lj_started_at,
                       lj.stopped_at AS lj_stopped_at,
                       lj.metrics_json AS lj_metrics_json,
                       lj.iops AS lj_iops,
                       lj.bw_bytes AS lj_bw_bytes,
                       lj.error_message AS lj_error_message
                FROM batch_vms b
                {boot_join}
                LEFT JOIN latest_job lj ON lj.vm_key = b.vm_name AND lj.rn = 1
                WHERE b.batch_id = ?
                {failed_clause}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                query_params,
            ).fetchall()

            names = [r["vm_name"] for r in rows]
            boots = self._boot_map_for_names(batch_id, names)
            items = []
            now = int(time.time())
            for r in rows:
                name = r["vm_name"]
                lj_rc = r["lj_rc"] if r["lj_rc"] is not None else r["lj_fio_rc"]
                metrics = self._parse_metrics_bag(r["lj_metrics_json"])
                started_at = r["lj_started_at"]
                stopped_at = r["lj_stopped_at"]
                item: dict[str, Any] = {
                    "vm_name": name,
                    "namespace": r["namespace"],
                    "from_metadata": True,
                    "dv_created_at_unix": r["dv_created_at"],
                    "dv_ready_at_unix": r["dv_ready_at"],
                    "pvc_created_at_unix": r["pvc_created_at"],
                    "pvc_bound_at_unix": r["pvc_bound_at"],
                    "data_dv_created_at_unix": r["data_dv_created_at"],
                    "data_dv_ready_at_unix": r["data_dv_ready_at"],
                    "data_pvc_created_at_unix": r["data_pvc_created_at"],
                    "data_pvc_bound_at_unix": r["data_pvc_bound_at"],
                    "ssh_ready_at_unix": r["ssh_ready_at"],
                    "boot_timestamp_unix": boots.get(name),
                    "latest_job_result_id": r["lj_result_id"],
                    "latest_job_type": type_label(r["lj_workload_kind"], r["lj_db_engine"]),
                    "latest_job_status": r["lj_status"],
                    "latest_job_rc": lj_rc,
                    "latest_job_started_at": started_at,
                    "latest_job_stopped_at": stopped_at,
                    "latest_job_duration_s": (
                        (stopped_at - started_at)
                        if started_at is not None and stopped_at is not None
                        else None
                    ),
                    "latest_job_iops": r["lj_iops"] if r["lj_iops"] is not None else metrics.get("iops"),
                    "latest_job_bw_bytes": (
                        r["lj_bw_bytes"] if r["lj_bw_bytes"] is not None else metrics.get("bw_bytes")
                    ),
                    "latest_job_tpm": metrics.get("tpm"),
                    "latest_job_nopm": metrics.get("nopm"),
                    **{f"latest_job_{name}": metrics.get(name) for name in HAMMERDB_LATENCY_METRICS},
                    "latest_job_error_message": r["lj_error_message"],
                }
                pol = self._conn.execute(
                    "SELECT * FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                    (batch_id, name),
                ).fetchone()
                item.update(self._vm_policy_ui_fields(pol, batch_id, name, now))
                if item["ui_status"] == "running" and pol["run_started_at"] is not None:
                    # Show the job in progress, not the previous job's times.
                    item["latest_job_started_at"] = pol["run_started_at"]
                    item["latest_job_stopped_at"] = None
                    item["latest_job_duration_s"] = None
                items.append(item)

            return {
                "batch_id": batch_id,
                "total": total,
                "limit": lim,
                "offset": off,
                "snapshot": snapshot,
                "sort": sort_key,
                "order": sort_dir.lower(),
                "items": items,
            }

    def _sync_extra_vm_names(self, batch_id: str) -> None:
        """Ensure policy/result VMs appear in batch_vms for pagination."""
        existing = {
            r["vm_name"]
            for r in self._conn.execute(
                "SELECT vm_name FROM batch_vms WHERE batch_id = ?", (batch_id,)
            )
        }
        existing |= self._deleted_vm_names(batch_id)
        extras: set[str] = set()
        for r in self._conn.execute(
            "SELECT vm_name FROM vm_policies WHERE batch_id = ?", (batch_id,)
        ):
            if r["vm_name"] and r["vm_name"] not in existing:
                extras.add(r["vm_name"])
        for r in self._conn.execute(
            """
            SELECT DISTINCT COALESCE(vm_name, hostname) AS name
            FROM results
            WHERE batch_id = ?
              AND COALESCE(vm_name, hostname) IS NOT NULL
            """,
            (batch_id,),
        ):
            if r["name"] and r["name"] not in existing:
                extras.add(r["name"])
        if not extras:
            return
        self._conn.executemany(
            """
            INSERT OR IGNORE INTO batch_vms (batch_id, vm_name)
            VALUES (?, ?)
            """,
            [(batch_id, name) for name in extras],
        )
        self._conn.commit()

    def _boot_map_for_names(self, batch_id: str, names: list[str]) -> dict[str, int]:
        if not names:
            return {}
        boots: dict[str, int] = {}
        placeholders = ", ".join("?" for _ in names)
        for r in self._conn.execute(
            f"""
            SELECT COALESCE(vm_name, hostname) AS name, boot_timestamp_unix
            FROM results
            WHERE batch_id = ?
              AND boot_timestamp_unix IS NOT NULL
              AND COALESCE(vm_name, hostname) IN ({placeholders})
            ORDER BY reported_at ASC, created_at ASC
            """,
            [batch_id, *names],
        ):
            name = r["name"]
            if name and name not in boots:
                boots[name] = int(r["boot_timestamp_unix"])
        return boots

    # fio/hammerdb guests POST once and exit -- they do not poll GET /v1/policy
    # (legacy; see docs) -- so last_poll_at/last_status_at only ever advance at
    # ingest time. "stale" must therefore only fire while the policy still
    # expects further contact (forever / count-with-remaining); otherwise every
    # VM that finished more than _STALE_AFTER_S ago would wrongly read "stale"
    # forever instead of "idle".
    _STALE_AFTER_S = 120

    def _policy_ui_status(self, p: dict[str, Any], now: int) -> str:
        if p.get("agent_state") in ("running", "ready"):
            return p["agent_state"]
        if p.get("agent_state") == "error":
            return "error"
        expects_more = p["mode"] == "forever" or (p["mode"] == "count" and p["remaining"] > 0)
        if expects_more:
            last = p.get("last_poll_at") or p.get("last_status_at")
            if last and (now - int(last)) > self._STALE_AFTER_S:
                return "stale"
            return "queued"
        return "idle"

    def _vm_policy_ui_fields(
        self,
        pol: sqlite3.Row | None,
        batch_id: str,
        name: str,
        now: int,
    ) -> dict[str, Any]:
        if pol:
            p = self._policy_row_to_dict(pol, batch_id, name)
            ui_status = self._policy_ui_status(p, now)
            return {
                "policy_mode": p["mode"],
                "policy_remaining": p["remaining"],
                "agent_state": p.get("agent_state"),
                "last_poll_at": p.get("last_poll_at"),
                "vmi_phase": p.get("vmi_phase"),
                "ui_status": ui_status,
            }
        return {
            "policy_mode": None,
            "policy_remaining": None,
            "agent_state": None,
            "last_poll_at": None,
            "vmi_phase": None,
            "ui_status": "waiting",
        }

    def _vms_for_batch(
        self, batch_id: str, batch_payload: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        named: dict[str, dict[str, Any]] = {}

        if batch_payload and isinstance(batch_payload.get("vms"), list):
            for entry in batch_payload["vms"]:
                entry_s = str(entry)
                ns, _, name = entry_s.partition("/")
                if not name:
                    name = entry_s
                    ns = ""
                named[name] = {
                    "vm_name": name,
                    "namespace": ns or None,
                    "from_metadata": True,
                    "cycle_count": 0,
                    "last_stopped_at": None,
                    "latest_iops": None,
                    "latest_bw_bytes": None,
                    "boot_timestamp_unix": None,
                    "dv_created_at_unix": None,
                    "dv_ready_at_unix": None,
                    "pvc_created_at_unix": None,
                    "pvc_bound_at_unix": None,
                    "data_dv_created_at_unix": None,
                    "data_dv_ready_at_unix": None,
                    "data_pvc_created_at_unix": None,
                    "data_pvc_bound_at_unix": None,
                    "cpu_count": None,
                    "mem_total_kb": None,
                    "os_release": None,
                    "kernel_version": None,
                    "hostname": None,
                }

        # batch_vms persists across every manifest posted under this batch_id
        # (unlike batch_payload, which only ever holds the latest one), so a
        # batch_id reused across runs with different --basename values still
        # lists every run's VMs here even before any of them report a result.
        for r in self._conn.execute(
            "SELECT vm_name, namespace FROM batch_vms WHERE batch_id = ?", (batch_id,)
        ):
            name = r["vm_name"]
            if name and name not in named:
                named[name] = {
                    "vm_name": name,
                    "namespace": r["namespace"],
                    "from_metadata": False,
                    "cycle_count": 0,
                    "last_stopped_at": None,
                    "latest_iops": None,
                    "latest_bw_bytes": None,
                    "boot_timestamp_unix": None,
                    "cpu_count": None,
                    "mem_total_kb": None,
                    "os_release": None,
                    "kernel_version": None,
                    "hostname": None,
                }

        for r in self._conn.execute(
            "SELECT vm_name FROM vm_policies WHERE batch_id = ?", (batch_id,)
        ):
            name = r["vm_name"]
            if name and name not in named:
                named[name] = {
                    "vm_name": name,
                    "namespace": None,
                    "from_metadata": False,
                    "cycle_count": 0,
                    "last_stopped_at": None,
                    "latest_iops": None,
                    "latest_bw_bytes": None,
                    "boot_timestamp_unix": None,
                    "cpu_count": None,
                    "mem_total_kb": None,
                    "os_release": None,
                    "kernel_version": None,
                    "hostname": None,
                }

        rows = self._conn.execute(
            """
            SELECT *
            FROM results
            WHERE batch_id = ? AND record_type IN ('result', 'cycle')
            ORDER BY stopped_at ASC, cycle ASC
            """,
            (batch_id,),
        ).fetchall()
        for r in rows:
            name = r["vm_name"] or r["hostname"] or "unknown"
            cur = named.get(name) or {
                "vm_name": name,
                "namespace": None,
                "from_metadata": False,
                "cycle_count": 0,
                "last_stopped_at": None,
                "latest_iops": None,
                "latest_bw_bytes": None,
                "boot_timestamp_unix": None,
                "cpu_count": None,
                "mem_total_kb": None,
                "os_release": None,
                "kernel_version": None,
                "hostname": None,
            }
            cur["cycle_count"] = int(cur["cycle_count"]) + 1
            cur["hostname"] = r["hostname"] or cur.get("hostname")
            cur["boot_timestamp_unix"] = r["boot_timestamp_unix"] or cur.get(
                "boot_timestamp_unix"
            )
            cur["cpu_count"] = r["cpu_count"] if r["cpu_count"] is not None else cur.get("cpu_count")
            cur["mem_total_kb"] = (
                r["mem_total_kb"] if r["mem_total_kb"] is not None else cur.get("mem_total_kb")
            )
            cur["os_release"] = r["os_release"] if r["os_release"] is not None else cur.get("os_release")
            cur["kernel_version"] = (
                r["kernel_version"] if r["kernel_version"] is not None else cur.get("kernel_version")
            )
            cur["last_stopped_at"] = r["stopped_at"] or r["started_at"] or cur.get(
                "last_stopped_at"
            )
            cur["latest_iops"] = r["iops"] if r["iops"] is not None else cur.get("latest_iops")
            cur["latest_bw_bytes"] = (
                r["bw_bytes"] if r["bw_bytes"] is not None else cur.get("latest_bw_bytes")
            )
            named[name] = cur

        # Boot heartbeats (shared across workloads) fill boot_timestamp when no result yet.
        for r in self._conn.execute(
            """
            SELECT vm_name, hostname, boot_timestamp_unix,
                   cpu_count, mem_total_kb, os_release, kernel_version
            FROM results
            WHERE batch_id = ?
              AND record_type IN ('heartbeat', 'status')
            ORDER BY reported_at ASC, created_at ASC
            """,
            (batch_id,),
        ):
            name = r["vm_name"] or r["hostname"] or "unknown"
            cur = named.get(name) or {
                "vm_name": name,
                "namespace": None,
                "from_metadata": False,
                "cycle_count": 0,
                "last_stopped_at": None,
                "latest_iops": None,
                "latest_bw_bytes": None,
                "boot_timestamp_unix": None,
                "cpu_count": None,
                "mem_total_kb": None,
                "os_release": None,
                "kernel_version": None,
                "hostname": None,
            }
            cur["hostname"] = r["hostname"] or cur.get("hostname")
            if cur.get("boot_timestamp_unix") is None and r["boot_timestamp_unix"] is not None:
                cur["boot_timestamp_unix"] = r["boot_timestamp_unix"]
            # Fallback only: a workload result reporting these (set above) stays
            # authoritative over the boot heartbeat's earlier snapshot.
            if cur.get("cpu_count") is None and r["cpu_count"] is not None:
                cur["cpu_count"] = r["cpu_count"]
            if cur.get("mem_total_kb") is None and r["mem_total_kb"] is not None:
                cur["mem_total_kb"] = r["mem_total_kb"]
            if not cur.get("os_release") and r["os_release"]:
                cur["os_release"] = r["os_release"]
            if not cur.get("kernel_version") and r["kernel_version"]:
                cur["kernel_version"] = r["kernel_version"]
            named[name] = cur

        batch_dv_unix = (
            _payload_unix(batch_payload, "dv_created_at") if batch_payload else None
        )
        batch_dv_ready_unix = (
            _payload_unix(batch_payload, "dv_ready_at") if batch_payload else None
        )
        batch_pvc_unix = (
            _payload_unix(batch_payload, "pvc_created_at") if batch_payload else None
        )
        batch_pvc_bound_unix = None
        batch_base_dv_unix = None
        batch_base_dv_ready_unix = None
        batch_base_dv_bound_unix = None
        batch_snapshot_unix = None
        batch_snapshot_ready_unix = None
        if batch_payload:
            batch_pvc_bound_unix = _payload_unix(batch_payload, "pvc_bound_at") or _payload_unix(
                batch_payload, "dv_bound_at"
            )
            batch_base_dv_unix = _payload_unix(batch_payload, "base_dv_created_at")
            batch_base_dv_ready_unix = _payload_unix(batch_payload, "base_dv_ready_at")
            batch_base_dv_bound_unix = _payload_unix(batch_payload, "base_dv_bound_at")
            batch_snapshot_unix = _payload_unix(batch_payload, "snapshot_created_at")
            batch_snapshot_ready_unix = _payload_unix(batch_payload, "snapshot_ready_at")

        def _unix_map(key: str) -> dict[str, int]:
            out: dict[str, int] = {}
            if not batch_payload or not isinstance(batch_payload.get(key), dict):
                return out
            for map_key, val in batch_payload[key].items():
                parsed = _coerce_unix(val)
                if parsed is not None:
                    out[str(map_key)] = parsed
            return out

        vm_dv_map = _unix_map("vm_dv_created")
        vm_dv_ready_map = _unix_map("vm_dv_ready")
        vm_pvc_map = _unix_map("vm_pvc_created")
        vm_pvc_bound_map = _unix_map("vm_pvc_bound")
        if not vm_pvc_bound_map:
            vm_pvc_bound_map = _unix_map("vm_dv_bound")
        vm_data_dv_map = _unix_map("vm_data_dv_created")
        vm_data_dv_ready_map = _unix_map("vm_data_dv_ready")
        vm_data_pvc_map = _unix_map("vm_data_pvc_created")
        vm_data_pvc_bound_map = _unix_map("vm_data_pvc_bound")
        if not vm_data_pvc_bound_map:
            vm_data_pvc_bound_map = _unix_map("vm_data_dv_bound")
        vm_ssh_ready_map = _unix_map("vm_ssh_ready")
        batch_ssh_ready_unix = (
            _payload_unix(batch_payload, "ssh_ready_at") if batch_payload else None
        )

        for name, cur in named.items():
            cur["base_dv_created_at_unix"] = batch_base_dv_unix
            cur["base_dv_ready_at_unix"] = batch_base_dv_ready_unix
            cur["base_dv_bound_at_unix"] = batch_base_dv_bound_unix
            cur["snapshot_created_at_unix"] = batch_snapshot_unix
            cur["snapshot_ready_at_unix"] = batch_snapshot_ready_unix
            cur["dv_created_at_unix"] = vm_dv_map.get(name)
            cur["dv_ready_at_unix"] = vm_dv_ready_map.get(name, batch_dv_ready_unix)
            cur["pvc_created_at_unix"] = vm_pvc_map.get(name, batch_pvc_unix)
            cur["pvc_bound_at_unix"] = vm_pvc_bound_map.get(name, batch_pvc_bound_unix)
            cur["data_dv_created_at_unix"] = vm_data_dv_map.get(name)
            cur["data_dv_ready_at_unix"] = vm_data_dv_ready_map.get(name)
            cur["data_pvc_created_at_unix"] = vm_data_pvc_map.get(name)
            cur["data_pvc_bound_at_unix"] = vm_data_pvc_bound_map.get(name)
            cur["ssh_ready_at_unix"] = vm_ssh_ready_map.get(name, batch_ssh_ready_unix)

        # Attach policy / agent status for each VM
        now = int(time.time())
        for name, cur in named.items():
            pol = self._conn.execute(
                "SELECT * FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                (batch_id, name),
            ).fetchone()
            if pol:
                p = self._policy_row_to_dict(pol, batch_id, name)
                cur["policy_mode"] = p["mode"]
                cur["policy_remaining"] = p["remaining"]
                cur["agent_state"] = p.get("agent_state")
                cur["last_poll_at"] = p.get("last_poll_at")
                cur["vmi_phase"] = p.get("vmi_phase")
                cur["ui_status"] = self._policy_ui_status(p, now)
            else:
                cur["policy_mode"] = None
                cur["policy_remaining"] = None
                cur["agent_state"] = None
                cur["last_poll_at"] = None
                cur["vmi_phase"] = None
                cur["ui_status"] = "waiting"

        return sorted(named.values(), key=lambda x: x["vm_name"])

    def _vm_summary(self, vms: list[dict[str, Any]], total_vms: int | None) -> dict[str, Any]:
        counts = {
            "configured": int(total_vms) if total_vms is not None else len(vms),
            "checked_in": 0,
            "idle": 0,
            "running": 0,
            "ready": 0,
            "queued": 0,
            "waiting": 0,
            "error": 0,
            "stale": 0,
            "vmi_running": None,
        }
        vmi_known = 0
        vmi_running = 0
        for v in vms:
            st = v.get("ui_status") or "waiting"
            if st in counts:
                counts[st] += 1
            if st != "waiting":
                counts["checked_in"] += 1
            phase = v.get("vmi_phase")
            if phase:
                vmi_known += 1
                if str(phase).strip().lower() == "running":
                    vmi_running += 1
        if vmi_known:
            counts["vmi_running"] = vmi_running
        return counts

    def get_vm(self, batch_id: str, vm_name: str) -> dict[str, Any] | None:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT *
                FROM results
                WHERE batch_id = ? AND record_type IN ('result', 'cycle', 'error', 'event')
                  AND (vm_name = ? OR hostname = ?)
                ORDER BY COALESCE(stopped_at, started_at, created_at) DESC,
                         cycle DESC, created_at DESC
                """,
                (batch_id, vm_name, vm_name),
            ).fetchall()
            batch = self._conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if not rows and not batch:
                any_res = self._conn.execute(
                    "SELECT 1 FROM results WHERE batch_id = ? LIMIT 1", (batch_id,)
                ).fetchone()
                if not any_res:
                    return None

            cycles = []
            identity: dict[str, Any] = {"vm_name": vm_name, "batch_id": batch_id}
            # Rows are newest-first: keep the FIRST non-null value per identity
            # field so a VM resize is reflected -- older rows must not overwrite
            # the newest sizing.
            for r in rows:
                if not identity.get("hostname") and r["hostname"]:
                    identity["hostname"] = r["hostname"]
                if identity.get("cpu_count") is None and r["cpu_count"] is not None:
                    identity["cpu_count"] = r["cpu_count"]
                if identity.get("mem_total_kb") is None and r["mem_total_kb"] is not None:
                    identity["mem_total_kb"] = r["mem_total_kb"]
                if not identity.get("os_release") and r["os_release"]:
                    identity["os_release"] = r["os_release"]
                if not identity.get("kernel_version") and r["kernel_version"]:
                    identity["kernel_version"] = r["kernel_version"]
                if not identity.get("boot_timestamp_unix") and r["boot_timestamp_unix"]:
                    identity["boot_timestamp_unix"] = r["boot_timestamp_unix"]
                metrics: dict[str, float] = {}
                raw_metrics = r["metrics_json"] if "metrics_json" in r.keys() else None
                if raw_metrics:
                    try:
                        bag = json.loads(raw_metrics)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        bag = None
                    if isinstance(bag, dict):
                        for k, v in bag.items():
                            try:
                                num = float(v)
                            except (TypeError, ValueError):
                                continue
                            if math.isfinite(num):
                                metrics[str(k)] = num
                rc = r["rc"] if "rc" in r.keys() and r["rc"] is not None else r["fio_rc"]
                cycles.append(
                    {
                        "result_id": r["result_id"],
                        "record_type": r["record_type"],
                        "workload_kind": type_label(r["workload_kind"], r["db_engine"]),
                        "cycle": r["cycle"],
                        "started_at": r["started_at"],
                        "stopped_at": r["stopped_at"],
                        "duration_s": (
                            (r["stopped_at"] - r["started_at"])
                            if r["started_at"] is not None and r["stopped_at"] is not None
                            else None
                        ),
                        "rc": rc,
                        "fio_rc": r["fio_rc"],
                        "status": r["status"] if "status" in r.keys() else None,
                        "error_message": r["error_message"]
                        if "error_message" in r.keys()
                        else None,
                        "iops": r["iops"]
                        if r["iops"] is not None
                        else metrics.get("iops"),
                        "bw_bytes": r["bw_bytes"]
                        if r["bw_bytes"] is not None
                        else metrics.get("bw_bytes"),
                        "lat_ns": r["lat_ns"]
                        if r["lat_ns"] is not None
                        else metrics.get("lat_ns"),
                        "tpm": metrics.get("tpm"),
                        "nopm": metrics.get("nopm"),
                        "neword_p95_ms": metrics.get("neword_p95_ms"),
                        "neword_p99_ms": metrics.get("neword_p99_ms"),
                        "metrics": metrics,
                        "fingerprint": r["fingerprint"],
                        "reported_at": r["reported_at"],
                    }
                )

            if not all(
                identity.get(k) for k in ("cpu_count", "mem_total_kb", "os_release", "kernel_version")
            ) or identity.get("boot_timestamp_unix") is None:
                # Fallback only: a workload result reporting these (collected above)
                # stays authoritative over the boot heartbeat's earlier snapshot. Scan
                # every heartbeat row (not just the first) since the host-heartbeat
                # interface allows sparse records -- the earliest one received may
                # lack fields a later one reports.
                for hb in self._conn.execute(
                    """
                    SELECT boot_timestamp_unix, hostname,
                           cpu_count, mem_total_kb, os_release, kernel_version
                    FROM results
                    WHERE batch_id = ?
                      AND record_type IN ('heartbeat', 'status')
                      AND (vm_name = ? OR hostname = ?)
                    ORDER BY reported_at ASC, created_at ASC
                    """,
                    (batch_id, vm_name, vm_name),
                ):
                    if identity.get("boot_timestamp_unix") is None and hb["boot_timestamp_unix"] is not None:
                        identity["boot_timestamp_unix"] = hb["boot_timestamp_unix"]
                    if not identity.get("hostname") and hb["hostname"]:
                        identity["hostname"] = hb["hostname"]
                    if identity.get("cpu_count") is None and hb["cpu_count"] is not None:
                        identity["cpu_count"] = hb["cpu_count"]
                    if identity.get("mem_total_kb") is None and hb["mem_total_kb"] is not None:
                        identity["mem_total_kb"] = hb["mem_total_kb"]
                    if not identity.get("os_release") and hb["os_release"]:
                        identity["os_release"] = hb["os_release"]
                    if not identity.get("kernel_version") and hb["kernel_version"]:
                        identity["kernel_version"] = hb["kernel_version"]

            first_report = min((c["reported_at"] for c in cycles if c.get("reported_at")), default=None)
            boot = identity.get("boot_timestamp_unix")
            identity["first_report_lag_s"] = (
                (first_report - boot) if first_report is not None and boot is not None else None
            )
            policy = self.get_policy(batch_id, vm_name)
            return {
                "identity": identity,
                "cycles": cycles,
                "cycle_count": len(cycles),
                "policy": policy,
                "vstorm_run": self._vm_run_settings(batch_id, vm_name),
            }

    def list_results(
        self,
        batch_id: str,
        *,
        vm: str | None = None,
        record_type: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            clauses = ["batch_id = ?"]
            args: list[Any] = [batch_id]
            if vm:
                clauses.append("(vm_name = ? OR hostname = ?)")
                args.extend([vm, vm])
            if record_type:
                rt = _normalize_record_type(str(record_type))
                aliases = {
                    "manifest": ("manifest", "batch"),
                    "result": ("result", "cycle"),
                    "error": ("error", "event"),
                    "heartbeat": ("heartbeat", "status"),
                }.get(rt, (rt,))
                placeholders = ", ".join("?" for _ in aliases)
                clauses.append(f"record_type IN ({placeholders})")
                args.extend(aliases)
            where = " AND ".join(clauses)
            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM results WHERE {where}", args
            ).fetchone()["c"]
            rows = self._conn.execute(
                f"""
                SELECT result_id, batch_id, source, workload_kind, record_type, hostname, vm_name,
                       cycle, started_at, stopped_at, reported_at, iops, bw_bytes, lat_ns,
                       fio_rc, status, error_message
                FROM results
                WHERE {where}
                ORDER BY reported_at DESC, created_at DESC
                LIMIT ? OFFSET ?
                """,
                [*args, limit, offset],
            ).fetchall()
            return {"total": total, "limit": limit, "offset": offset, "items": [dict(r) for r in rows]}

    def _vm_run_settings(self, batch_id: str, vm_name: str | None) -> dict[str, Any] | None:
        """Namespace plus the vstorm run settings stored for this VM (caller holds
        the lock); None when the VM is not in the batch index."""
        if not vm_name:
            return None
        vrow = self._conn.execute(
            "SELECT namespace, run_meta_json FROM batch_vms WHERE batch_id = ? AND vm_name = ?",
            (batch_id, vm_name),
        ).fetchone()
        if not vrow:
            return None
        run: dict[str, Any] = {"namespace": vrow["namespace"]}
        if vrow["run_meta_json"]:
            loaded = json.loads(vrow["run_meta_json"])
            # Rows stored before the column held all settings are a bare cmdline list.
            run.update(loaded if isinstance(loaded, dict) else {"cmdline": loaded})
        return run

    def get_result(self, batch_id: str, result_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM results WHERE batch_id = ? AND result_id = ?",
                (batch_id, result_id),
            ).fetchone()
            if not row:
                return None
            payload = self._load_result_payload(result_id)
            meta = dict(row)
            vstorm_run = self._vm_run_settings(batch_id, meta.get("vm_name"))
            return {"meta": meta, "payload": payload, "vstorm_run": vstorm_run}

    def _result_filter_clauses(
        self,
        batch_id: str,
        *,
        vm: str | None = None,
        record_type: str | None = None,
    ) -> tuple[str, list[Any]]:
        """Shared WHERE clause + args for result filters (vm, record_type)."""
        clauses = ["batch_id = ?"]
        args: list[Any] = [batch_id]
        if vm:
            clauses.append("(vm_name = ? OR hostname = ?)")
            args.extend([vm, vm])
        if record_type:
            rt = _normalize_record_type(str(record_type))
            aliases = {
                "manifest": ("manifest", "batch"),
                "result": ("result", "cycle"),
                "error": ("error", "event"),
                "heartbeat": ("heartbeat", "status"),
            }.get(rt, (rt,))
            placeholders = ", ".join("?" for _ in aliases)
            clauses.append(f"record_type IN ({placeholders})")
            args.extend(aliases)
        return " AND ".join(clauses), args

    def export_result_payloads(
        self,
        batch_id: str,
        *,
        vm: str | None = None,
        record_type: str | None = None,
        cap: int = RESULTS_EXPORT_MAX,
    ) -> list[dict[str, Any]]:
        """Stored payloads for a bulk export, selected and loaded under one lock.

        Selecting and loading atomically (vs a separate count + fetch) prevents a
        concurrent ingest from slipping the result set past `cap` between the two
        steps. Selects at most `cap + 1` rows: raises ExportTooLarge if more than
        `cap` match (reject rather than silently truncate), and ExportPayloadMissing
        if a matching row's payload file is gone (never drop a record from a
        "successful" export). Returns full stored JSON in chronological order.
        """
        with self._lock:
            where, args = self._result_filter_clauses(
                batch_id, vm=vm, record_type=record_type
            )
            rows = self._conn.execute(
                f"""
                SELECT result_id FROM results WHERE {where}
                ORDER BY reported_at ASC, created_at ASC
                LIMIT ?
                """,
                [*args, max(0, int(cap)) + 1],
            ).fetchall()
            if len(rows) > cap:
                raise ExportTooLarge(len(rows))
            payloads: list[dict[str, Any]] = []
            for r in rows:
                p = self._load_result_payload(r["result_id"])
                if p is None:
                    raise ExportPayloadMissing(r["result_id"])
                payloads.append(p)
            return payloads

    def _load_result_payload(self, result_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT file_path FROM results WHERE result_id = ?", (result_id,)
        ).fetchone()
        if not row:
            return None
        path = self.data_dir / row["file_path"]
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def patch_batch(self, batch_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT batch_id FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if not row:
                # create shell row if cycles exist
                any_res = self._conn.execute(
                    "SELECT 1 FROM results WHERE batch_id = ? LIMIT 1", (batch_id,)
                ).fetchone()
                if not any_res:
                    return None
                self._conn.execute(
                    "INSERT INTO batches (batch_id, updated_at) VALUES (?, ?)",
                    (batch_id, int(time.time())),
                )

            fields = []
            args: list[Any] = []
            if "label" in body:
                fields.append("label = ?")
                args.append(body.get("label"))
            if "notes" in body:
                fields.append("notes = ?")
                args.append(body.get("notes"))
            if "archived" in body:
                fields.append("archived = ?")
                args.append(1 if body.get("archived") else 0)
            if not fields:
                raise ValueError("no patchable fields (label, notes, archived)")
            fields.append("updated_at = ?")
            args.append(int(time.time()))
            args.append(batch_id)
            self._conn.execute(
                f"UPDATE batches SET {', '.join(fields)} WHERE batch_id = ?",
                args,
            )
            self._conn.commit()
        return self.get_batch(batch_id)

    # Delay between releasing a start gate and the common start time. Must exceed
    # the guests' poll interval so every waiting VM learns the time before it.
    _GATE_START_DELAY_S = 30

    def _track_job_start(
        self, batch_id: str, vm_name: str, agent_state: str, payload: dict[str, Any]
    ) -> None:
        """Record gate arrival and measured-job start from a guest heartbeat."""
        started = _payload_unix(payload, "job_started_at")
        with self._lock:
            if agent_state == "ready":
                self._conn.execute(
                    "UPDATE batches SET gate_first_ready_at = ?"
                    " WHERE batch_id = ? AND gate_first_ready_at IS NULL",
                    (int(time.time()), batch_id),
                )
            if started is not None or agent_state in ("ready", "booted"):
                gate = payload.get("start_gate")
                self._conn.execute(
                    "UPDATE vm_policies SET run_started_at = ?, start_gate = ?"
                    " WHERE batch_id = ? AND vm_name = ?",
                    (started, str(gate) if gate else None, batch_id, vm_name),
                )
            self._conn.commit()

    def gate_summary(self, batch_id: str) -> dict[str, Any] | None:
        """Gate and job-start state for the run page; None for ungated batches.

        Read-only: unlike get_gate it never releases the gate.
        """
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT total_vms, gate_start_at, gate_first_ready_at"
                " FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if not row or (
                row["gate_start_at"] is None and row["gate_first_ready_at"] is None
            ):
                return None
            vms = self._conn.execute(
                "SELECT agent_state, run_started_at, start_gate FROM vm_policies"
                " WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
        starts = [r["run_started_at"] for r in vms if r["run_started_at"] is not None]
        return {
            "now": now,
            "total": row["total_vms"],
            "released": row["gate_start_at"] is not None,
            "start_at": row["gate_start_at"],
            "first_ready_at": row["gate_first_ready_at"],
            "ready": sum(r["agent_state"] == "ready" for r in vms),
            "failed": sum(r["agent_state"] == "error" for r in vms),
            "running": sum(
                r["agent_state"] == "running" and r["run_started_at"] is not None
                for r in vms
            ),
            "started": len(starts),
            "first_start_at": min(starts) if starts else None,
            "spread_s": max(starts) - min(starts) if starts else None,
            "unsynchronized": sum(r["start_gate"] == "unsynchronized" for r in vms),
        }

    def get_gate(self, batch_id: str, *, release: bool = False) -> dict[str, Any]:
        """Start-gate state for a batch.

        The gate releases once every VM in the manifest has either reported
        ready or failed its setup (at least one ready), or when *release* is
        set. The start time is then fixed for the batch.
        """
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT total_vms, gate_start_at FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            total = row["total_vms"] if row else None
            start_at = row["gate_start_at"] if row else None
            states = {
                str(r["vm_name"]): r["agent_state"]
                for r in self._conn.execute(
                    "SELECT vm_name, agent_state FROM vm_policies WHERE batch_id = ?",
                    (batch_id,),
                )
            }
            ready = {n for n, s in states.items() if s == "ready"}
            failed = {n for n, s in states.items() if s == "error"}
            failed.update(
                str(r["vm_name"])
                for r in self._conn.execute(
                    "SELECT vm_name FROM results WHERE batch_id = ?"
                    " AND status = 'setup_error' AND vm_name IS NOT NULL",
                    (batch_id,),
                )
            )
            failed -= ready
            complete = bool(total and ready and len(ready) + len(failed) >= total)
            if start_at is None and (release or complete):
                start_at = now + self._GATE_START_DELAY_S
                self._conn.execute(
                    """
                    INSERT INTO batches (batch_id, gate_start_at, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(batch_id) DO UPDATE SET gate_start_at=excluded.gate_start_at
                    """,
                    (batch_id, start_at, now),
                )
                self._conn.commit()
        released = start_at is not None
        return {
            "batch_id": batch_id,
            "released": released,
            "start_at": start_at,
            "wait_s": max(0, start_at - now) if released else None,
            "ready": len(ready),
            "failed": len(failed),
            "total": total,
        }

    def delete_batch(self, batch_id: str) -> bool:
        with self._lock:
            rows = self._conn.execute(
                "SELECT result_id FROM results WHERE batch_id = ?", (batch_id,)
            ).fetchall()
            if not rows and not self._conn.execute(
                "SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone():
                return False
            self._conn.execute("DELETE FROM results WHERE batch_id = ?", (batch_id,))
            self._conn.execute("DELETE FROM batches WHERE batch_id = ?", (batch_id,))
            self._conn.execute("DELETE FROM vm_policies WHERE batch_id = ?", (batch_id,))
            self._conn.execute("DELETE FROM batch_vms WHERE batch_id = ?", (batch_id,))
            self._conn.execute("DELETE FROM deleted_vms WHERE batch_id = ?", (batch_id,))
            self._conn.commit()
        batch_dir = self.results_dir / _safe_name(batch_id)
        if batch_dir.is_dir():
            shutil.rmtree(batch_dir)
        return True

    def delete_result(self, batch_id: str, result_id: str) -> bool:
        """Delete one stored job/error result row and its payload file.

        Refuses to delete manifest/heartbeat records (those are not Jobs-table
        entries). Deletes the payload file BEFORE the row: if unlink raises
        (e.g. EACCES) the API returns 500 while the row still exists, so a
        retry can re-run the cleanup instead of 404ing with an orphaned file.
        An already-missing payload counts as cleaned up. Refreshes denormalized
        batch list stats afterward.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT file_path, record_type FROM results
                WHERE batch_id = ? AND result_id = ?
                """,
                (batch_id, result_id),
            ).fetchone()
            if not row:
                return False
            rt = _normalize_record_type(str(row["record_type"] or ""))
            if rt in ("manifest", "heartbeat"):
                raise ValueError(f"refusing to delete {rt} record")
            file_path = row["file_path"]
            if file_path:
                path = (self.data_dir / file_path).resolve()
                try:
                    path.relative_to(self.data_dir.resolve())
                except ValueError:
                    pass  # outside the data dir: not ours to delete
                else:
                    # OSError propagates: the row survives for a retry.
                    path.unlink(missing_ok=True)
            self._conn.execute(
                "DELETE FROM results WHERE batch_id = ? AND result_id = ?",
                (batch_id, result_id),
            )
            self._conn.execute(
                """
                UPDATE batches SET batch_result_id = NULL
                WHERE batch_id = ? AND batch_result_id = ?
                """,
                (batch_id, result_id),
            )
            self._conn.commit()

        self._refresh_batch_list_stats(batch_id)
        return True

    def delete_vm(self, batch_id: str, vm_name: str) -> bool:
        """Delete one VM's stored results, payload files, policy and index row.

        Returns False when the batch has no such VM. Rows are deleted and
        committed first, then payload files are unlinked best-effort, so a
        failed unlink can never leave rows pointing at missing files. The name
        is recorded in deleted_vms so heartbeat rows and the kept manifest do
        not bring the VM back; new cycle data for the name clears that record.
        Manifest/heartbeat records are batch-level and are kept.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT result_id, file_path, record_type FROM results
                WHERE batch_id = ? AND COALESCE(vm_name, hostname) = ?
                """,
                (batch_id, vm_name),
            ).fetchall()
            known = self._conn.execute(
                """
                SELECT 1 FROM batch_vms WHERE batch_id = ? AND vm_name = ?
                UNION ALL
                SELECT 1 FROM vm_policies WHERE batch_id = ? AND vm_name = ?
                """,
                (batch_id, vm_name, batch_id, vm_name),
            ).fetchone()
            owned = [
                r for r in rows
                if _normalize_record_type(str(r["record_type"] or ""))
                not in ("manifest", "heartbeat")
            ]
            if not owned and not known:
                return False
            root = self.data_dir.resolve()
            doomed = []
            paths = []
            for row in rows:
                rt = _normalize_record_type(str(row["record_type"] or ""))
                if rt in ("manifest", "heartbeat"):
                    continue
                if row["file_path"]:
                    path = (self.data_dir / row["file_path"]).resolve()
                    try:
                        path.relative_to(root)
                    except ValueError:
                        pass  # outside the data dir: not ours to delete
                    else:
                        paths.append(path)
                doomed.append(row["result_id"])
            self._conn.executemany(
                "DELETE FROM results WHERE batch_id = ? AND result_id = ?",
                [(batch_id, rid) for rid in doomed],
            )
            self._conn.executemany(
                """
                UPDATE batches SET batch_result_id = NULL
                WHERE batch_id = ? AND batch_result_id = ?
                """,
                [(batch_id, rid) for rid in doomed],
            )
            self._conn.execute(
                "DELETE FROM vm_policies WHERE batch_id = ? AND vm_name = ?",
                (batch_id, vm_name),
            )
            self._conn.execute(
                "DELETE FROM batch_vms WHERE batch_id = ? AND vm_name = ?",
                (batch_id, vm_name),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO deleted_vms (batch_id, vm_name) VALUES (?, ?)",
                (batch_id, vm_name),
            )
            self._conn.commit()
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass  # row is gone; an orphaned file is harmless

        self._refresh_batch_list_stats(batch_id)
        return True


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "unknown"


class App:
    def __init__(self, store: Store, token: str | None) -> None:
        self.store = store
        self.token = token


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _check_auth(self) -> bool:
            if not app.token:
                return True
            auth = self.headers.get("Authorization", "")
            if auth == f"Bearer {app.token}":
                return True
            # Allow static UI without token when browsing locally; API still gated.
            # If token set, require it for all API paths.
            self._json(401, {"error": "unauthorized"})
            return False

        def _cors_headers(self) -> None:
            """Allow standalone dashboard origins to call this API (lab use)."""
            origin = (self.headers.get("Origin") or "").strip()
            self.send_header(
                "Access-Control-Allow-Origin", origin if origin else "*"
            )
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Methods",
                "GET, POST, PUT, PATCH, DELETE, OPTIONS",
            )
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Accept",
            )
            self.send_header("Access-Control-Max-Age", "86400")

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON object required")
            return data

        def _json(self, status: int, body: Any) -> None:
            data = json.dumps(body, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._cors_headers()
            self.end_headers()
            self.wfile.write(data)

        def _bytes(
            self,
            status: int,
            data: bytes,
            content_type: str,
            *,
            cache_control: str | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            self._cors_headers()
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)

            if path == "/healthz":
                self._json(200, {"ok": True})
                return

            if path.startswith("/v1/"):
                if not self._check_auth():
                    return
                self._handle_api_get(path, qs)
                return

            self._serve_static(path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if not self._check_auth():
                return
            if path == "/v1/results":
                try:
                    payload = self._read_json()
                    result = app.store.ingest(payload)
                    self._json(201, result)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except json.JSONDecodeError as exc:
                    self._json(400, {"error": f"invalid JSON: {exc}"})
                except Exception as exc:  # noqa: BLE001
                    self._json(500, {"error": str(exc)})
                return

            if path == "/v1/gate/release":
                batch_id = (parse_qs(parsed.query).get("batch_id") or [None])[0]
                if not batch_id:
                    self._json(400, {"error": "batch_id is required"})
                    return
                self._json(200, app.store.get_gate(batch_id, release=True))
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/policy", path)
            if m:
                try:
                    body = self._read_json()
                    mode = str(body.get("mode") or "")
                    remaining = body.get("remaining")
                    if remaining is not None:
                        remaining = int(remaining)
                    result = app.store.set_batch_policy(
                        m.group(1),
                        mode=mode,
                        remaining=remaining,
                        vm_names=body.get("vm_names"),
                    )
                    self._json(200, result)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except json.JSONDecodeError as exc:
                    self._json(400, {"error": f"invalid JSON: {exc}"})
                except Exception as exc:  # noqa: BLE001
                    self._json(500, {"error": str(exc)})
                return

            self._json(404, {"error": "not found"})

        def do_PUT(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            m = re.fullmatch(r"/v1/batches/([^/]+)/vms/([^/]+)/policy", path)
            if not m:
                self._json(404, {"error": "not found"})
                return
            try:
                body = self._read_json()
                mode = str(body.get("mode") or "")
                remaining = body.get("remaining")
                if remaining is not None:
                    remaining = int(remaining)
                policy = app.store.set_policy(
                    m.group(1), m.group(2), mode=mode, remaining=remaining
                )
                self._json(200, policy)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except json.JSONDecodeError as exc:
                self._json(400, {"error": f"invalid JSON: {exc}"})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})

        def do_PATCH(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            m = re.fullmatch(r"/v1/batches/([^/]+)", path)
            if not m:
                self._json(404, {"error": "not found"})
                return
            batch_id = m.group(1)
            try:
                body = self._read_json()
                updated = app.store.patch_batch(batch_id, body)
                if updated is None:
                    self._json(404, {"error": "batch not found"})
                    return
                self._json(200, updated)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except json.JSONDecodeError as exc:
                self._json(400, {"error": f"invalid JSON: {exc}"})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            m = re.fullmatch(r"/v1/batches/([^/]+)/results/([^/]+)", path)
            if m:
                try:
                    ok = app.store.delete_result(m.group(1), m.group(2))
                    if not ok:
                        self._json(404, {"error": "result not found"})
                        return
                    self._json(
                        200,
                        {
                            "deleted": True,
                            "batch_id": m.group(1),
                            "result_id": m.group(2),
                        },
                    )
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._json(500, {"error": str(exc)})
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/vms/([^/]+)", path)
            if m:
                try:
                    if not app.store.delete_vm(m.group(1), m.group(2)):
                        self._json(404, {"error": "batch/vm not found"})
                        return
                    self._json(
                        200,
                        {"deleted": True, "batch_id": m.group(1), "vm_name": m.group(2)},
                    )
                except Exception as exc:  # noqa: BLE001
                    self._json(500, {"error": str(exc)})
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)", path)
            if not m:
                self._json(404, {"error": "not found"})
                return
            try:
                ok = app.store.delete_batch(m.group(1))
                if not ok:
                    self._json(404, {"error": "batch not found"})
                    return
                self._json(200, {"deleted": True, "batch_id": m.group(1)})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})

        def _handle_api_get(self, path: str, qs: dict[str, list[str]]) -> None:
            if path == "/v1/batches":
                self._json(
                    200,
                    app.store.list_batches(
                        q=(qs.get("q") or [None])[0],
                        archived=(qs.get("archived") or [None])[0],
                        basename=(qs.get("basename") or [None])[0],
                        batch_id=(qs.get("batch_id") or [None])[0],
                        namespace=(qs.get("namespace") or [None])[0],
                        api_server=(qs.get("api_server") or [None])[0],
                        today=(qs.get("today") or [None])[0],
                        date=(qs.get("date") or [None])[0],
                        date_from=(qs.get("date_from") or [None])[0],
                        date_to=(qs.get("date_to") or [None])[0],
                    ),
                )
                return

            if path == "/v1/timestamps":
                self._json(
                    200,
                    app.store.list_vm_timestamps(
                        q=(qs.get("q") or [None])[0],
                        archived=(qs.get("archived") or [None])[0],
                        basename=(qs.get("basename") or [None])[0],
                        batch_id=(qs.get("batch_id") or [None])[0],
                        namespace=(qs.get("namespace") or [None])[0],
                        api_server=(qs.get("api_server") or [None])[0],
                        today=(qs.get("today") or [None])[0],
                        date=(qs.get("date") or [None])[0],
                        date_from=(qs.get("date_from") or [None])[0],
                        date_to=(qs.get("date_to") or [None])[0],
                    ),
                )
                return

            if path == "/v1/gate":
                batch_id = (qs.get("batch_id") or [None])[0]
                if not batch_id:
                    self._json(400, {"error": "batch_id is required"})
                    return
                self._json(200, app.store.get_gate(batch_id))
                return

            if path == "/v1/policy":
                batch_id = (qs.get("batch_id") or [None])[0]
                vm_name = (qs.get("vm_name") or [None])[0]
                if not batch_id or not vm_name:
                    self._json(400, {"error": "batch_id and vm_name are required"})
                    return
                default_mode = (qs.get("default_mode") or [None])[0]
                default_remaining = (qs.get("default_remaining") or [None])[0]
                rem = int(default_remaining) if default_remaining not in (None, "") else None
                self._json(
                    200,
                    app.store.get_policy(
                        batch_id,
                        vm_name,
                        default_mode=default_mode,
                        default_remaining=rem,
                    ),
                )
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)", path)
            if m:
                view = (qs.get("view") or ["full"])[0] or "full"
                detail = app.store.get_batch(m.group(1), view=str(view))
                if detail is None:
                    self._json(404, {"error": "batch not found"})
                    return
                self._json(200, detail)
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/vms", path)
            if m:
                try:
                    limit = int((qs.get("limit") or ["100"])[0])
                    offset = int((qs.get("offset") or ["0"])[0])
                    snapshot_param = (qs.get("snapshot") or [""])[0]
                    snapshot = int(snapshot_param) if snapshot_param else None
                    if snapshot is not None and not 0 <= snapshot < 2**63:
                        raise ValueError("snapshot outside SQLite's integer range")
                except ValueError:
                    self._json(400, {"error": "invalid limit/offset/snapshot"})
                    return
                failed_only_param = (qs.get("failed_only") or [""])[0].strip().lower()
                detail = app.store.list_batch_vms(
                    m.group(1),
                    limit=max(1, min(limit, VM_LIST_PAGE_MAX)),
                    offset=max(0, offset),
                    sort=(qs.get("sort") or ["vm_name"])[0],
                    order=(qs.get("order") or ["asc"])[0],
                    failed_only=failed_only_param in ("1", "true", "yes"),
                    snapshot=snapshot,
                )
                if detail is None:
                    self._json(404, {"error": "batch not found"})
                    return
                self._json(200, detail)
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/vms/([^/]+)/policy", path)
            if m:
                self._json(200, app.store.get_policy(m.group(1), m.group(2)))
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/vms/([^/]+)", path)
            if m:
                detail = app.store.get_vm(m.group(1), m.group(2))
                if detail is None:
                    self._json(404, {"error": "batch/vm not found"})
                    return
                self._json(200, detail)
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/results/([^/]+)", path)
            if m:
                detail = app.store.get_result(m.group(1), m.group(2))
                if detail is None:
                    self._json(404, {"error": "result not found"})
                    return
                self._json(200, detail)
                return

            m = re.fullmatch(r"/v1/batches/([^/]+)/results", path)
            if m:
                if (qs.get("export") or ["0"])[0] not in ("0", "", "false"):
                    export_vm = (qs.get("vm") or [None])[0]
                    export_rt = (qs.get("record_type") or [None])[0]
                    # Cap check and fetch run under one lock (see
                    # export_result_payloads): an over-cap export is rejected
                    # rather than silently truncated, and a missing payload
                    # fails the export rather than dropping a record.
                    try:
                        payloads = app.store.export_result_payloads(
                            m.group(1),
                            vm=export_vm,
                            record_type=export_rt,
                            cap=RESULTS_EXPORT_MAX,
                        )
                    except ExportTooLarge:
                        self._json(
                            413,
                            {
                                "error": (
                                    f"export exceeds {RESULTS_EXPORT_MAX} results; "
                                    "narrow it with vm or record_type"
                                )
                            },
                        )
                        return
                    except ExportPayloadMissing:
                        self._json(
                            500,
                            {"error": "export failed: a stored result payload is missing"},
                        )
                        return
                    body = "".join(
                        json.dumps(p, separators=(",", ":"), sort_keys=True) + "\n"
                        for p in payloads
                    ).encode("utf-8")
                    self._bytes(
                        200,
                        body,
                        "application/x-ndjson; charset=utf-8",
                        cache_control="no-store",
                    )
                    return
                try:
                    limit = int((qs.get("limit") or ["200"])[0])
                    offset = int((qs.get("offset") or ["0"])[0])
                except ValueError:
                    self._json(400, {"error": "invalid limit/offset"})
                    return
                self._json(
                    200,
                    app.store.list_results(
                        m.group(1),
                        vm=(qs.get("vm") or [None])[0],
                        record_type=(qs.get("record_type") or [None])[0],
                        limit=max(1, min(limit, 1000)),
                        offset=max(0, offset),
                    ),
                )
                return

            self._json(404, {"error": "not found"})

        def _serve_static(self, path: str) -> None:
            if path in ("/", ""):
                path = "/index.html"
            # prevent path traversal (path-aware: avoid prefix false positives like static-extra)
            rel = path.lstrip("/")
            static_root = STATIC_DIR.resolve()
            target = (STATIC_DIR / rel).resolve()
            try:
                target.relative_to(static_root)
            except ValueError:
                self._json(403, {"error": "forbidden"})
                return
            if not target.is_file():
                # SPA fallback
                index = STATIC_DIR / "index.html"
                if index.is_file():
                    data = index.read_bytes()
                    self._bytes(200, data, "text/html; charset=utf-8")
                    return
                self._json(404, {"error": "not found"})
                return
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype = f"{ctype}; charset=utf-8"
            self._bytes(200, target.read_bytes(), ctype)

    return Handler


def parse_listen(value: str) -> tuple[str, int]:
    if ":" not in value:
        raise argparse.ArgumentTypeError("listen must be HOST:PORT")
    host, _, port_s = value.rpartition(":")
    host = host or "0.0.0.0"
    try:
        port = int(port_s)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("invalid port") from exc
    return host, port


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Workload result collector + dashboard")
    parser.add_argument(
        "--listen",
        default="0.0.0.0:8080",
        type=parse_listen,
        help="HOST:PORT to bind (default 0.0.0.0:8080)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("./workload-hub-data"),
        help="Directory for SQLite index and raw JSON payloads",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Optional bearer token required for API requests",
    )
    args = parser.parse_args(argv)

    data_dir = args.data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir)
    app = App(store, args.token)
    host, port = args.listen
    handler = make_handler(app)
    server = ThreadingHTTPServer((host, port), handler)
    print(f"workload-hub listening on http://{host}:{port}/")
    print(f"data dir: {data_dir}")
    print(f"POST results to http://{host}:{port}/v1/results")
    print(f"GET  policy  http://{host}:{port}/v1/policy?batch_id=&vm_name=")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
