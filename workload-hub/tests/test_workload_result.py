#!/usr/bin/env python3
"""
Unit tests for workload-hub/server.py (loaded by path).
Run from repo root: python3 -m unittest discover -s workload-hub/tests -v
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_SERVE = Path(__file__).resolve().parent.parent / "server.py"


def _load_serve():
    spec = importlib.util.spec_from_file_location("workload_result_serve", _SERVE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load spec for {_SERVE}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["workload_result_serve"] = mod
    spec.loader.exec_module(mod)
    return mod


wr = _load_serve()


def _fio_payload(
    *,
    batch_id: str = "b1",
    vm: str = "vm1",
    cycle: int = 1,
    iops: float = 1000.0,
    bw: float = 4096000.0,
    fio_rc: int = 0,
    status: str = "ok",
) -> dict:
    return {
        "schema_version": 1,
        "record_type": "result",
        "source": "guest",
        "workload_kind": "fio",
        "status": status,
        "error_message": None if status == "ok" else "fio failed",
        "fio_start": "2026-07-22T05:50:50Z",
        "fio_stop": "2026-07-22T05:52:00Z",
        "reported_at": "2026-07-22T05:52:03Z",
        "boot_timestamp": "2026-07-22T05:50:25Z",
        "service_start": "2026-07-22T05:50:25Z",
        "hostname": vm,
        "batch_id": batch_id,
        "vm_name": vm,
        "cycle": cycle,
        "job_name": f"job{cycle}",
        "cpu_count": 4,
        "mem_total_kb": 8000000,
        "os_release": "Red Hat Enterprise Linux 9.9 (Plow)",
        "kernel_version": "5.14.0-427.13.1.el9_4.x86_64",
        "fio_command": ["fio", f"--name=job{cycle}"],
        "fio_rc": fio_rc,
        "fio_group_reporting": {
            "jobs": [
                {
                    "read": {
                        "iops": iops / 2,
                        "bw_bytes": bw / 2,
                        "lat_ns": {"mean": 1000.0},
                    },
                    "write": {
                        "iops": iops / 2,
                        "bw_bytes": bw / 2,
                        "lat_ns": {"mean": 2000.0},
                    },
                }
            ]
        },
        "workload": {
            "WORKLOAD_TYPE": "randrw",
            "FIO_SIZE": "1G",
            "FIO_BS": "4k",
            "FIO_IODEPTH": "16",
            "FIO_NUMJOBS": "1",
            "FIO_DIRECT": "1",
            "FIO_RW": "randrw",
        },
    }


def _hdb_payload(
    *,
    batch_id: str = "h1",
    vm: str = "vm1",
    cycle: int = 1,
    nopm: float = 12000.0,
    tpm: float = 27000.0,
    hdb_rc: int = 0,
    status: str = "ok",
) -> dict:
    return {
        "schema_version": 1,
        "record_type": "result",
        "source": "guest",
        "workload_kind": "hammerdb",
        "status": status,
        "error_message": None if status == "ok" else "hammerdb failed",
        # Real producer emits only hdb_start/hdb_stop (no generic aliases); the
        # collector must recognize them for hammerdb durations.
        "hdb_start": "2026-07-22T05:50:50Z",
        "hdb_stop": "2026-07-22T05:52:00Z",
        "reported_at": "2026-07-22T05:52:03Z",
        "boot_timestamp": "2026-07-22T05:50:25Z",
        "hostname": vm,
        "batch_id": batch_id,
        "vm_name": vm,
        "cycle": cycle,
        "cpu_count": 4,
        "mem_total_kb": 8000000,
        "os_release": "Red Hat Enterprise Linux 9.9 (Plow)",
        "kernel_version": "5.14.0-427.13.1.el9_4.x86_64",
        "hdb_rc": hdb_rc,
        "nopm": nopm,
        "tpm": tpm,
        "hammerdb_report": {"jobid": "abc", "tcount": 4},
        "workload": {
            "HDB_DB": "pg",
            "HDB_WAREHOUSES": "4",
            "HDB_VU": "4",
        },
    }


class TestHelpers(unittest.TestCase):
    def test_merge_bound_ignores_none(self) -> None:
        self.assertEqual(wr._merge_bound(min, 5, 3), 3)
        self.assertEqual(wr._merge_bound(max, 5, 9), 9)
        self.assertEqual(wr._merge_bound(max, 5, None), 5)
        self.assertEqual(wr._merge_bound(min, None, 4), 4)
        self.assertIsNone(wr._merge_bound(max, None, None))

    def test_normalize_record_type_aliases(self) -> None:
        self.assertEqual(wr._normalize_record_type("batch"), "manifest")
        self.assertEqual(wr._normalize_record_type("cycle"), "result")
        self.assertEqual(wr._normalize_record_type("event"), "error")
        self.assertEqual(wr._normalize_record_type("status"), "heartbeat")
        self.assertEqual(wr._normalize_record_type("manifest"), "manifest")
        self.assertEqual(wr._normalize_record_type("result"), "result")

    def test_type_predicates(self) -> None:
        self.assertTrue(wr._is_manifest("batch"))
        self.assertTrue(wr._is_result("cycle"))
        self.assertTrue(wr._is_error("event"))
        self.assertTrue(wr._is_heartbeat("status"))

    def test_coerce_unix_iso_and_int(self) -> None:
        u = wr._coerce_unix("2026-07-22T05:52:03Z")
        self.assertIsNotNone(u)
        self.assertEqual(wr._coerce_unix("2026-07-22T05:52:03+00:00"), u)
        self.assertEqual(wr._coerce_unix(u), u)
        self.assertEqual(wr._coerce_unix(str(u)), u)
        self.assertIsNone(wr._coerce_unix("not-a-time"))
        self.assertIsNone(wr._coerce_unix(None))

    def test_filename_timestamp_prefers_iso(self) -> None:
        name = wr._filename_timestamp({"reported_at": "2026-07-22T05:52:03Z"}, 0)
        self.assertEqual(name, "2026-07-22T05-52-03Z")

    def test_extract_fio_metrics(self) -> None:
        iops, bw, lat = wr.extract_fio_metrics(_fio_payload())
        self.assertEqual(iops, 1000.0)
        self.assertEqual(bw, 4096000.0)
        self.assertEqual(lat, 1500.0)

    def test_extract_fio_metrics_missing(self) -> None:
        self.assertEqual(wr.extract_fio_metrics({}), (None, None, None))

    def test_metric_names_for(self) -> None:
        self.assertEqual(wr.metric_names_for("fio"), ("iops", "bw_bytes", "lat_ns"))
        self.assertEqual(
            wr.metric_names_for("hammerdb"),
            ("tpm", "nopm", *wr.HAMMERDB_LATENCY_METRICS),
        )
        self.assertEqual(len(wr.HAMMERDB_LATENCY_METRICS), 15)
        report = {"latency": {"NEWORD": {"p95_ms": 5.5, "p99_ms": 9.25}}}
        self.assertEqual(
            wr.extract_metrics("hammerdb", {"hammerdb_report": report}),
            {"neword_p95_ms": 5.5, "neword_p99_ms": 9.25},
        )
        for bad in (None, "x", {"latency": None}, {"latency": {"NEWORD": 3}}):
            self.assertEqual(
                wr.extract_metrics("hammerdb", {"hammerdb_report": bad}), {}
            )
        self.assertEqual(wr.metric_names_for("stress-ng"), ())
        self.assertEqual(wr.metric_names_for(None), ())

    def test_extract_metrics_fio(self) -> None:
        self.assertEqual(
            wr.extract_metrics("fio", _fio_payload()),
            {"iops": 1000.0, "bw_bytes": 4096000.0, "lat_ns": 1500.0},
        )

    def test_extract_metrics_hammerdb(self) -> None:
        self.assertEqual(
            wr.extract_metrics("hammerdb", _hdb_payload()),
            {"tpm": 27000.0, "nopm": 12000.0},
        )

    def test_extract_metrics_hammerdb_skips_missing(self) -> None:
        self.assertEqual(
            wr.extract_metrics("hammerdb", {"tpm": 100}), {"tpm": 100.0}
        )
        self.assertEqual(
            wr.extract_metrics("hammerdb", {"tpm": None, "nopm": "bad"}), {}
        )

    def test_extract_metrics_unknown_workload(self) -> None:
        self.assertEqual(wr.extract_metrics("stress-ng", _fio_payload()), {})
        self.assertEqual(wr.extract_metrics(None, _fio_payload()), {})

    def test_extract_rc(self) -> None:
        # generic rc wins over workload-specific keys
        self.assertEqual(wr.extract_rc("fio", {"rc": 2, "fio_rc": 0}), 2)
        self.assertEqual(wr.extract_rc("fio", _fio_payload(fio_rc=1)), 1)
        self.assertEqual(wr.extract_rc("hammerdb", _hdb_payload(hdb_rc=3)), 3)
        # unknown workload still honors generic rc / legacy fio_rc fallback
        self.assertEqual(wr.extract_rc("stress-ng", {"rc": 5}), 5)
        self.assertEqual(wr.extract_rc("stress-ng", {"fio_rc": 7}), 7)
        self.assertIsNone(wr.extract_rc("hammerdb", {"nopm": 1}))

    def test_aggregate_metric_bags(self) -> None:
        bags = [
            {"tpm": 100.0, "nopm": 40.0},
            {"tpm": 200.0, "nopm": 60.0},
            {"tpm": 300.0},  # missing nopm is skipped for nopm only
        ]
        agg = wr.aggregate_metric_bags(bags)
        self.assertEqual(agg["tpm"]["avg"], 200.0)
        self.assertEqual(agg["tpm"]["p50"], 200.0)
        self.assertEqual(agg["nopm"]["avg"], 50.0)
        # a metric with no samples is omitted entirely
        self.assertNotIn("iops", agg)

    def test_aggregate_metric_bags_empty(self) -> None:
        self.assertEqual(wr.aggregate_metric_bags([]), {})
        self.assertEqual(wr.aggregate_metric_bags([{}]), {})

    def test_workload_fingerprint(self) -> None:
        self.assertEqual(wr.workload_fingerprint(_fio_payload()), "randrw/1G/4k")
        self.assertEqual(
            wr.workload_fingerprint({"cloudinit": "workload/fio/cloudinit-fio-workload.yaml"}),
            "workload/fio/cloudinit-fio-workload.yaml",
        )

    def test_percentile(self) -> None:
        self.assertIsNone(wr.percentile([], 50))
        self.assertEqual(wr.percentile([10.0], 50), 10.0)
        self.assertEqual(wr.percentile([1.0, 2.0, 3.0, 4.0], 50), 2.5)

    def test_safe_name(self) -> None:
        self.assertEqual(wr._safe_name("vm/name:1"), "vm_name_1")
        self.assertEqual(wr._safe_name("..."), "unknown")

    def test_manifest_summary_strips_heavy_keys(self) -> None:
        summary = wr._manifest_summary(
            {
                "batch_id": "b1",
                "cluster": {"api_server": "https://api.example:6443"},
                "vms": ["ns/a"],
                "vm_dv_created": {"a": "2026-07-22T05:49:00Z"},
                "dv_created": ["x", "y"],
                "pvc_created": ["p"],
                "snapshots": ["s"],
                "cmdline": ["./vstorm"],
            }
        )
        self.assertEqual(summary["batch_id"], "b1")
        self.assertEqual(summary["cmdline"], ["./vstorm"])
        self.assertEqual(summary["dv_count"], 2)
        self.assertEqual(summary["pvc_count"], 1)
        self.assertEqual(summary["snapshot_count"], 1)
        self.assertNotIn("vms", summary)
        self.assertNotIn("vm_dv_created", summary)
        self.assertNotIn("dv_created", summary)

    def test_unix_map_from_payload(self) -> None:
        self.assertEqual(wr._unix_map_from_payload(None, "vm_dv_created"), {})
        self.assertEqual(wr._unix_map_from_payload({"vm_dv_created": "bad"}, "vm_dv_created"), {})
        got = wr._unix_map_from_payload(
            {"vm_dv_created": {"vm1": "2026-07-22T05:49:00Z", "vm2": "nope"}},
            "vm_dv_created",
        )
        self.assertEqual(set(got), {"vm1"})
        self.assertEqual(got["vm1"], 1784699340)


class TestStartGate(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.store = wr.Store(Path(self._td.name))

    def tearDown(self) -> None:
        self.store._conn.close()
        self._td.cleanup()

    def _manifest(self, total: int) -> None:
        self.store.ingest(
            {"record_type": "manifest", "batch_id": "g1", "total_vms": total}
        )

    def _beat(self, vm: str, state: str) -> None:
        self.store.ingest(
            {
                "record_type": "heartbeat",
                "batch_id": "g1",
                "vm_name": vm,
                "agent_state": state,
            }
        )

    def test_waits_for_all_vms_then_fixes_start_time(self) -> None:
        self._manifest(2)
        self._beat("vm1", "ready")
        gate = self.store.get_gate("g1")
        self.assertFalse(gate["released"])
        self.assertIsNone(gate["wait_s"])
        self.assertEqual((gate["ready"], gate["total"]), (1, 2))
        self._beat("vm2", "ready")
        first = self.store.get_gate("g1")
        self.assertTrue(first["released"])
        self.assertGreater(first["wait_s"], 0)
        self._beat("vm1", "running")
        later = self.store.get_gate("g1")
        self.assertEqual(later["start_at"], first["start_at"])

    def test_not_released_without_manifest(self) -> None:
        self._beat("vm1", "ready")
        gate = self.store.get_gate("g1")
        self.assertFalse(gate["released"])
        self.assertIsNone(gate["total"])

    def test_failed_vms_do_not_block_the_rest(self) -> None:
        self._manifest(3)
        self._beat("vm1", "ready")
        self._beat("vm2", "error")
        self.store.ingest(
            {
                "record_type": "error",
                "batch_id": "g1",
                "vm_name": "vm3",
                "status": "setup_error",
            }
        )
        gate = self.store.get_gate("g1")
        self.assertTrue(gate["released"])
        self.assertEqual((gate["ready"], gate["failed"]), (1, 2))

    def test_manual_release(self) -> None:
        self._manifest(5)
        self.assertTrue(self.store.get_gate("g1", release=True)["released"])

    def _start(self, vm: str, at: int, gate: str) -> None:
        self.store.ingest(
            {
                "record_type": "heartbeat",
                "batch_id": "g1",
                "vm_name": vm,
                "agent_state": "running",
                "job_started_at": at,
                "start_gate": gate,
            }
        )

    def test_summary_is_read_only_and_tracks_job_starts(self) -> None:
        self._manifest(2)
        self.assertIsNone(self.store.gate_summary("g1"))
        self._beat("vm1", "ready")
        self._beat("vm2", "ready")
        gate = self.store.gate_summary("g1")
        self.assertEqual((gate["released"], gate["ready"]), (False, 2))
        self.assertIsNotNone(gate["first_ready_at"])
        self._start("vm1", 1000, "released")
        self._start("vm2", 1007, "unsynchronized")
        gate = self.store.get_batch("g1", view="summary")["gate"]
        self.assertEqual((gate["started"], gate["running"]), (2, 2))
        self.assertEqual((gate["first_start_at"], gate["spread_s"]), (1000, 7))
        self.assertEqual(gate["unsynchronized"], 1)

    def test_vm_list_shows_ready_and_live_job_start(self) -> None:
        self._manifest(2)
        self._beat("vm1", "ready")
        self._start("vm2", 1000, "released")
        items = {
            v["vm_name"]: v for v in self.store.list_batch_vms("g1")["items"]
        }
        self.assertEqual(items["vm1"]["ui_status"], "ready")
        self.assertEqual(items["vm2"]["latest_job_started_at"], 1000)
        self.assertIsNone(items["vm2"]["latest_job_duration_s"])
        summary = self.store.get_batch("g1", view="summary")["vm_summary"]
        self.assertEqual((summary["ready"], summary["running"]), (1, 1))

    def test_http_endpoints(self) -> None:
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), wr.make_handler(wr.App(self.store, token=None))
        )
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}/v1/gate"
        try:
            self._manifest(2)
            with urllib.request.urlopen(f"{base}?batch_id=g1") as resp:
                self.assertFalse(json.load(resp)["released"])
            req = urllib.request.Request(f"{base}/release?batch_id=g1", method="POST")
            with urllib.request.urlopen(req) as resp:
                self.assertTrue(json.load(resp)["released"])
            for url, method in ((base, "GET"), (f"{base}/release", "POST")):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(urllib.request.Request(url, method=method))
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestStoreIngest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.store = wr.Store(Path(self._td.name))

    def tearDown(self) -> None:
        self.store._conn.close()
        self._td.cleanup()

    def test_manifest_writes_manifest_json_and_normalizes_legacy_batch(self) -> None:
        r = self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "batch",
                "source": "vstorm",
                "batch_id": "m1",
                "basename": "rhel9",
                "total_vms": 2,
                "total_namespaces": 1,
                "vms": ["ns/vm1", "ns/vm2"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:20Z",
                "stopped_at": "2026-07-22T05:50:00Z",
                "cloudinit": "workload/fio/cloudinit-fio-workload.yaml",
                "cores": 4,
                "memory": "8Gi",
            }
        )
        path = Path(self._td.name) / r["file_path"]
        self.assertTrue(path.exists())
        self.assertEqual(path.name, "manifest.json")
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["record_type"], "manifest")
        batch = self.store.get_batch("m1")
        self.assertIsNotNone(batch)
        assert batch is not None
        self.assertEqual(batch["basename"], "rhel9")
        self.assertEqual(batch["total_vms"], 2)
        self.assertEqual(batch["batch_payload"]["record_type"], "manifest")

    def test_result_file_prefix_and_metrics_indexed(self) -> None:
        r = self.store.ingest(_fio_payload(batch_id="r1", cycle=2))
        path = Path(self._td.name) / r["file_path"]
        self.assertTrue(path.name.startswith("result-vm1-2-"))
        self.assertIn("2026-07-22T05-52-03Z", path.name)
        batch = self.store.get_batch("r1")
        assert batch is not None
        self.assertEqual(batch["cycle_count"], 1)
        self.assertAlmostEqual(batch["iops_avg"], 1000.0)
        vms = {v["vm_name"]: v for v in batch["vms"]}
        # ISO boot_timestamp must be indexed (not only boot_timestamp_unix)
        self.assertEqual(vms["vm1"]["boot_timestamp_unix"], 1784699425)

    def test_legacy_cycle_event_status_normalized(self) -> None:
        cases = [
            ("cycle", "result", "result-"),
            ("event", "error", "error-"),
            ("status", "heartbeat", "heartbeat-"),
        ]
        for legacy, expected, prefix in cases:
            payload = {
                "schema_version": 1,
                "record_type": legacy,
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "leg",
                "vm_name": "vmx",
                "hostname": "vmx",
                "reported_at": "2026-07-22T05:52:03Z",
                "agent_state": "idle",
                "status": "post_error" if legacy == "event" else "ok",
                "cycle": 1,
            }
            r = self.store.ingest(payload)
            stored = json.loads(
                (Path(self._td.name) / r["file_path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(stored["record_type"], expected)
            self.assertTrue(Path(r["file_path"]).name.startswith(prefix))

    def test_error_and_heartbeat_do_not_count_as_cycles(self) -> None:
        self.store.ingest(_fio_payload(batch_id="e1"))
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "error",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "e1",
                "vm_name": "vm1",
                "status": "post_error",
                "reported_at": "2026-07-22T05:53:00Z",
                "cycle": 1,
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "e1",
                "vm_name": "vm1",
                "agent_state": "idle",
                "reported_at": "2026-07-22T05:54:00Z",
            }
        )
        batch = self.store.get_batch("e1")
        assert batch is not None
        self.assertEqual(batch["cycle_count"], 1)
        self.assertEqual(batch["event_count"], 1)

    def test_summary_exposes_workload_kind(self) -> None:
        self.store.ingest(_fio_payload(batch_id="wk1", vm="vm1"))
        summary = self.store.get_batch("wk1", view="summary")
        assert summary is not None
        self.assertEqual(summary["workload_kind"], "fio")

    def test_summary_joins_multiple_workload_kinds(self) -> None:
        self.store.ingest(_fio_payload(batch_id="wk2", vm="vm1"))
        self.store.ingest(_hdb_payload(batch_id="wk2", vm="vm2"))
        summary = self.store.get_batch("wk2", view="summary")
        assert summary is not None
        self.assertEqual(summary["workload_kind"], "fio/hammerdb-pg")

    def test_summary_drops_boot_when_another_kind_present(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "status": "booted",
                "agent_state": "booted",
                "batch_id": "wk4",
                "vm_name": "vm1",
                "hostname": "vm1",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
            }
        )
        self.store.ingest(_hdb_payload(batch_id="wk4", vm="vm2"))
        summary = self.store.get_batch("wk4", view="summary")
        assert summary is not None
        self.assertEqual(summary["workload_kind"], "hammerdb-pg")

    def test_summary_workload_kind_boot_only(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "status": "booted",
                "agent_state": "booted",
                "batch_id": "wk5",
                "vm_name": "vm1",
                "hostname": "vm1",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
            }
        )
        summary = self.store.get_batch("wk5", view="summary")
        assert summary is not None
        self.assertEqual(summary["workload_kind"], "boot")

    def test_boot_heartbeat_reports_cpu_mem_os_kernel(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "status": "booted",
                "agent_state": "booted",
                "batch_id": "boot2",
                "vm_name": "vm-boot2",
                "hostname": "vm-boot2",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
                "cpu_count": 8,
                "mem_total_kb": 5242880,
                "os_release": "Red Hat Enterprise Linux 9.9 (Plow)",
                "kernel_version": "5.14.0-new.el9.x86_64",
            }
        )
        detail = self.store.get_batch("boot2")
        assert detail is not None
        vm = {v["vm_name"]: v for v in detail["vms"]}["vm-boot2"]
        self.assertEqual(vm["cpu_count"], 8)
        self.assertEqual(vm["mem_total_kb"], 5242880)
        self.assertEqual(vm["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)")
        self.assertEqual(vm["kernel_version"], "5.14.0-new.el9.x86_64")

    def test_summary_workload_kind_none_without_guest_results(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "wk3",
                "basename": "rhel9",
                "total_vms": 1,
                "reported_at": "2026-07-22T05:50:00Z",
            }
        )
        summary = self.store.get_batch("wk3", view="summary")
        assert summary is not None
        self.assertIsNone(summary["workload_kind"])

    def test_boot_heartbeat_indexes_boot_timestamp_without_result(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "boot1",
                "basename": "rhel9",
                "total_vms": 1,
                "total_namespaces": 1,
                "started_at": "2026-07-22T05:48:00Z",
                "reported_at": "2026-07-22T05:50:00Z",
                "vms": ["ns1/vm-boot"],
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "status": "booted",
                "agent_state": "booted",
                "batch_id": "boot1",
                "vm_name": "vm-boot",
                "hostname": "vm-boot",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
            }
        )
        batch = self.store.get_batch("boot1")
        assert batch is not None
        self.assertEqual(batch["cycle_count"], 0)
        vms = {v["vm_name"]: v for v in batch["vms"]}
        self.assertEqual(vms["vm-boot"]["boot_timestamp_unix"], 1784699425)
        vm = self.store.get_vm("boot1", "vm-boot")
        assert vm is not None
        self.assertEqual(vm["identity"]["boot_timestamp_unix"], 1784699425)
        self.assertEqual(vm["cycle_count"], 0)

    def test_manifest_dv_created_exposed_on_batch_and_vms(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "dv1",
                "basename": "rhel9",
                "total_vms": 2,
                "total_namespaces": 1,
                "started_at": "2026-07-22T05:48:00Z",
                "base_dv_created_at": "2026-07-22T05:48:30Z",
                "base_dv_ready_at": "2026-07-22T05:48:40Z",
                "base_dv_bound_at": "2026-07-22T05:48:41Z",
                "snapshot_created_at": "2026-07-22T05:48:50Z",
                "snapshot_ready_at": "2026-07-22T05:48:55Z",
                "dv_created_at": "2026-07-22T05:49:00Z",
                "dv_ready_at": "2026-07-22T05:49:02Z",
                "vm_dv_created": {
                    "rhel9-dv1-1": "2026-07-22T05:49:10Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:20Z",
                },
                "vm_dv_ready": {
                    "rhel9-dv1-1": "2026-07-22T05:49:12Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:22Z",
                },
                "pvc_created_at": "2026-07-22T05:49:05Z",
                "pvc_bound_at": "2026-07-22T05:49:06Z",
                "vm_pvc_created": {
                    "rhel9-dv1-1": "2026-07-22T05:49:12Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:22Z",
                },
                "vm_pvc_bound": {
                    "rhel9-dv1-1": "2026-07-22T05:49:13Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:23Z",
                },
                "vm_data_dv_created": {
                    "rhel9-dv1-1": "2026-07-22T05:49:14Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:24Z",
                },
                "vm_data_dv_ready": {
                    "rhel9-dv1-1": "2026-07-22T05:49:14Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:24Z",
                },
                "vm_data_pvc_created": {
                    "rhel9-dv1-1": "2026-07-22T05:49:15Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:25Z",
                },
                "vm_data_pvc_bound": {
                    "rhel9-dv1-1": "2026-07-22T05:49:16Z",
                    "rhel9-dv1-2": "2026-07-22T05:49:26Z",
                },
                "dv_created": [
                    {
                        "namespace": "ns1",
                        "name": "rhel9-base",
                        "created_at": "2026-07-22T05:48:30Z",
                        "role": "base",
                    },
                    {
                        "namespace": "ns1",
                        "name": "rhel9-dv1-1",
                        "created_at": "2026-07-22T05:49:10Z",
                        "role": "root",
                    },
                    {
                        "namespace": "ns1",
                        "name": "rhel9-dv1-2",
                        "created_at": "2026-07-22T05:49:20Z",
                        "role": "root",
                    },
                ],
                "pvc_created": [
                    {
                        "namespace": "ns1",
                        "name": "rhel9-dv1-1",
                        "created_at": "2026-07-22T05:49:12Z",
                        "role": "root",
                    },
                    {
                        "namespace": "ns1",
                        "name": "rhel9-dv1-2",
                        "created_at": "2026-07-22T05:49:22Z",
                        "role": "root",
                    },
                ],
                "snapshots": [
                    {
                        "namespace": "ns1",
                        "name": "rhel9-snap",
                        "created_at": "2026-07-22T05:48:50Z",
                        "ready": True,
                    }
                ],
                "reported_at": "2026-07-22T05:50:00Z",
                "vms": ["ns1/rhel9-dv1-1", "ns1/rhel9-dv1-2"],
            }
        )
        batch = self.store.get_batch("dv1")
        assert batch is not None
        self.assertEqual(batch["base_dv_created_at"], 1784699310)
        self.assertEqual(batch["base_dv_ready_at"], 1784699320)
        self.assertEqual(batch["base_dv_bound_at"], 1784699321)
        self.assertEqual(batch["snapshot_created_at"], 1784699330)
        self.assertEqual(batch["snapshot_ready_at"], 1784699335)
        self.assertEqual(batch["dv_count"], 3)
        self.assertEqual(batch["pvc_count"], 2)
        self.assertEqual(batch["snapshot_count"], 1)
        self.assertEqual(batch["total_vms"], 2)
        self.assertEqual(batch["dv_created_at"], 1784699340)
        self.assertEqual(batch["dv_ready_at"], 1784699342)
        self.assertEqual(batch["pvc_created_at"], 1784699345)
        self.assertEqual(batch["pvc_bound_at"], 1784699346)
        vms = {v["vm_name"]: v for v in batch["vms"]}
        self.assertEqual(vms["rhel9-dv1-1"]["base_dv_created_at_unix"], 1784699310)
        self.assertEqual(vms["rhel9-dv1-1"]["base_dv_ready_at_unix"], 1784699320)
        self.assertEqual(vms["rhel9-dv1-1"]["base_dv_bound_at_unix"], 1784699321)
        self.assertEqual(vms["rhel9-dv1-1"]["snapshot_created_at_unix"], 1784699330)
        self.assertEqual(vms["rhel9-dv1-1"]["snapshot_ready_at_unix"], 1784699335)
        self.assertEqual(vms["rhel9-dv1-2"]["base_dv_created_at_unix"], 1784699310)
        self.assertEqual(vms["rhel9-dv1-2"]["snapshot_ready_at_unix"], 1784699335)
        self.assertEqual(vms["rhel9-dv1-1"]["dv_created_at_unix"], 1784699350)
        self.assertEqual(vms["rhel9-dv1-2"]["dv_created_at_unix"], 1784699360)
        self.assertEqual(vms["rhel9-dv1-1"]["dv_ready_at_unix"], 1784699352)
        self.assertEqual(vms["rhel9-dv1-2"]["dv_ready_at_unix"], 1784699362)
        self.assertEqual(vms["rhel9-dv1-1"]["pvc_created_at_unix"], 1784699352)
        self.assertEqual(vms["rhel9-dv1-2"]["pvc_created_at_unix"], 1784699362)
        self.assertEqual(vms["rhel9-dv1-1"]["pvc_bound_at_unix"], 1784699353)
        self.assertEqual(vms["rhel9-dv1-2"]["pvc_bound_at_unix"], 1784699363)
        self.assertEqual(vms["rhel9-dv1-1"]["data_dv_created_at_unix"], 1784699354)
        self.assertEqual(vms["rhel9-dv1-2"]["data_dv_created_at_unix"], 1784699364)
        self.assertEqual(vms["rhel9-dv1-1"]["data_dv_ready_at_unix"], 1784699354)
        self.assertEqual(vms["rhel9-dv1-2"]["data_dv_ready_at_unix"], 1784699364)
        self.assertEqual(vms["rhel9-dv1-1"]["data_pvc_created_at_unix"], 1784699355)
        self.assertEqual(vms["rhel9-dv1-2"]["data_pvc_created_at_unix"], 1784699365)
        self.assertEqual(vms["rhel9-dv1-1"]["data_pvc_bound_at_unix"], 1784699356)
        self.assertEqual(vms["rhel9-dv1-2"]["data_pvc_bound_at_unix"], 1784699366)

    def test_manifest_without_base_or_snapshot_leaves_fields_none(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "nobase",
                "basename": "rhel9",
                "total_vms": 1,
                "started_at": "2026-07-22T05:48:00Z",
                "dv_created_at": "2026-07-22T05:49:00Z",
                "vm_dv_created": {"rhel9-nobase-1": "2026-07-22T05:49:10Z"},
                "reported_at": "2026-07-22T05:50:00Z",
                "vms": ["ns1/rhel9-nobase-1"],
            }
        )
        batch = self.store.get_batch("nobase")
        assert batch is not None
        self.assertIsNone(batch["base_dv_created_at"])
        self.assertIsNone(batch["base_dv_ready_at"])
        self.assertIsNone(batch["base_dv_bound_at"])
        self.assertIsNone(batch["snapshot_created_at"])
        self.assertIsNone(batch["snapshot_ready_at"])
        self.assertIsNone(batch["dv_count"])
        self.assertIsNone(batch["pvc_count"])
        self.assertIsNone(batch["snapshot_count"])
        vm = batch["vms"][0]
        self.assertIsNone(vm["base_dv_created_at_unix"])
        self.assertIsNone(vm["snapshot_created_at_unix"])
        self.assertEqual(vm["dv_created_at_unix"], 1784699350)

    def test_ingest_requires_batch_id(self) -> None:
        with self.assertRaises(ValueError):
            self.store.ingest({"record_type": "result", "source": "guest"})

    def test_manifest_different_basenames_same_batch_merge_counts(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "multi1",
                "basename": "fio-rhel9",
                "total_vms": 2,
                "total_namespaces": 1,
                "namespaces": ["multi1-ns-1"],
                "vms": ["multi1-ns-1/fio-rhel9-multi1-1", "multi1-ns-1/fio-rhel9-multi1-2"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
                "stopped_at": "2026-07-22T05:50:00Z",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "multi1",
                "basename": "stress-ng",
                "total_vms": 3,
                "total_namespaces": 1,
                "namespaces": ["multi1-ns-1"],
                "vms": [
                    "multi1-ns-1/stress-ng-multi1-1",
                    "multi1-ns-1/stress-ng-multi1-2",
                    "multi1-ns-1/stress-ng-multi1-3",
                ],
                "reported_at": "2026-07-22T06:00:00Z",
                "started_at": "2026-07-22T05:55:00Z",
                "stopped_at": "2026-07-22T06:00:00Z",
            }
        )
        batch = self.store.get_batch("multi1")
        assert batch is not None
        self.assertEqual(batch["basename"], "fio-rhel9, stress-ng")
        self.assertEqual(batch["total_vms"], 5)
        self.assertEqual(batch["total_namespaces"], 1)
        namespaces_row = self.store._conn.execute(
            "SELECT namespaces_json FROM batches WHERE batch_id = ?", ("multi1",)
        ).fetchone()
        self.assertCountEqual(json.loads(namespaces_row["namespaces_json"]), ["multi1-ns-1"])
        # Batch span covers both runs, not just the latest.
        self.assertEqual(batch["started_at"], 1784699280)  # 05:48:00
        self.assertEqual(batch["stopped_at"], 1784700000)  # 06:00:00
        vm_names = {v["vm_name"] for v in batch["vms"]}
        self.assertEqual(
            vm_names,
            {
                "fio-rhel9-multi1-1",
                "fio-rhel9-multi1-2",
                "stress-ng-multi1-1",
                "stress-ng-multi1-2",
                "stress-ng-multi1-3",
            },
        )

    def test_manifest_same_basename_repost_does_not_double_count(self) -> None:
        for total in (2, 2, 5):
            self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "manifest",
                    "source": "vstorm",
                    "manifest_phase": "progress" if total == 2 else "final",
                    "batch_id": "repost1",
                    "basename": "rhel9",
                    "total_vms": total,
                    "reported_at": "2026-07-22T05:50:00Z",
                    "started_at": "2026-07-22T05:48:00Z",
                    "stopped_at": "2026-07-22T05:50:00Z",
                }
            )
        batch = self.store.get_batch("repost1")
        assert batch is not None
        self.assertEqual(batch["total_vms"], 5)
        self.assertEqual(batch["basename"], "rhel9")

    def test_manifest_reused_batch_id_preserves_other_basenames_vm_timing(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "multi2",
                "basename": "fio-rhel9",
                "total_vms": 1,
                "vms": ["ns1/fio-rhel9-multi2-1"],
                "vm_dv_created": {"fio-rhel9-multi2-1": "2026-07-22T05:49:10Z"},
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "multi2",
                "basename": "stress-ng",
                "total_vms": 1,
                "vms": ["ns1/stress-ng-multi2-1"],
                "vm_dv_created": {"stress-ng-multi2-1": "2026-07-22T05:59:10Z"},
                "reported_at": "2026-07-22T06:00:00Z",
                "started_at": "2026-07-22T05:55:00Z",
            }
        )
        row = self.store._conn.execute(
            "SELECT dv_created_at FROM batch_vms WHERE batch_id = ? AND vm_name = ?",
            ("multi2", "fio-rhel9-multi2-1"),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["dv_created_at"], 1784699350)
        count = self.store._conn.execute(
            "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", ("multi2",)
        ).fetchone()["c"]
        self.assertEqual(count, 2)

    def test_get_result_returns_each_vms_own_vstorm_cmdline(self) -> None:
        # A batch_id reused across vstorm runs keeps only the latest manifest, so
        # each VM's cmdline must be stored per VM when its manifest arrives.
        for base, cmd in (
            ("a", ["vstorm", "--env", "HDB_PG_SHARED_BUFFERS=2GB"]),
            ("b", ["vstorm", "--env", "HDB_PG_SHARED_BUFFERS=4GB"]),
        ):
            self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "manifest",
                    "source": "vstorm",
                    "batch_id": "cmd1",
                    "basename": base,
                    "total_vms": 1,
                    "vms": [f"ns1/{base}-vm"],
                    "cmdline": cmd,
                    "storage_class": f"sc-{base}",
                    "volume_mode": "Block",
                    "guest_env": {"HDB_VU": base},
                    "reported_at": "2026-07-22T05:50:00Z",
                    "started_at": "2026-07-22T05:48:00Z",
                }
            )
        rids = {}
        for base in ("a", "b"):
            rec = self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "result",
                    "source": "guest",
                    "workload_kind": "hammerdb",
                    "batch_id": "cmd1",
                    "vm_name": f"{base}-vm",
                    "hostname": f"{base}-vm",
                    "status": "ok",
                    "reported_at": "2026-07-22T06:00:00Z",
                }
            )
            rids[base] = rec["result_id"]
        got_a = self.store.get_result("cmd1", rids["a"])
        got_b = self.store.get_result("cmd1", rids["b"])
        self.assertEqual(got_a["vstorm_run"]["cmdline"][-1], "HDB_PG_SHARED_BUFFERS=2GB")
        self.assertEqual(got_b["vstorm_run"]["cmdline"][-1], "HDB_PG_SHARED_BUFFERS=4GB")
        self.assertEqual(got_a["vstorm_run"]["storage_class"], "sc-a")
        self.assertEqual(got_b["vstorm_run"]["storage_class"], "sc-b")
        self.assertEqual(got_a["vstorm_run"]["volume_mode"], "Block")
        self.assertEqual(got_a["vstorm_run"]["guest_env"], {"HDB_VU": "a"})
        self.assertEqual(got_b["vstorm_run"]["guest_env"], {"HDB_VU": "b"})
        self.assertEqual(got_a["vstorm_run"]["namespace"], "ns1")

    def test_backfill_vm_run_meta_tags_vms_of_the_surviving_manifest(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "cmd3",
                "basename": "x",
                "total_vms": 1,
                "vms": ["ns1/x-vm"],
                "cmdline": ["vstorm", "--vms=1"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
            }
        )
        self.store._conn.execute("UPDATE batch_vms SET run_meta_json = NULL")
        self.store._backfill_vm_run_meta()
        row = self.store._conn.execute(
            "SELECT run_meta_json FROM batch_vms WHERE batch_id = 'cmd3' AND vm_name = 'x-vm'"
        ).fetchone()
        self.assertEqual(json.loads(row["run_meta_json"])["cmdline"], ["vstorm", "--vms=1"])

    def test_skipped_existing_vms_keep_their_stored_run_meta(self) -> None:
        base = {
            "schema_version": 1,
            "record_type": "manifest",
            "source": "vstorm",
            "batch_id": "cmd6",
            "basename": "k",
            "total_vms": 2,
            "vms": ["ns1/k-1", "ns1/k-2"],
            "reported_at": "2026-07-22T05:50:00Z",
            "started_at": "2026-07-22T05:48:00Z",
        }
        self.store.ingest({**base, "cmdline": ["vstorm", "--first"]})
        self.store.ingest(
            {
                **base,
                "vms": ["ns1/k-1", "ns1/k-2", "ns1/k-3"],
                "skipped_vms": ["ns1/k-1", "ns1/k-2"],
                "cmdline": ["vstorm", "--second"],
            }
        )
        got = {
            r["vm_name"]: json.loads(r["run_meta_json"])["cmdline"][-1]
            for r in self.store._conn.execute(
                "SELECT vm_name, run_meta_json FROM batch_vms WHERE batch_id = 'cmd6'"
            )
        }
        self.assertEqual(got, {"k-1": "--first", "k-2": "--first", "k-3": "--second"})

    def test_map_only_vms_keep_their_stored_run_meta(self) -> None:
        base = {
            "schema_version": 1,
            "record_type": "manifest",
            "source": "vstorm",
            "batch_id": "cmd8",
            "basename": "m",
            "total_vms": 1,
            "reported_at": "2026-07-22T05:50:00Z",
            "started_at": "2026-07-22T05:48:00Z",
        }
        self.store.ingest({**base, "vms": ["ns1/m-1"], "cmdline": ["vstorm", "--first"]})
        self.store.ingest(
            {
                **base,
                "vms": ["ns1/m-2"],
                "vm_dv_created": {"m-1": 1784699280},
                "cmdline": ["vstorm", "--second"],
            }
        )
        row = self.store._conn.execute(
            "SELECT run_meta_json FROM batch_vms WHERE batch_id = 'cmd8' AND vm_name = 'm-1'"
        ).fetchone()
        self.assertEqual(json.loads(row["run_meta_json"])["cmdline"], ["vstorm", "--first"])

    def test_run_meta_backfill_retries_after_interrupted_migration(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "cmd7",
                "basename": "r",
                "total_vms": 1,
                "vms": ["ns1/r-1"],
                "cmdline": ["vstorm", "--vms=1"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
            }
        )
        # Column exists (ALTER done) but the backfill never finished.
        self.store._conn.execute("UPDATE batch_vms SET run_meta_json = NULL")
        self.store._conn.execute("PRAGMA user_version = 1")
        self.store._conn.commit()
        self.store.close()
        store2 = wr.Store(Path(self._td.name))
        try:
            row = store2._conn.execute(
                "SELECT run_meta_json FROM batch_vms WHERE vm_name = 'r-1'"
            ).fetchone()
            self.assertEqual(json.loads(row["run_meta_json"])["cmdline"], ["vstorm", "--vms=1"])
        finally:
            store2.close()

    def test_get_result_reads_legacy_bare_cmdline_list(self) -> None:
        rec = self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "result",
                "source": "guest",
                "workload_kind": "hammerdb",
                "batch_id": "cmd4",
                "vm_name": "old-vm",
                "hostname": "old-vm",
                "status": "ok",
                "reported_at": "2026-07-22T06:00:00Z",
            }
        )
        self.store._conn.execute(
            "INSERT OR REPLACE INTO batch_vms (batch_id, vm_name, namespace, run_meta_json)"
            " VALUES ('cmd4', 'old-vm', 'ns9', ?)",
            (json.dumps(["vstorm", "--vms=1"]),),
        )
        run = self.store.get_result("cmd4", rec["result_id"])["vstorm_run"]
        self.assertEqual(run, {"namespace": "ns9", "cmdline": ["vstorm", "--vms=1"]})

    def test_get_vm_returns_the_vms_vstorm_run(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "cmd5",
                "basename": "z",
                "total_vms": 1,
                "vms": ["ns2/z-vm"],
                "cmdline": ["vstorm", "--vms=1"],
                "storage_class": "sc-z",
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
            }
        )
        run = self.store.get_vm("cmd5", "z-vm")["vstorm_run"]
        self.assertEqual(run["namespace"], "ns2")
        self.assertEqual(run["storage_class"], "sc-z")
        self.assertEqual(run["cmdline"], ["vstorm", "--vms=1"])
        self.assertIsNone(self.store.get_vm("cmd5", "nope")["vstorm_run"])

    def test_get_result_vstorm_run_is_none_for_unknown_vm(self) -> None:
        rec = self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "result",
                "source": "guest",
                "workload_kind": "hammerdb",
                "batch_id": "cmd2",
                "vm_name": "lonely-vm",
                "hostname": "lonely-vm",
                "status": "ok",
                "reported_at": "2026-07-22T06:00:00Z",
            }
        )
        self.assertIsNone(self.store.get_result("cmd2", rec["result_id"])["vstorm_run"])

    def test_manifest_repost_without_stopped_at_keeps_stored_bounds(self) -> None:
        base = {
            "schema_version": 1,
            "record_type": "manifest",
            "source": "vstorm",
            "batch_id": "bound1",
            "basename": "fio-rhel9",
            "total_vms": 1,
            "vms": ["ns1/fio-rhel9-bound1-1"],
            "reported_at": "2026-07-22T05:50:00Z",
        }
        self.store.ingest(
            {**base, "started_at": "2026-07-22T05:48:00Z", "stopped_at": "2026-07-22T05:58:00Z"}
        )
        # Progress manifest: no stopped_at yet; must not raise TypeError.
        self.store.ingest({**base, "started_at": "2026-07-22T05:49:00Z"})
        batch = self.store.get_batch("bound1")
        assert batch is not None
        self.assertEqual(batch["started_at"], wr._payload_unix(base | {"s": "2026-07-22T05:48:00Z"}, "s"))
        self.assertEqual(batch["stopped_at"], wr._payload_unix(base | {"s": "2026-07-22T05:58:00Z"}, "s"))

    def test_list_results_filter_includes_legacy_alias(self) -> None:
        self.store.ingest(_fio_payload(batch_id="f1", cycle=1))
        # Simulate a pre-rename row still labeled cycle
        with self.store._lock:
            self.store._conn.execute(
                """
                UPDATE results SET record_type = 'cycle'
                WHERE batch_id = 'f1'
                """
            )
            self.store._conn.commit()
        listed = self.store.list_results("f1", record_type="result")
        self.assertEqual(listed["total"], 1)


class TestStorePolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.store = wr.Store(Path(self._td.name))

    def tearDown(self) -> None:
        self.store._conn.close()
        self._td.cleanup()

    def test_get_policy_creates_from_defaults(self) -> None:
        p = self.store.get_policy(
            "p1", "vm1", default_mode="count", default_remaining=3
        )
        self.assertEqual(p["mode"], "count")
        self.assertEqual(p["remaining"], 3)
        self.assertTrue(p["run"])
        self.assertEqual(p["revision"], 1)

    def test_once_stored_as_count_remaining_one(self) -> None:
        p = self.store.set_policy("p1", "vm1", mode="once")
        self.assertEqual(p["mode"], "count")
        self.assertEqual(p["remaining"], 1)
        self.assertTrue(p["run"])

    def test_stop_collapses_to_idle(self) -> None:
        self.store.set_policy("p1", "vm1", mode="forever")
        p = self.store.set_policy("p1", "vm1", mode="stop")
        self.assertEqual(p["mode"], "idle")
        self.assertEqual(p["remaining"], 0)
        self.assertFalse(p["run"])

    def test_result_ingest_decrements_remaining(self) -> None:
        self.store.set_policy("p1", "vm1", mode="count", remaining=2)
        self.store.ingest(_fio_payload(batch_id="p1", vm="vm1", cycle=1))
        p = self.store.get_policy("p1", "vm1")
        self.assertEqual(p["mode"], "count")
        self.assertEqual(p["remaining"], 1)
        self.store.ingest(_fio_payload(batch_id="p1", vm="vm1", cycle=2))
        p = self.store.get_policy("p1", "vm1")
        self.assertEqual(p["mode"], "idle")
        self.assertEqual(p["remaining"], 0)
        self.assertFalse(p["run"])

    def test_heartbeat_does_not_decrement(self) -> None:
        self.store.set_policy("p1", "vm1", mode="count", remaining=2)
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "p1",
                "vm_name": "vm1",
                "agent_state": "running",
                "reported_at": "2026-07-22T05:52:03Z",
            }
        )
        p = self.store.get_policy("p1", "vm1")
        self.assertEqual(p["remaining"], 2)
        self.assertEqual(p["agent_state"], "running")

    def test_result_clears_running_agent_state(self) -> None:
        self.store.set_policy("p1", "vm1", mode="idle", remaining=0)
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "p1",
                "vm_name": "vm1",
                "agent_state": "running",
                "reported_at": "2026-07-22T05:52:03Z",
            }
        )
        self.assertEqual(self.store.get_policy("p1", "vm1")["agent_state"], "running")
        self.store.ingest(_fio_payload(batch_id="p1", vm="vm1", cycle=1, status="ok"))
        self.assertEqual(self.store.get_policy("p1", "vm1")["agent_state"], "idle")
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "p1",
                "vm_name": "vm1",
                "agent_state": "running",
                "reported_at": "2026-07-22T05:53:03Z",
            }
        )
        self.store.ingest(_fio_payload(batch_id="p1", vm="vm1", cycle=2, status="fio_error"))
        self.assertEqual(self.store.get_policy("p1", "vm1")["agent_state"], "error")

    def test_result_terminal_state_is_generic_across_workloads(self) -> None:
        # A clean hammerdb result settles to idle; a failed one (non-ok status or
        # nonzero rc) must be error -- derived generically, not from fio-only names.
        self.store.ingest(_hdb_payload(batch_id="h1", vm="vmh", status="ok"))
        self.assertEqual(self.store.get_policy("h1", "vmh")["agent_state"], "idle")
        self.store.ingest(
            _hdb_payload(batch_id="h1", vm="vmh", cycle=2, status="hammerdb_error", hdb_rc=1)
        )
        self.assertEqual(self.store.get_policy("h1", "vmh")["agent_state"], "error")
        # Nonzero rc alone (status defaults to ok in the payload) is still an error.
        self.store.ingest(_hdb_payload(batch_id="h1", vm="vmh", cycle=3, hdb_rc=2))
        self.assertEqual(self.store.get_policy("h1", "vmh")["agent_state"], "error")

    def test_heartbeat_vmi_phase_in_summary(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "vmi1",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/vm-a", "ns/vm-b"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:20Z",
                "stopped_at": "2026-07-22T05:50:00Z",
            }
        )
        detail = self.store.get_batch("vmi1")
        self.assertIsNone(detail["vm_summary"]["vmi_running"])
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "vstorm",
                "workload_kind": "fio",
                "batch_id": "vmi1",
                "vm_name": "vm-a",
                "agent_state": "idle",
                "vmi_phase": "Running",
                "reported_at": "2026-07-22T05:52:03Z",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "vstorm",
                "workload_kind": "fio",
                "batch_id": "vmi1",
                "vm_name": "vm-b",
                "agent_state": "idle",
                "vmi_phase": "Pending",
                "reported_at": "2026-07-22T05:52:04Z",
            }
        )
        detail = self.store.get_batch("vmi1")
        self.assertEqual(detail["vm_summary"]["vmi_running"], 1)
        self.assertEqual(detail["vm_summary"]["running"], 0)
        vms = {v["vm_name"]: v for v in detail["vms"]}
        self.assertEqual(vms["vm-a"]["vmi_phase"], "Running")
        self.assertEqual(vms["vm-b"]["vmi_phase"], "Pending")

    def test_forever_not_decremented(self) -> None:
        self.store.set_policy("p1", "vm1", mode="forever")
        self.store.ingest(_fio_payload(batch_id="p1", vm="vm1", cycle=1))
        p = self.store.get_policy("p1", "vm1")
        self.assertEqual(p["mode"], "forever")
        self.assertTrue(p["run"])

    def test_batch_policy_fanout(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "fan",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/vm-a", "ns/vm-b"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:20Z",
                "stopped_at": "2026-07-22T05:50:00Z",
            }
        )
        out = self.store.set_batch_policy("fan", mode="once")
        self.assertEqual(out["updated"], 2)
        for name in ("vm-a", "vm-b"):
            p = self.store.get_policy("fan", name)
            self.assertEqual(p["mode"], "count")
            self.assertEqual(p["remaining"], 1)

    def test_batch_policy_subset_vm_names(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "sub",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/vm-a", "ns/vm-b"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:20Z",
                "stopped_at": "2026-07-22T05:50:00Z",
            }
        )
        out = self.store.set_batch_policy("sub", mode="forever", vm_names=["vm-a"])
        self.assertEqual(out["updated"], 1)
        self.assertEqual(self.store.get_policy("sub", "vm-a")["mode"], "forever")
        self.assertEqual(self.store.get_policy("sub", "vm-b")["mode"], "idle")

    def test_count_requires_remaining(self) -> None:
        with self.assertRaises(ValueError):
            self.store.set_policy("p1", "vm1", mode="count")


class TestStoreQueries(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.store = wr.Store(Path(self._td.name))
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "q1",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/vm1", "ns/vm2"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:20Z",
                "stopped_at": "2026-07-22T05:50:00Z",
                "cloudinit": "workload/x.yaml",
                "cores": 4,
                "memory": "8Gi",
            }
        )
        self.store.ingest(_fio_payload(batch_id="q1", vm="vm1", cycle=1, iops=2000))
        self.store.ingest(_fio_payload(batch_id="q1", vm="vm2", cycle=1, iops=1000))
        self.store.set_policy("q1", "vm1", mode="idle")
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "q1",
                "vm_name": "vm1",
                "agent_state": "idle",
                "reported_at": "2026-07-22T05:55:00Z",
            }
        )

    def tearDown(self) -> None:
        self.store._conn.close()
        self._td.cleanup()

    def test_list_batches_and_filter(self) -> None:
        result = self.store.list_batches(q="q1")
        items = result["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["cycle_count"], 2)
        self.assertIn("vm_summary", items[0])
        self.assertIn("facets", result)
        self.assertIn("q1", result["facets"]["batch_ids"])

    def test_list_batches_filters_by_namespace_api_server_date(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "q2",
                "basename": "fedora",
                "total_vms": 1,
                "vms": ["q2-ns-1/fedora-1"],
                "namespaces": ["q2-ns-1"],
                "reported_at": "2026-07-27T12:00:00Z",
                "started_at": "2026-07-27T11:00:00Z",
                "stopped_at": "2026-07-27T11:05:00Z",
                "cluster": {
                    "api_server": "https://api.vlan622.rdu2.scalelab.redhat.com:6443",
                    "worker_nodes": 6,
                    "master_nodes": 3,
                },
            }
        )
        by_ns = self.store.list_batches(namespace="q2-ns")
        self.assertEqual([x["batch_id"] for x in by_ns["items"]], ["q2"])
        by_api = self.store.list_batches(api_server="vlan622")
        self.assertEqual([x["batch_id"] for x in by_api["items"]], ["q2"])
        by_batch = self.store.list_batches(batch_id="q1")
        self.assertEqual([x["batch_id"] for x in by_batch["items"]], ["q1"])
        by_day = self.store.list_batches(date="2026-07-22")
        self.assertEqual([x["batch_id"] for x in by_day["items"]], ["q1"])
        self.assertIn(
            "https://api.vlan622.rdu2.scalelab.redhat.com:6443",
            by_ns["facets"]["api_servers"],
        )

    def test_list_batches_persists_meta_without_reloading_manifest(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "meta1",
                "basename": "rhel9",
                "total_vms": 100,
                "vms": [f"ns/vm-{i}" for i in range(100)],
                "namespaces": ["ns-a", "ns-b"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "cluster": {"api_server": "https://api.example.test:6443"},
            }
        )
        row = self.store._conn.execute(
            "SELECT api_server, namespaces_json FROM batches WHERE batch_id = ?",
            ("meta1",),
        ).fetchone()
        self.assertEqual(row["api_server"], "https://api.example.test:6443")
        self.assertEqual(json.loads(row["namespaces_json"]), ["ns-a", "ns-b"])

        loads = {"n": 0}
        orig = self.store._load_result_payload

        def counting_load(result_id: str):
            loads["n"] += 1
            return orig(result_id)

        self.store._load_result_payload = counting_load  # type: ignore[method-assign]
        try:
            listed = self.store.list_batches(batch_id="meta1")
        finally:
            self.store._load_result_payload = orig  # type: ignore[method-assign]
        self.assertEqual(loads["n"], 0)
        item = listed["items"][0]
        self.assertEqual(item["api_server"], "https://api.example.test:6443")
        self.assertEqual(item["namespaces"], ["ns-a", "ns-b"])
        self.assertEqual(item["vm_summary"]["configured"], 100)
        self.assertEqual(item["vm_summary"]["waiting"], 100)
        self.assertEqual(item["vm_summary"]["checked_in"], 0)

    def test_list_batches_backfills_legacy_meta_once(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "legacy1",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/a", "ns/b"],
                "namespaces": ["ns"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "cluster": {"api_server": "https://api.legacy.test:6443"},
            }
        )
        # Simulate pre-migration row: columns exist but list meta never written.
        self.store._conn.execute(
            """
            UPDATE batches
            SET api_server = NULL, namespaces_json = NULL
            WHERE batch_id = ?
            """,
            ("legacy1",),
        )
        self.store._conn.commit()

        loads = {"n": 0}
        orig = self.store._load_result_payload

        def counting_load(result_id: str):
            loads["n"] += 1
            return orig(result_id)

        self.store._load_result_payload = counting_load  # type: ignore[method-assign]
        try:
            first = self.store.list_batches(batch_id="legacy1")
            self.assertEqual(loads["n"], 1)
            second = self.store.list_batches(batch_id="legacy1")
            self.assertEqual(loads["n"], 1)
        finally:
            self.store._load_result_payload = orig  # type: ignore[method-assign]

        self.assertEqual(first["items"][0]["api_server"], "https://api.legacy.test:6443")
        self.assertEqual(second["items"][0]["namespaces"], ["ns"])
        row = self.store._conn.execute(
            "SELECT api_server, namespaces_json FROM batches WHERE batch_id = ?",
            ("legacy1",),
        ).fetchone()
        self.assertEqual(row["api_server"], "https://api.legacy.test:6443")
        self.assertEqual(json.loads(row["namespaces_json"]), ["ns"])

    def test_list_batches_uses_denormalized_stats_without_cycle_scan(self) -> None:
        calls = {"n": 0}
        orig = self.store._cycle_stats

        def counting_stats(batch_id: str):
            calls["n"] += 1
            return orig(batch_id)

        self.store._cycle_stats = counting_stats  # type: ignore[method-assign]
        try:
            self.store.list_batches(q="q1")
            self.assertEqual(calls["n"], 0)
        finally:
            self.store._cycle_stats = orig  # type: ignore[method-assign]

        row = self.store._conn.execute(
            "SELECT list_sort_at, vm_summary_json FROM batches WHERE batch_id = ?",
            ("q1",),
        ).fetchone()
        self.assertIsNotNone(row["list_sort_at"])
        self.assertIsNotNone(row["vm_summary_json"])

    def test_list_batch_vms_paginates_without_full_payload(self) -> None:
        vms = [f"ns/vm-{i:04d}" for i in range(250)]
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "page1",
                "basename": "rhel9",
                "total_vms": 250,
                "vms": vms,
                "namespaces": ["ns"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "dv_created_at": "2026-07-28T11:01:00Z",
                "vm_dv_created": {f"vm-{i:04d}": "2026-07-28T11:01:00Z" for i in range(250)},
                "cluster": {"api_server": "https://api.page.test:6443"},
            }
        )
        indexed = self.store._conn.execute(
            "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", ("page1",)
        ).fetchone()["c"]
        self.assertEqual(indexed, 250)

        page = self.store.list_batch_vms("page1", limit=100, offset=100)
        assert page is not None
        self.assertEqual(page["total"], 250)
        self.assertEqual(page["limit"], 100)
        self.assertEqual(page["offset"], 100)
        self.assertEqual(len(page["items"]), 100)
        self.assertEqual(page["items"][0]["vm_name"], "vm-0100")
        self.assertEqual(page["items"][-1]["vm_name"], "vm-0199")

        summary = self.store.get_batch("page1", view="summary")
        assert summary is not None
        self.assertEqual(summary["view"], "summary")
        self.assertNotIn("vms", summary["batch_payload"] or {})
        self.assertNotIn("vm_dv_created", summary["batch_payload"] or {})
        self.assertEqual(summary["batch_payload"].get("cluster", {}).get("api_server"),
                         "https://api.page.test:6443")
        # Summary boot stubs only include VMs with boots; none yet.
        self.assertEqual(summary["vms"], [])
        self.assertEqual(summary["series"], [])
        self.assertIsNone(summary.get("boot_stats"))

        loads = {"n": 0}
        orig = self.store._load_result_payload

        def counting_load(result_id: str):
            loads["n"] += 1
            return orig(result_id)

        self.store._load_result_payload = counting_load  # type: ignore[method-assign]
        try:
            again = self.store.list_batch_vms("page1", limit=50, offset=0)
            self.store.get_batch("page1", view="summary")
        finally:
            self.store._load_result_payload = orig  # type: ignore[method-assign]
        self.assertEqual(loads["n"], 0)
        self.assertEqual(len(again["items"]), 50)

    def test_list_batch_vms_sorts_by_duration_columns(self) -> None:
        base = "2026-07-28T11:00:00Z"
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "sort1",
                "basename": "rhel9",
                "total_vms": 3,
                "vms": ["vm-fast", "vm-slow", "vm-missing"],
                "namespaces": ["ns"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": base,
                "dv_created_at": base,
                "vm_dv_created": {
                    "vm-fast": "2026-07-28T11:00:00Z",
                    "vm-slow": "2026-07-28T11:00:00Z",
                    "vm-missing": "2026-07-28T11:00:00Z",
                },
                "vm_dv_bound": {
                    "vm-fast": "2026-07-28T11:00:30Z",
                    "vm-slow": "2026-07-28T11:02:00Z",
                },
            }
        )
        for vm_name, boot_iso in (
            ("vm-fast", "2026-07-28T11:01:00Z"),
            ("vm-slow", "2026-07-28T11:05:00Z"),
        ):
            self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "heartbeat",
                    "source": "guest",
                    "workload_kind": "boot",
                    "batch_id": "sort1",
                    "vm_name": vm_name,
                    "boot_timestamp": boot_iso,
                    "reported_at": boot_iso,
                }
            )

        by_dv = self.store.list_batch_vms(
            "sort1", limit=10, offset=0, sort="dv_creation_s", order="asc"
        )
        assert by_dv is not None
        self.assertEqual(by_dv["sort"], "dv_creation_s")
        self.assertEqual(by_dv["order"], "asc")
        self.assertEqual(
            [x["vm_name"] for x in by_dv["items"]],
            ["vm-fast", "vm-slow", "vm-missing"],
        )

        by_dv_desc = self.store.list_batch_vms(
            "sort1", limit=10, offset=0, sort="dv_creation_s", order="desc"
        )
        assert by_dv_desc is not None
        self.assertEqual(
            [x["vm_name"] for x in by_dv_desc["items"]],
            ["vm-slow", "vm-fast", "vm-missing"],
        )

        by_ready = self.store.list_batch_vms(
            "sort1", limit=10, offset=0, sort="vm_ready_s", order="asc"
        )
        assert by_ready is not None
        self.assertEqual(by_ready["sort"], "vm_ready_s")
        self.assertEqual(
            [x["vm_name"] for x in by_ready["items"]],
            ["vm-fast", "vm-slow", "vm-missing"],
        )

        by_provision = self.store.list_batch_vms(
            "sort1", limit=10, offset=0, sort="vm_provision_s", order="asc"
        )
        assert by_provision is not None
        self.assertEqual(by_provision["sort"], "vm_provision_s")
        self.assertEqual(
            [x["vm_name"] for x in by_provision["items"]],
            ["vm-fast", "vm-slow", "vm-missing"],
        )

        by_boot = self.store.list_batch_vms(
            "sort1", limit=10, offset=0, sort="boot_timestamp", order="asc"
        )
        assert by_boot is not None
        self.assertEqual(by_boot["sort"], "boot_timestamp")
        self.assertEqual(
            [x["vm_name"] for x in by_boot["items"]],
            ["vm-fast", "vm-slow", "vm-missing"],
        )

        by_boot_desc = self.store.list_batch_vms(
            "sort1", limit=10, offset=0, sort="boot_timestamp", order="desc"
        )
        assert by_boot_desc is not None
        self.assertEqual(
            [x["vm_name"] for x in by_boot_desc["items"]],
            ["vm-slow", "vm-fast", "vm-missing"],
        )

    def test_ensure_batch_vm_index_backfills_legacy_rows(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "bf1",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/alpha", "beta"],  # bare name + namespaced
                "namespaces": ["ns"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "dv_created_at": "2026-07-28T11:01:00Z",
                "dv_created": ["dv-a", "dv-b"],
                "pvc_created": ["pvc-a", "pvc-b"],
                "snapshots": ["snap-1"],
                "vm_dv_created": {"alpha": "2026-07-28T11:01:10Z"},
                "vm_dv_bound": {"alpha": "2026-07-28T11:01:20Z"},
                "vm_data_dv_created": {"alpha": "2026-07-28T11:01:30Z"},
                "vm_data_dv_bound": {"alpha": "2026-07-28T11:01:40Z"},
                "vm_ssh_ready": {"alpha": "2026-07-28T11:02:00Z"},
                "cluster": {"api_server": "https://api.bf.test:6443"},
            }
        )
        # Simulate pre-index DB: wipe index + summary.
        self.store._conn.execute("DELETE FROM batch_vms WHERE batch_id = ?", ("bf1",))
        self.store._conn.execute(
            "UPDATE batches SET summary_json = NULL WHERE batch_id = ?", ("bf1",)
        )
        self.store._conn.commit()
        self.assertEqual(
            self.store._conn.execute(
                "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", ("bf1",)
            ).fetchone()["c"],
            0,
        )

        page = self.store.list_batch_vms("bf1", limit=10, offset=0)
        assert page is not None
        self.assertEqual(page["total"], 2)
        by_name = {x["vm_name"]: x for x in page["items"]}
        self.assertIn("alpha", by_name)
        self.assertIn("beta", by_name)
        self.assertEqual(by_name["alpha"]["namespace"], "ns")
        self.assertIsNone(by_name["beta"]["namespace"])
        self.assertEqual(
            by_name["alpha"]["pvc_bound_at_unix"],
            wr._coerce_unix("2026-07-28T11:01:20Z"),
        )
        self.assertEqual(
            by_name["alpha"]["data_dv_created_at_unix"],
            wr._coerce_unix("2026-07-28T11:01:30Z"),
        )
        self.assertEqual(
            by_name["alpha"]["data_pvc_bound_at_unix"],
            wr._coerce_unix("2026-07-28T11:01:40Z"),
        )
        self.assertEqual(
            by_name["alpha"]["ssh_ready_at_unix"],
            wr._coerce_unix("2026-07-28T11:02:00Z"),
        )

        summary = self.store.get_batch("bf1", view="summary")
        assert summary is not None
        self.assertEqual(summary["dv_count"], 2)
        self.assertEqual(summary["pvc_count"], 2)
        self.assertEqual(summary["snapshot_count"], 1)
        self.assertEqual(summary["namespaces"], ["ns"])
        row = self.store._conn.execute(
            "SELECT summary_json FROM batches WHERE batch_id = ?", ("bf1",)
        ).fetchone()
        self.assertIsNotNone(row["summary_json"])

    def test_summary_includes_boot_stubs_and_policy_ui_statuses(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "ui1",
                "basename": "rhel9",
                "total_vms": 3,
                "vms": ["ns/run-vm", "ns/idle-vm", "ns/wait-vm"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "dv_created_at": "2026-07-28T11:01:00Z",
                "vm_dv_created": {
                    "run-vm": "2026-07-28T11:01:00Z",
                    "idle-vm": "2026-07-28T11:01:00Z",
                    "wait-vm": "2026-07-28T11:01:00Z",
                },
            }
        )
        self.store.set_policy("ui1", "run-vm", mode="forever")
        self.store.set_policy("ui1", "idle-vm", mode="idle")
        self.store.set_policy("ui1", "err-vm", mode="count", remaining=1)
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "ui1",
                "vm_name": "run-vm",
                "agent_state": "running",
                "vmi_phase": "Running",
                "boot_timestamp": "2026-07-28T11:05:00Z",
                "reported_at": "2026-07-28T11:05:00Z",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "ui1",
                "vm_name": "idle-vm",
                "agent_state": "idle",
                "boot_timestamp": "2026-07-28T11:06:00Z",
                "reported_at": "2026-07-28T11:06:00Z",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "ui1",
                "vm_name": "err-vm",
                "agent_state": "error",
                "reported_at": "2026-07-28T11:07:00Z",
            }
        )
        # Done (idle, no more work expected) despite an ancient last_poll_at --
        # a one-shot guest that finished long ago must not read as "stale".
        self.store._conn.execute(
            """
            UPDATE vm_policies
            SET agent_state = 'idle', last_poll_at = 1, mode = 'idle', remaining = 0
            WHERE batch_id = ? AND vm_name = ?
            """,
            ("ui1", "idle-vm"),
        )
        self.store._conn.commit()

        page = self.store.list_batch_vms("ui1", limit=50, offset=0)
        assert page is not None
        # wait-vm from manifest + err-vm from policy sync
        self.assertGreaterEqual(page["total"], 4)
        by_name = {x["vm_name"]: x for x in page["items"]}
        self.assertEqual(by_name["run-vm"]["ui_status"], "running")
        self.assertEqual(by_name["err-vm"]["ui_status"], "error")
        self.assertEqual(by_name["idle-vm"]["ui_status"], "idle")
        self.assertEqual(by_name["wait-vm"]["ui_status"], "waiting")

        self.store.set_policy("ui1", "idle-vm", mode="count", remaining=3)
        self.store._conn.execute(
            """
            UPDATE vm_policies
            SET agent_state = NULL, last_poll_at = ?
            WHERE batch_id = ? AND vm_name = ?
            """,
            (int(time.time()), "ui1", "idle-vm"),
        )
        self.store._conn.commit()
        page2 = self.store.list_batch_vms("ui1", limit=50, offset=0)
        assert page2 is not None
        by_name2 = {x["vm_name"]: x for x in page2["items"]}
        self.assertEqual(by_name2["idle-vm"]["ui_status"], "queued")

        summary = self.store.get_batch("ui1", view="summary")
        assert summary is not None
        self.assertEqual(summary["vms"], [])
        self.assertIsNone(summary.get("boot_stats"))
        self.assertEqual(summary["vm_summary"]["vmi_running"], 1)

    def test_policy_stale_only_when_more_work_is_expected(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "stale1",
                "basename": "rhel9",
                "total_vms": 2,
                "vms": ["ns/soak-vm", "ns/done-vm"],
                "reported_at": "2026-07-28T12:00:00Z",
            }
        )
        # soak-vm: forever mode but no contact in a long time -> genuinely stale.
        self.store.set_policy("stale1", "soak-vm", mode="forever")
        self.store._conn.execute(
            "UPDATE vm_policies SET last_poll_at = 1 WHERE batch_id = ? AND vm_name = ?",
            ("stale1", "soak-vm"),
        )
        # done-vm: a one-shot that finished long ago -> idle, not stale, no
        # matter how old last_poll_at is (no more contact is ever expected).
        self.store.set_policy("stale1", "done-vm", mode="idle", remaining=0)
        self.store._conn.execute(
            "UPDATE vm_policies SET last_poll_at = 1, agent_state = 'idle' "
            "WHERE batch_id = ? AND vm_name = ?",
            ("stale1", "done-vm"),
        )
        self.store._conn.commit()
        page = self.store.list_batch_vms("stale1", limit=10, offset=0)
        assert page is not None
        by_name = {x["vm_name"]: x for x in page["items"]}
        self.assertEqual(by_name["soak-vm"]["ui_status"], "stale")
        self.assertEqual(by_name["done-vm"]["ui_status"], "idle")

        # The batch-summary view must not trust a cached vm_summary_json either:
        # "stale" is time-based, so a cache baked in earlier (e.g. before this
        # fix, or simply because no new ingest/policy call has happened since)
        # would otherwise show "stale" forever for a VM that's done for good.
        self.store._conn.execute(
            "UPDATE batches SET vm_summary_json = ? WHERE batch_id = ?",
            (
                json.dumps(
                    {
                        "configured": 2,
                        "checked_in": 2,
                        "idle": 0,
                        "running": 0,
                        "queued": 0,
                        "waiting": 0,
                        "error": 0,
                        "stale": 2,
                        "vmi_running": None,
                    }
                ),
                "stale1",
            ),
        )
        self.store._conn.commit()
        summary = self.store.get_batch("stale1", view="summary")
        assert summary is not None
        self.assertEqual(summary["vm_summary"]["stale"], 1)
        self.assertEqual(summary["vm_summary"]["idle"], 1)

    def test_list_batch_vms_unknown_and_result_only_batch(self) -> None:
        self.assertIsNone(self.store.list_batch_vms("missing-batch"))
        self.store.ingest(_fio_payload(batch_id="res-only", vm="solo"))
        page = self.store.list_batch_vms("res-only", limit=10, offset=0)
        assert page is not None
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["vm_name"], "solo")
        self.assertIsNotNone(page["items"][0]["boot_timestamp_unix"])

    def test_list_batch_vms_exposes_latest_job_fields(self) -> None:
        self.store.ingest(_fio_payload(batch_id="lj1", vm="vm1", cycle=1))
        self.store.ingest(_hdb_payload(batch_id="lj1", vm="vm1", cycle=2, tpm=5000.0, nopm=2000.0))
        page = self.store.list_batch_vms("lj1", limit=10, offset=0)
        assert page is not None
        item = page["items"][0]
        self.assertEqual(item["vm_name"], "vm1")
        # The hammerdb cycle (2) is newer than the fio cycle (1) -> it wins.
        self.assertEqual(item["latest_job_type"], "hammerdb-pg")
        newest = self.store.get_vm("lj1", "vm1")["cycles"][0]["result_id"]
        self.assertEqual(item["latest_job_result_id"], newest)
        self.assertEqual(item["latest_job_status"], "ok")
        self.assertEqual(item["latest_job_rc"], 0)
        self.assertIsNotNone(item["latest_job_started_at"])
        self.assertIsNotNone(item["latest_job_stopped_at"])
        self.assertEqual(item["latest_job_duration_s"], 70)
        self.assertEqual(item["latest_job_tpm"], 5000.0)
        self.assertEqual(item["latest_job_nopm"], 2000.0)
        self.assertIsNone(item["latest_job_iops"])
        self.assertIsNone(item["latest_job_bw_bytes"])

    def test_list_batch_vms_sorts_by_latest_job_stop(self) -> None:
        stops = (("vm1", "05:52"), ("vm2", "05:54"), ("vm3", None), ("vm4", "05:53"))
        for vm, stop in stops:
            payload = _fio_payload(batch_id="js1", vm=vm)
            if stop is None:
                del payload["fio_stop"]
            else:
                payload["fio_stop"] = f"2026-07-22T{stop}:00Z"
            self.store.ingest(payload)

        def names(order: str) -> list[str]:
            page = self.store.list_batch_vms("js1", sort="job_stop", order=order)
            assert page is not None
            return [i["vm_name"] for i in page["items"]]

        # VMs without a stop time stay last in either direction.
        self.assertEqual(names("desc"), ["vm2", "vm4", "vm1", "vm3"])
        self.assertEqual(names("asc"), ["vm1", "vm4", "vm2", "vm3"])

    def test_list_batch_vms_snapshot_keeps_pages_stable(self) -> None:
        def report(vm: str, stop: str, cycle: int = 1) -> None:
            payload = _fio_payload(batch_id="snap1", vm=vm, cycle=cycle)
            payload["fio_stop"] = f"2026-07-22T{stop}:00Z"
            self.store.ingest(payload)

        def page(offset: int, snapshot: int | None) -> dict:
            result = self.store.list_batch_vms(
                "snap1", limit=1, offset=offset, sort="job_stop", order="desc", snapshot=snapshot
            )
            assert result is not None
            return result

        report("vm1", "05:52")
        report("vm2", "05:53")
        first = page(0, None)
        self.assertEqual(first["items"][0]["vm_name"], "vm2")
        # vm1 finishes another job and would now sort first.
        report("vm1", "05:59", cycle=2)
        second = page(1, first["snapshot"])
        self.assertEqual(second["items"][0]["vm_name"], "vm1")
        self.assertEqual(second["snapshot"], first["snapshot"])
        self.assertEqual(page(0, None)["items"][0]["vm_name"], "vm1")

    def test_list_batch_vms_exposes_latency_per_transaction(self) -> None:
        payload = _hdb_payload(batch_id="lj5", vm="vm1")
        payload["hammerdb_report"] = {
            "latency": {"NEWORD": {"p50_ms": 1.5}, "OSTAT": {"p99_ms": 0.5}}
        }
        self.store.ingest(payload)
        page = self.store.list_batch_vms("lj5", limit=10, offset=0)
        assert page is not None
        item = page["items"][0]
        self.assertEqual(item["latest_job_neword_p50_ms"], 1.5)
        self.assertEqual(item["latest_job_ostat_p99_ms"], 0.5)
        self.assertIsNone(item["latest_job_payment_p95_ms"])

    def test_neword_latency_in_vm_list_and_detail(self) -> None:
        with_latency = _hdb_payload(batch_id="lat1", vm="vm1")
        with_latency["hammerdb_report"] = {
            "latency": {"NEWORD": {"p95_ms": 2.34, "p99_ms": 4.797}}
        }
        self.store.ingest(with_latency)
        self.store.ingest(_hdb_payload(batch_id="lat1", vm="vm2"))
        page = self.store.list_batch_vms("lat1", limit=10, offset=0)
        assert page is not None
        items = {item["vm_name"]: item for item in page["items"]}
        for vm, p95, p99 in (("vm1", 2.34, 4.797), ("vm2", None, None)):
            self.assertEqual(items[vm]["latest_job_neword_p95_ms"], p95)
            self.assertEqual(items[vm]["latest_job_neword_p99_ms"], p99)
            detail = self.store.get_vm("lat1", vm)
            assert detail is not None
            self.assertEqual(detail["cycles"][0]["neword_p95_ms"], p95)
            self.assertEqual(detail["cycles"][0]["neword_p99_ms"], p99)

    def test_list_batch_vms_exposes_fio_metrics_and_error_message(self) -> None:
        self.store.ingest(
            _fio_payload(batch_id="lj4", vm="vm1", iops=2000.0, bw=8192000.0, fio_rc=1, status="fio_error")
        )
        page = self.store.list_batch_vms("lj4", limit=10, offset=0)
        assert page is not None
        item = page["items"][0]
        self.assertEqual(item["latest_job_type"], "fio")
        self.assertEqual(item["latest_job_status"], "fio_error")
        self.assertEqual(item["latest_job_rc"], 1)
        self.assertEqual(item["latest_job_iops"], 2000.0)
        self.assertEqual(item["latest_job_bw_bytes"], 8192000.0)
        self.assertEqual(item["latest_job_error_message"], "fio failed")
        self.assertIsNone(item["latest_job_tpm"])
        self.assertIsNone(item["latest_job_nopm"])

    def test_list_batch_vms_failed_only_filters_and_recomputes_total(self) -> None:
        self.store.ingest(_fio_payload(batch_id="lj2", vm="vm-ok", fio_rc=0, status="ok"))
        self.store.ingest(
            _fio_payload(batch_id="lj2", vm="vm-bad", fio_rc=1, status="fio_error")
        )
        page_all = self.store.list_batch_vms("lj2", limit=10, offset=0)
        assert page_all is not None
        self.assertEqual(page_all["total"], 2)
        names_all = {it["vm_name"] for it in page_all["items"]}
        self.assertEqual(names_all, {"vm-ok", "vm-bad"})

        page_failed = self.store.list_batch_vms("lj2", limit=10, offset=0, failed_only=True)
        assert page_failed is not None
        self.assertEqual(page_failed["total"], 1)
        self.assertEqual(page_failed["items"][0]["vm_name"], "vm-bad")

    def test_list_batch_vms_failed_only_excludes_vms_without_a_job_yet(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "lj3",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns/vm-pending"],
                "reported_at": "2026-07-22T05:50:00Z",
            }
        )
        page = self.store.list_batch_vms("lj3", limit=10, offset=0, failed_only=True)
        assert page is not None
        self.assertEqual(page["total"], 0)
        self.assertEqual(page["items"], [])

    def test_list_batch_vms_failed_only_includes_setup_error_with_no_result(self) -> None:
        # A guest-side setup_error (record_type "error", no "result" row ever
        # produced) must still be picked up as the VM's latest job, so Failed
        # only lists it instead of treating it as having no job at all.
        self.store.ingest(_fio_payload(batch_id="lj4", vm="vm-ok", fio_rc=0, status="ok"))
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "error",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "lj4",
                "vm_name": "vm-setup-failed",
                "status": "setup_error",
                "error_message": "no data disk",
                "reported_at": "2026-07-22T05:55:00Z",
            }
        )
        page_all = self.store.list_batch_vms("lj4", limit=10, offset=0)
        assert page_all is not None
        self.assertEqual(page_all["total"], 2)
        by_name = {it["vm_name"]: it for it in page_all["items"]}
        self.assertEqual(by_name["vm-setup-failed"]["latest_job_status"], "setup_error")

        page_failed = self.store.list_batch_vms("lj4", limit=10, offset=0, failed_only=True)
        assert page_failed is not None
        self.assertEqual(page_failed["total"], 1)
        self.assertEqual(page_failed["items"][0]["vm_name"], "vm-setup-failed")

    def test_summary_recovers_from_corrupt_summary_json(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "badsum",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns/vm1"],
                "namespaces": ["ns"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "cluster": {"api_server": "https://api.badsum.test:6443"},
            }
        )
        self.store._conn.execute(
            "UPDATE batches SET summary_json = ? WHERE batch_id = ?",
            ("{not-json", "badsum"),
        )
        self.store._conn.commit()
        summary = self.store.get_batch("badsum", view="summary")
        assert summary is not None
        self.assertEqual(
            summary["batch_payload"]["cluster"]["api_server"],
            "https://api.badsum.test:6443",
        )
        # Persisted repaired summary
        row = self.store._conn.execute(
            "SELECT summary_json FROM batches WHERE batch_id = ?", ("badsum",)
        ).fetchone()
        self.assertTrue(row["summary_json"].startswith("{"))

    def test_map_only_vm_names_indexed_and_delete_clears_batch_vms(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "maponly",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": [],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "vm_dv_created": {"ghost": "2026-07-28T11:01:00Z"},
            }
        )
        page = self.store.list_batch_vms("maponly", limit=10, offset=0)
        assert page is not None
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["vm_name"], "ghost")
        self.assertTrue(self.store.delete_batch("maponly"))
        self.assertEqual(
            self.store._conn.execute(
                "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", ("maponly",)
            ).fetchone()["c"],
            0,
        )

    def test_summary_edge_cases_no_payload_and_corrupt_namespaces(self) -> None:
        # Results-only batch: no summary_json / batch_result_id.
        self.store.ingest(_fio_payload(batch_id="edge1", vm="solo"))
        summary = self.store.get_batch("edge1", view="summary")
        assert summary is not None
        self.assertEqual(summary["view"], "summary")
        self.assertEqual(summary["batch_payload"], {})
        self.assertEqual(summary["vms"], [])
        self.assertIsNone(summary.get("boot_stats"))

        self.assertIsNone(
            self.store._load_summary_payload(
                {"batch_id": "edge1", "summary_json": None, "batch_result_id": None}
            )
        )
        self.assertEqual(self.store._boot_map_for_names("edge1", []), {})

        # Corrupt namespaces_json with empty summary namespaces falls back gracefully.
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "edge2",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns/vm1"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
            }
        )
        self.store._conn.execute(
            """
            UPDATE batches
            SET namespaces_json = ?, summary_json = ?
            WHERE batch_id = ?
            """,
            ("{bad", json.dumps({"batch_id": "edge2", "record_type": "manifest"}), "edge2"),
        )
        self.store._conn.commit()
        summary2 = self.store.get_batch("edge2", view="summary")
        assert summary2 is not None
        self.assertEqual(summary2["namespaces"], [])

        # ensure_batch_vm_index no-ops when there is no manifest result id.
        self.store._conn.execute("DELETE FROM batch_vms WHERE batch_id = ?", ("edge1",))
        self.store._conn.execute(
            "UPDATE batches SET batch_result_id = NULL WHERE batch_id = ?", ("edge1",)
        )
        self.store._conn.commit()
        self.store._ensure_batch_vm_index("edge1")
        self.assertEqual(
            self.store._conn.execute(
                "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", ("edge1",)
            ).fetchone()["c"],
            0,
        )

    def test_policy_idle_status_on_paginated_vms(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "idle1",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns/vm1"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
            }
        )
        self.store.set_policy("idle1", "vm1", mode="idle")
        self.store._conn.execute(
            """
            UPDATE vm_policies
            SET agent_state = 'idle', last_poll_at = ?
            WHERE batch_id = ? AND vm_name = ?
            """,
            (int(time.time()), "idle1", "vm1"),
        )
        self.store._conn.commit()
        page = self.store.list_batch_vms("idle1", limit=10, offset=0)
        assert page is not None
        self.assertEqual(page["items"][0]["ui_status"], "idle")

    def test_get_batch_and_ensure_index_missing_payload_file(self) -> None:
        self.store.ingest(_fio_payload(batch_id="orphan", vm="solo"))
        # Drop the batches row but keep results → get_batch still works.
        self.store._conn.execute("DELETE FROM batches WHERE batch_id = ?", ("orphan",))
        self.store._conn.commit()
        full = self.store.get_batch("orphan")
        assert full is not None
        self.assertEqual(full["batch_id"], "orphan")
        summary = self.store.get_batch("orphan", view="summary")
        assert summary is not None
        self.assertEqual(summary["view"], "summary")

        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "nofile",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns/vm1"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
            }
        )
        row = self.store._conn.execute(
            "SELECT batch_result_id, file_path FROM batches b "
            "JOIN results r ON r.result_id = b.batch_result_id "
            "WHERE b.batch_id = ?",
            ("nofile",),
        ).fetchone()
        # Remove manifest file and wipe index so ensure tries to reload.
        (Path(self._td.name) / row["file_path"]).unlink()
        self.store._conn.execute("DELETE FROM batch_vms WHERE batch_id = ?", ("nofile",))
        self.store._conn.commit()
        self.store._ensure_batch_vm_index("nofile")
        self.assertEqual(
            self.store._conn.execute(
                "SELECT COUNT(*) AS c FROM batch_vms WHERE batch_id = ?", ("nofile",)
            ).fetchone()["c"],
            0,
        )

    def test_list_vm_timestamps_across_batches(self) -> None:
        for bid, vm, boot, started in (
            ("ts1", "vm-a", "2026-07-22T05:50:25Z", "2026-07-22T05:48:00Z"),
            ("ts2", "vm-b", "2026-07-22T06:00:00Z", "2026-07-22T05:55:00Z"),
        ):
            self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "manifest",
                    "source": "vstorm",
                    "batch_id": bid,
                    "basename": "rhel9",
                    "total_vms": 1,
                    "vms": [f"ns/{vm}"],
                    "reported_at": started,
                    "started_at": started,
                    "dv_created_at": started,
                    "vm_dv_created": {vm: started},
                    "cloudinit": "workload/fio/cloudinit-fio-workload.yaml",
                }
            )
            self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "heartbeat",
                    "source": "guest",
                    "workload_kind": "boot",
                    "batch_id": bid,
                    "vm_name": vm,
                    "hostname": vm,
                    "boot_timestamp": boot,
                    "reported_at": boot,
                }
            )
        out = self.store.list_vm_timestamps(archived="0", batch_id="ts")
        self.assertEqual(out["total"], 2)
        by_vm = {r["vm_name"]: r for r in out["items"]}
        self.assertIn("vm-a", by_vm)
        self.assertIn("vm-b", by_vm)
        self.assertIsNotNone(by_vm["vm-a"]["boot_timestamp"])
        filtered = self.store.list_vm_timestamps(batch_id="ts1")
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["batch_id"], "ts1")

    def test_list_vm_timestamps_includes_base_dv_and_snapshot(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "snap1",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns1/rhel9-snap1-1"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
                "base_dv_created_at": "2026-07-22T05:48:30Z",
                "base_dv_ready_at": "2026-07-22T05:48:40Z",
                "base_dv_bound_at": "2026-07-22T05:48:41Z",
                "snapshot_created_at": "2026-07-22T05:48:50Z",
                "snapshot_ready_at": "2026-07-22T05:48:55Z",
                "dv_created_at": "2026-07-22T05:49:00Z",
                "vm_dv_created": {"rhel9-snap1-1": "2026-07-22T05:49:10Z"},
                "cloudinit": "workload/fio/cloudinit-fio-workload.yaml",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "batch_id": "snap1",
                "vm_name": "rhel9-snap1-1",
                "hostname": "rhel9-snap1-1",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:25Z",
            }
        )
        out = self.store.list_vm_timestamps(batch_id="snap1")
        self.assertEqual(out["total"], 1)
        row = out["items"][0]
        self.assertEqual(row["base_dv_created_at"], 1784699310)
        self.assertEqual(row["base_dv_ready_at"], 1784699320)
        self.assertEqual(row["base_dv_bound_at"], 1784699321)
        self.assertEqual(row["snapshot_created_at"], 1784699330)
        self.assertEqual(row["snapshot_ready_at"], 1784699335)
        self.assertEqual(row["dv_created_at"], 1784699350)
        self.assertEqual(row["boot_timestamp"], 1784699425)

    def test_get_vm_includes_policy(self) -> None:
        detail = self.store.get_vm("q1", "vm1")
        assert detail is not None
        self.assertEqual(detail["cycle_count"], 1)
        self.assertEqual(detail["policy"]["mode"], "idle")
        self.assertEqual(detail["identity"]["vm_name"], "vm1")

    def test_get_vm_exposes_hammerdb_tpm_nopm(self) -> None:
        self.store.ingest(
            _hdb_payload(batch_id="hdbvm", vm="vmh", cycle=1, tpm=27000.0, nopm=12000.0)
        )
        detail = self.store.get_vm("hdbvm", "vmh")
        assert detail is not None
        self.assertEqual(detail["cycle_count"], 1)
        job = detail["cycles"][0]
        self.assertEqual(job["workload_kind"], "hammerdb-pg")
        self.assertEqual(job["tpm"], 27000.0)
        self.assertEqual(job["nopm"], 12000.0)
        self.assertEqual(job["metrics"]["tpm"], 27000.0)
        self.assertEqual(job["rc"], 0)
        self.assertIsNone(job["iops"])

    def test_summary_latest_metrics_uses_newest_per_vm(self) -> None:
        early = self.store.ingest(
            _hdb_payload(batch_id="latm", vm="vm1", cycle=1, tpm=1000.0, nopm=100.0)
        )
        late = self.store.ingest(
            _hdb_payload(batch_id="latm", vm="vm1", cycle=2, tpm=9000.0, nopm=900.0)
        )
        other = self.store.ingest(
            _hdb_payload(batch_id="latm", vm="vm2", cycle=1, tpm=3000.0, nopm=300.0)
        )
        self.store._conn.execute(
            "UPDATE results SET started_at = ?, stopped_at = ? WHERE result_id = ?",
            (100, 200, early["result_id"]),
        )
        self.store._conn.execute(
            "UPDATE results SET started_at = ?, stopped_at = ? WHERE result_id = ?",
            (300, 400, late["result_id"]),
        )
        self.store._conn.execute(
            "UPDATE results SET started_at = ?, stopped_at = ? WHERE result_id = ?",
            (350, 450, other["result_id"]),
        )
        self.store._conn.commit()
        summary = self.store.get_batch("latm", view="summary")
        assert summary is not None
        # Per-VM latest: vm1→9000/900, vm2→3000/300 → sum 12000 / 1200
        self.assertAlmostEqual(summary["latest_metrics"]["tpm"]["sum"], 12000.0)
        self.assertEqual(summary["latest_metrics"]["tpm"]["vms"], 2)
        self.assertAlmostEqual(summary["latest_metrics"]["nopm"]["sum"], 1200.0)
        self.assertEqual(summary["latest_metrics"]["nopm"]["vms"], 2)
        self.assertIn("tpm", summary["batch_metrics"])

    def test_summary_latest_metrics_omits_nonfinite_sums(self) -> None:
        # Two finite 1e308 TPMs sum to inf: json.dumps would emit the
        # nonstandard `Infinity`, so the metric must be omitted entirely.
        self.store.ingest(_hdb_payload(batch_id="inf1", vm="vm1", tpm=1e308, nopm=100.0))
        self.store.ingest(_hdb_payload(batch_id="inf1", vm="vm2", tpm=1e308, nopm=200.0))
        summary = self.store.get_batch("inf1", view="summary")
        assert summary is not None
        self.assertNotIn("tpm", summary["latest_metrics"])
        self.assertAlmostEqual(summary["latest_metrics"]["nopm"]["sum"], 300.0)

    def test_parse_metrics_bag_rejects_malformed_and_non_object_json(self) -> None:
        self.assertEqual(self.store._parse_metrics_bag("{not json"), {})
        self.assertEqual(self.store._parse_metrics_bag("[1, 2]"), {})
        self.assertEqual(self.store._parse_metrics_bag("42"), {})
        self.assertEqual(self.store._parse_metrics_bag(None), {})
        self.assertEqual(self.store._parse_metrics_bag(""), {})

    def test_parse_metrics_bag_keeps_only_finite_numbers(self) -> None:
        # Dict input passes through; non-numeric and non-finite values drop.
        bag = self.store._parse_metrics_bag({"tpm": 5, "bad": "x", "inf": 1e999})
        self.assertEqual(bag, {"tpm": 5.0})
        # JSON string input parses; the same filtering applies.
        self.assertEqual(
            self.store._parse_metrics_bag('{"tpm": 5, "bad": "x", "inf": 1e999}'),
            {"tpm": 5.0},
        )

    def test_batch_metrics_object_rejects_malformed_and_non_object_json(self) -> None:
        self.assertEqual(self.store._batch_metrics_object({"batch_metrics_json": "{bad"}), {})
        self.assertEqual(self.store._batch_metrics_object({"batch_metrics_json": "[1]"}), {})
        self.assertEqual(self.store._batch_metrics_object({}), {})
        # Valid JSON string and dict input both parse through.
        self.assertEqual(
            self.store._batch_metrics_object({"batch_metrics_json": '{"tpm": 10}'}),
            {"tpm": 10},
        )
        self.assertEqual(
            self.store._batch_metrics_object({"batch_metrics_json": {"tpm": 10}}),
            {"tpm": 10},
        )

    def test_get_vm_identity_uses_newest_row(self) -> None:
        early = self.store.ingest(_fio_payload(batch_id="ident1", vm="vm1", cycle=1))
        late = self.store.ingest(_fio_payload(batch_id="ident1", vm="vm1", cycle=2))
        # Older job: previous sizing; newer job: the VM was resized.
        self.store._conn.execute(
            "UPDATE results SET cpu_count = 2, mem_total_kb = 4000000, "
            "os_release = 'Red Hat Enterprise Linux 9.8 (Plow)', "
            "kernel_version = '5.14.0-old.el9.x86_64', "
            "started_at = 100, stopped_at = 200 WHERE result_id = ?",
            (early["result_id"],),
        )
        self.store._conn.execute(
            "UPDATE results SET cpu_count = 8, mem_total_kb = 16000000, "
            "os_release = 'Red Hat Enterprise Linux 9.9 (Plow)', "
            "kernel_version = '5.14.0-new.el9.x86_64', "
            "started_at = 300, stopped_at = 400 WHERE result_id = ?",
            (late["result_id"],),
        )
        self.store._conn.commit()
        detail = self.store.get_vm("ident1", "vm1")
        assert detail is not None
        # Newest-first rows: the newest non-null identity values win, so the
        # dashboard reflects the resize, not the older sizing.
        self.assertEqual(detail["identity"]["cpu_count"], 8)
        self.assertEqual(detail["identity"]["mem_total_kb"], 16000000)
        self.assertEqual(
            detail["identity"]["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)"
        )
        self.assertEqual(detail["identity"]["kernel_version"], "5.14.0-new.el9.x86_64")

    def test_get_vm_identity_falls_back_to_older_rows_when_newest_is_null(self) -> None:
        early = self.store.ingest(_fio_payload(batch_id="ident2", vm="vm1", cycle=1))
        late = self.store.ingest(_fio_payload(batch_id="ident2", vm="vm1", cycle=2))
        self.store._conn.execute(
            "UPDATE results SET started_at = 100, stopped_at = 200 WHERE result_id = ?",
            (early["result_id"],),
        )
        # Newest row carries no identity fields.
        self.store._conn.execute(
            "UPDATE results SET cpu_count = NULL, mem_total_kb = NULL, "
            "os_release = NULL, kernel_version = NULL, "
            "started_at = 300, stopped_at = 400 WHERE result_id = ?",
            (late["result_id"],),
        )
        self.store._conn.commit()
        detail = self.store.get_vm("ident2", "vm1")
        assert detail is not None
        self.assertEqual(detail["identity"]["cpu_count"], 4)
        self.assertEqual(detail["identity"]["mem_total_kb"], 8000000)
        self.assertEqual(
            detail["identity"]["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)"
        )
        self.assertEqual(
            detail["identity"]["kernel_version"], "5.14.0-427.13.1.el9_4.x86_64"
        )

    def test_get_vm_identity_falls_back_to_boot_heartbeat_without_results(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "status": "booted",
                "agent_state": "booted",
                "batch_id": "ident3",
                "vm_name": "vm1",
                "hostname": "vm1",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
                "cpu_count": 8,
                "mem_total_kb": 5242880,
                "os_release": "Red Hat Enterprise Linux 9.9 (Plow)",
                "kernel_version": "5.14.0-new.el9.x86_64",
            }
        )
        detail = self.store.get_vm("ident3", "vm1")
        assert detail is not None
        self.assertEqual(detail["identity"]["cpu_count"], 8)
        self.assertEqual(detail["identity"]["mem_total_kb"], 5242880)
        self.assertEqual(
            detail["identity"]["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)"
        )
        self.assertEqual(detail["identity"]["kernel_version"], "5.14.0-new.el9.x86_64")

    def test_get_vm_identity_result_hostname_survives_heartbeat_fallback(self) -> None:
        # A result row carries an authoritative hostname but no boot/system
        # info, so the heartbeat fallback still runs -- it must not clobber
        # the hostname a real result already reported with the heartbeat's.
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "result",
                "source": "guest",
                "workload_kind": "fio",
                "status": "ok",
                "fio_start": "2026-07-22T05:50:50Z",
                "fio_stop": "2026-07-22T05:52:00Z",
                "reported_at": "2026-07-22T05:52:03Z",
                "hostname": "vm1-result-host",
                "batch_id": "hbhost1",
                "vm_name": "vm1",
                "cycle": 1,
                "fio_rc": 0,
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "agent_state": "idle",
                "batch_id": "hbhost1",
                "vm_name": "vm1",
                "hostname": "vm1-heartbeat-host",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
            }
        )
        detail = self.store.get_vm("hbhost1", "vm1")
        assert detail is not None
        self.assertEqual(detail["identity"]["hostname"], "vm1-result-host")
        self.assertIsNotNone(detail["identity"]["boot_timestamp_unix"])

    def test_get_vm_identity_heartbeat_fallback_merges_across_multiple_rows(self) -> None:
        # The first heartbeat received can be a sparse host-status ping (no
        # boot info); a later heartbeat carries the actual boot timestamp and
        # system identity. The fallback must not stop at the first
        # (reported_at-earliest) heartbeat row -- it has to pick up fields
        # from later ones too.
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "fio",
                "agent_state": "idle",
                "batch_id": "hbsparse1",
                "vm_name": "vm1",
                "hostname": "vm1",
                "reported_at": "2026-07-22T05:50:00Z",
            }
        )
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "heartbeat",
                "source": "guest",
                "workload_kind": "boot",
                "agent_state": "booted",
                "batch_id": "hbsparse1",
                "vm_name": "vm1",
                "hostname": "vm1",
                "boot_timestamp": "2026-07-22T05:50:25Z",
                "reported_at": "2026-07-22T05:50:26Z",
                "cpu_count": 8,
                "mem_total_kb": 5242880,
                "os_release": "Red Hat Enterprise Linux 9.9 (Plow)",
                "kernel_version": "5.14.0-new.el9.x86_64",
            }
        )
        detail = self.store.get_vm("hbsparse1", "vm1")
        assert detail is not None
        self.assertEqual(detail["identity"]["cpu_count"], 8)
        self.assertEqual(detail["identity"]["mem_total_kb"], 5242880)
        self.assertEqual(
            detail["identity"]["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)"
        )
        self.assertEqual(detail["identity"]["kernel_version"], "5.14.0-new.el9.x86_64")
        self.assertIsNotNone(detail["identity"]["boot_timestamp_unix"])

    def test_vms_for_batch_os_identity_newest_wins_with_fallback_and_defaults(
        self,
    ) -> None:
        # vm-b never reports a result (only listed in the manifest): its
        # os_release/kernel_version must stay the nullable defaults.
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "osbatch1",
                "basename": "rhel9",
                "total_vms": 3,
                "vms": ["ns/vm-a", "ns/vm-b", "ns/vm-c"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:20Z",
                "stopped_at": "2026-07-22T05:50:00Z",
            }
        )
        # vm-a: newest row reports a newer, non-null identity -> newest wins.
        a_early = self.store.ingest(_fio_payload(batch_id="osbatch1", vm="vm-a", cycle=1))
        a_late = self.store.ingest(_fio_payload(batch_id="osbatch1", vm="vm-a", cycle=2))
        self.store._conn.execute(
            "UPDATE results SET stopped_at = 200 WHERE result_id = ?",
            (a_early["result_id"],),
        )
        self.store._conn.execute(
            "UPDATE results SET os_release = 'Red Hat Enterprise Linux 9.9 (Plow)', "
            "kernel_version = '5.14.0-new.el9.x86_64', "
            "stopped_at = 400 WHERE result_id = ?",
            (a_late["result_id"],),
        )
        # vm-c: newest row reports no identity -> keep the older non-null
        # values rather than clobbering them with NULL.
        c_early = self.store.ingest(_fio_payload(batch_id="osbatch1", vm="vm-c", cycle=1))
        c_late = self.store.ingest(_fio_payload(batch_id="osbatch1", vm="vm-c", cycle=2))
        self.store._conn.execute(
            "UPDATE results SET os_release = 'Red Hat Enterprise Linux 9.8 (Plow)', "
            "kernel_version = '5.14.0-old.el9.x86_64', "
            "stopped_at = 200 WHERE result_id = ?",
            (c_early["result_id"],),
        )
        self.store._conn.execute(
            "UPDATE results SET os_release = NULL, kernel_version = NULL, "
            "stopped_at = 400 WHERE result_id = ?",
            (c_late["result_id"],),
        )
        self.store._conn.commit()
        detail = self.store.get_batch("osbatch1")
        vms = {v["vm_name"]: v for v in detail["vms"]}
        self.assertEqual(
            vms["vm-a"]["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)"
        )
        self.assertEqual(vms["vm-a"]["kernel_version"], "5.14.0-new.el9.x86_64")
        self.assertEqual(
            vms["vm-c"]["os_release"], "Red Hat Enterprise Linux 9.8 (Plow)"
        )
        self.assertEqual(vms["vm-c"]["kernel_version"], "5.14.0-old.el9.x86_64")
        # vm-b never reports a result (only listed in the manifest): its
        # os_release/kernel_version must stay the nullable defaults.
        self.assertIsNone(vms["vm-b"]["os_release"])
        self.assertIsNone(vms["vm-b"]["kernel_version"])

    def test_get_vm_lists_latest_job_first(self) -> None:
        early = self.store.ingest(_fio_payload(batch_id="ord1", vm="vm1", cycle=1, iops=1000.0))
        late = self.store.ingest(_fio_payload(batch_id="ord1", vm="vm1", cycle=2, iops=2000.0))
        # Force chronological stop times (ingest timestamps alone can collide in tests).
        self.store._conn.execute(
            "UPDATE results SET started_at = ?, stopped_at = ? WHERE result_id = ?",
            (100, 200, early["result_id"]),
        )
        self.store._conn.execute(
            "UPDATE results SET started_at = ?, stopped_at = ? WHERE result_id = ?",
            (300, 400, late["result_id"]),
        )
        self.store._conn.commit()
        detail = self.store.get_vm("ord1", "vm1")
        assert detail is not None
        self.assertEqual(
            [c["result_id"] for c in detail["cycles"]],
            [late["result_id"], early["result_id"]],
        )

    def test_delete_result_removes_row_file_and_refreshes_stats(self) -> None:
        r1 = self.store.ingest(_fio_payload(batch_id="del1", vm="vm1", cycle=1))
        r2 = self.store.ingest(_fio_payload(batch_id="del1", vm="vm1", cycle=2, iops=2000.0))
        path = self.store.data_dir / self.store.get_result("del1", r1["result_id"])["meta"]["file_path"]
        self.assertTrue(path.is_file())
        self.assertTrue(self.store.delete_result("del1", r1["result_id"]))
        self.assertIsNone(self.store.get_result("del1", r1["result_id"]))
        self.assertFalse(path.is_file())
        detail = self.store.get_vm("del1", "vm1")
        assert detail is not None
        self.assertEqual(detail["cycle_count"], 1)
        self.assertEqual(detail["cycles"][0]["result_id"], r2["result_id"])
        batch = self.store.get_batch("del1")
        assert batch is not None
        self.assertEqual(batch["cycle_count"], 1)
        self.assertFalse(self.store.delete_result("del1", "missing-id"))

    def test_delete_vm_removes_its_results_files_and_index_row(self) -> None:
        a = self.store.ingest(_fio_payload(batch_id="delvm", vm="vm1", cycle=1))
        self.store.ingest(_fio_payload(batch_id="delvm", vm="vm1", cycle=2))
        self.store.ingest(_fio_payload(batch_id="delvm", vm="vm2", cycle=1))
        path = self.store.data_dir / self.store.get_result("delvm", a["result_id"])["meta"]["file_path"]
        self.assertTrue(self.store.delete_vm("delvm", "vm1"))
        self.assertFalse(path.is_file())
        names = [v["vm_name"] for v in self.store.list_batch_vms("delvm", limit=50, offset=0)["items"]]
        self.assertEqual(names, ["vm2"])
        self.assertEqual(self.store.get_vm("delvm", "vm1")["cycle_count"], 0)
        self.assertFalse(self.store.delete_vm("delvm", "nope"))

    def _manifest(self, batch_id: str, vms: list[str]) -> dict:
        return {
            "schema_version": 1,
            "record_type": "batch",
            "source": "vstorm",
            "batch_id": batch_id,
            "basename": "b",
            "total_vms": len(vms),
            "vms": vms,
            "reported_at": "2026-07-22T05:50:00Z",
        }

    def _heartbeat(self, batch_id: str, vm: str) -> dict:
        return {
            "schema_version": 1,
            "record_type": "heartbeat",
            "source": "guest",
            "workload_kind": "fio",
            "batch_id": batch_id,
            "vm_name": vm,
            "agent_state": "idle",
            "reported_at": "2026-07-22T05:54:00Z",
        }

    def _vm_names(self, batch_id: str) -> list[str]:
        items = self.store.list_batch_vms(batch_id, limit=50, offset=0)["items"]
        return sorted(v["vm_name"] for v in items)

    def test_delete_vm_stays_deleted_with_heartbeat_and_manifest(self) -> None:
        # Review finding: heartbeat rows (kept) must not re-add the VM via
        # _sync_extra_vm_names, and an emptied batch must not be rebuilt from
        # the kept manifest by _ensure_batch_vm_index.
        self.store.ingest(self._manifest("dvk", ["ns/vm1", "ns/vm2"]))
        self.store.ingest(self._heartbeat("dvk", "vm1"))
        self.store.ingest(_fio_payload(batch_id="dvk", vm="vm1", cycle=1))
        self.assertEqual(self._vm_names("dvk"), ["vm1", "vm2"])
        self.assertTrue(self.store.delete_vm("dvk", "vm1"))
        self.assertEqual(self._vm_names("dvk"), ["vm2"])
        self.assertTrue(self.store.delete_vm("dvk", "vm2"))
        self.assertEqual(self._vm_names("dvk"), [])

    def test_delete_vm_survives_manifest_repost_and_revives_on_new_cycle(self) -> None:
        self.store.ingest(self._manifest("dvr", ["ns/vm1", "ns/vm2"]))
        self.assertTrue(self.store.delete_vm("dvr", "vm1"))
        self.store.ingest(self._manifest("dvr", ["ns/vm1", "ns/vm2"]))
        self.assertEqual(self._vm_names("dvr"), ["vm2"])
        # Fresh cycle data for the same name makes it live again.
        self.store.ingest(_fio_payload(batch_id="dvr", vm="vm1", cycle=1))
        self.store.ingest(self._manifest("dvr", ["ns/vm1", "ns/vm2"]))
        self.assertEqual(self._vm_names("dvr"), ["vm1", "vm2"])

    def test_delete_vm_is_not_revived_by_agent_poll_or_heartbeat(self) -> None:
        # Review finding: a guest agent that keeps polling/heartbeating after
        # the delete must not recreate vm_policies and ghost the VM back.
        self.store.ingest(_fio_payload(batch_id="dvg", vm="vm1", cycle=1))
        self.store.ingest(self._heartbeat("dvg", "vm1"))
        self.assertTrue(self.store.delete_vm("dvg", "vm1"))
        pol = self.store.get_policy("dvg", "vm1", default_mode="forever")
        self.assertEqual(pol["mode"], "idle")
        self.assertFalse(pol["run"])
        self.store.ingest(self._heartbeat("dvg", "vm1"))
        self.assertEqual(self._vm_names("dvg"), [])
        rows = self.store._conn.execute(
            "SELECT 1 FROM vm_policies WHERE batch_id = ? AND vm_name = ?", ("dvg", "vm1")
        ).fetchall()
        self.assertEqual(rows, [])

    def test_delete_vm_stays_deleted_after_late_error_record(self) -> None:
        self.store.ingest(_fio_payload(batch_id="dve", vm="vm1", cycle=1))
        self.assertTrue(self.store.delete_vm("dve", "vm1"))
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "error",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "dve",
                "vm_name": "vm1",
                "status": "post_error",
                "reported_at": "2026-07-22T05:53:00Z",
                "cycle": 2,
            }
        )
        self.assertEqual(self._vm_names("dve"), [])

    def test_delete_vm_twice_returns_false(self) -> None:
        # The kept heartbeat row must not make a repeat DELETE succeed.
        self.store.ingest(_fio_payload(batch_id="dvt", vm="vm1", cycle=1))
        self.store.ingest(self._heartbeat("dvt", "vm1"))
        self.assertTrue(self.store.delete_vm("dvt", "vm1"))
        self.assertFalse(self.store.delete_vm("dvt", "vm1"))

    def test_delete_vm_failed_unlink_still_removes_rows(self) -> None:
        # Rows are committed before files are unlinked: an unlink error leaves
        # at worst an orphaned file, never rows pointing at missing files.
        self.store.ingest(_fio_payload(batch_id="dvu", vm="vm1", cycle=1))
        with mock.patch.object(Path, "unlink", side_effect=OSError("permission denied")):
            self.assertTrue(self.store.delete_vm("dvu", "vm1"))
        self.assertEqual(self.store.get_vm("dvu", "vm1")["cycle_count"], 0)
        self.assertEqual(self._vm_names("dvu"), [])

    def test_delete_batch_clears_deleted_vm_records(self) -> None:
        self.store.ingest(self._manifest("dvb", ["ns/vm1"]))
        self.assertTrue(self.store.delete_vm("dvb", "vm1"))
        self.assertTrue(self.store.delete_batch("dvb"))
        self.store.ingest(self._manifest("dvb", ["ns/vm1"]))
        self.assertEqual(self._vm_names("dvb"), ["vm1"])

    def test_delete_result_missing_payload_still_deletes_row(self) -> None:
        # An already-missing payload file counts as cleaned up: the row goes.
        r1 = self.store.ingest(_fio_payload(batch_id="delmiss", vm="vm1", cycle=1))
        path = self.store.data_dir / self.store.get_result(
            "delmiss", r1["result_id"]
        )["meta"]["file_path"]
        self.assertTrue(path.is_file())
        path.unlink()
        self.assertTrue(self.store.delete_result("delmiss", r1["result_id"]))
        self.assertIsNone(self.store.get_result("delmiss", r1["result_id"]))

    def test_delete_result_failed_unlink_keeps_row_for_retry(self) -> None:
        # unlink fails (e.g. EACCES): the row must survive so the client can
        # retry the delete instead of 404ing with an orphaned payload file.
        r1 = self.store.ingest(_fio_payload(batch_id="delfail", vm="vm1", cycle=1))
        path = self.store.data_dir / self.store.get_result(
            "delfail", r1["result_id"]
        )["meta"]["file_path"]
        self.assertTrue(path.is_file())
        with mock.patch.object(Path, "unlink", side_effect=OSError("permission denied")):
            with self.assertRaises(OSError):
                self.store.delete_result("delfail", r1["result_id"])
        self.assertIsNotNone(self.store.get_result("delfail", r1["result_id"]))
        self.assertTrue(path.is_file())
        # Retry once the filesystem issue is resolved: now it completes.
        self.assertTrue(self.store.delete_result("delfail", r1["result_id"]))
        self.assertIsNone(self.store.get_result("delfail", r1["result_id"]))
        self.assertFalse(path.is_file())

    def test_delete_result_refuses_manifest(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "delm",
                "total_vms": 1,
            }
        )
        batch = self.store.get_batch("delm")
        assert batch is not None
        mid = batch["batch_result_id"]
        with self.assertRaises(ValueError):
            self.store.delete_result("delm", mid)

    def test_patch_and_delete_batch(self) -> None:
        patched = self.store.patch_batch(
            "q1", {"label": "soak", "notes": "n1", "archived": True}
        )
        assert patched is not None
        self.assertEqual(patched["label"], "soak")
        self.assertTrue(patched["archived"])
        self.assertTrue(self.store.delete_batch("q1"))
        self.assertIsNone(self.store.get_batch("q1"))

    def test_export_result_payloads_exports_full_payloads(self) -> None:
        # record_type=result → the two fio results, full stored payloads,
        # chronological (both reported at the same time → stable by vm here).
        results = self.store.export_result_payloads("q1", record_type="result")
        self.assertEqual(len(results), 2)
        self.assertEqual({r["vm_name"] for r in results}, {"vm1", "vm2"})
        # Full payload, not the summary row.
        self.assertTrue(all("fio_group_reporting" in r for r in results))

        # vm filter narrows to one VM.
        only_vm1 = self.store.export_result_payloads("q1", vm="vm1", record_type="result")
        self.assertEqual(len(only_vm1), 1)
        self.assertEqual(only_vm1[0]["vm_name"], "vm1")

        # No record_type filter → every stored type (manifest + 2 results + heartbeat).
        everything = self.store.export_result_payloads("q1")
        kinds = sorted(r.get("record_type") for r in everything)
        self.assertEqual(kinds, ["heartbeat", "manifest", "result", "result"])

        # Unknown batch → empty, no error.
        self.assertEqual(self.store.export_result_payloads("nope"), [])

    def test_export_result_payloads_rejects_over_cap(self) -> None:
        # cap+1 rows match → ExportTooLarge (reject, don't truncate); at cap is fine.
        with self.assertRaises(wr.ExportTooLarge):
            self.store.export_result_payloads("q1", record_type="result", cap=1)
        at_cap = self.store.export_result_payloads("q1", record_type="result", cap=2)
        self.assertEqual(len(at_cap), 2)

    def test_export_result_payloads_missing_file_raises(self) -> None:
        # A matching row whose payload file is gone must fail, not silently drop.
        row = self.store._conn.execute(
            "SELECT file_path FROM results WHERE batch_id = 'q1' "
            "AND record_type IN ('result', 'cycle') LIMIT 1"
        ).fetchone()
        (self.store.data_dir / row["file_path"]).unlink()
        with self.assertRaises(wr.ExportPayloadMissing):
            self.store.export_result_payloads("q1", record_type="result")


class TestHTTPApi(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.store = wr.Store(Path(self._td.name))
        app = wr.App(self.store, token="secret")
        handler = wr.make_handler(app)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store._conn.close()
        self._td.cleanup()

    def _json(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        token: str | None = "secret",
    ) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {"error": raw}
            return exc.code, parsed

    def test_healthz_no_auth(self) -> None:
        status, body = self._json("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))

    def test_api_requires_token(self) -> None:
        status, _ = self._json("GET", "/v1/batches", token=None)
        self.assertEqual(status, 401)

    def test_post_result_and_get_policy(self) -> None:
        status, body = self._json("POST", "/v1/results", _fio_payload(batch_id="h1"))
        self.assertEqual(status, 201)
        self.assertIn("result_id", body)

        status, pol = self._json(
            "PUT",
            "/v1/batches/h1/vms/vm1/policy",
            {"mode": "count", "remaining": 2},
        )
        self.assertEqual(status, 200)
        self.assertEqual(pol["remaining"], 2)

        status, pol = self._json(
            "GET", "/v1/policy?batch_id=h1&vm_name=vm1&default_mode=idle"
        )
        self.assertEqual(status, 200)
        self.assertEqual(pol["mode"], "count")
        self.assertTrue(pol["run"])

        # Second result decrements
        self._json("POST", "/v1/results", _fio_payload(batch_id="h1", cycle=2))
        status, pol = self._json("GET", "/v1/batches/h1/vms/vm1/policy")
        self.assertEqual(status, 200)
        self.assertEqual(pol["remaining"], 1)

    def test_batch_and_timestamps_api_expose_base_dv_and_snapshot(self) -> None:
        status, _ = self._json(
            "POST",
            "/v1/results",
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "api1",
                "basename": "rhel9",
                "total_vms": 1,
                "vms": ["ns1/rhel9-api1-1"],
                "reported_at": "2026-07-22T05:50:00Z",
                "started_at": "2026-07-22T05:48:00Z",
                "base_dv_created_at": "2026-07-22T05:48:30Z",
                "base_dv_ready_at": "2026-07-22T05:48:40Z",
                "base_dv_bound_at": "2026-07-22T05:48:41Z",
                "snapshot_created_at": "2026-07-22T05:48:50Z",
                "snapshot_ready_at": "2026-07-22T05:48:55Z",
                "dv_created_at": "2026-07-22T05:49:00Z",
                "vm_dv_created": {"rhel9-api1-1": "2026-07-22T05:49:10Z"},
            },
        )
        self.assertEqual(status, 201)

        status, batch = self._json("GET", "/v1/batches/api1")
        self.assertEqual(status, 200)
        self.assertEqual(batch["base_dv_created_at"], 1784699310)
        self.assertEqual(batch["base_dv_ready_at"], 1784699320)
        self.assertEqual(batch["base_dv_bound_at"], 1784699321)
        self.assertEqual(batch["snapshot_created_at"], 1784699330)
        self.assertEqual(batch["snapshot_ready_at"], 1784699335)
        vm = batch["vms"][0]
        self.assertEqual(vm["base_dv_created_at_unix"], 1784699310)
        self.assertEqual(vm["snapshot_ready_at_unix"], 1784699335)

        status, ts = self._json("GET", "/v1/timestamps?batch_id=api1")
        self.assertEqual(status, 200)
        self.assertEqual(ts["total"], 1)
        row = ts["items"][0]
        self.assertEqual(row["base_dv_bound_at"], 1784699321)
        self.assertEqual(row["snapshot_created_at"], 1784699330)
        self.assertEqual(row["snapshot_ready_at"], 1784699335)

    def test_batch_summary_and_paginated_vms_http(self) -> None:
        vms = [f"ns/vm-{i:03d}" for i in range(120)]
        status, _ = self._json(
            "POST",
            "/v1/results",
            {
                "schema_version": 1,
                "record_type": "manifest",
                "source": "vstorm",
                "batch_id": "http-page",
                "basename": "rhel9",
                "total_vms": 120,
                "vms": vms,
                "namespaces": ["ns"],
                "reported_at": "2026-07-28T12:00:00Z",
                "started_at": "2026-07-28T11:00:00Z",
                "dv_created_at": "2026-07-28T11:01:00Z",
                "vm_dv_created": {
                    f"vm-{i:03d}": "2026-07-28T11:01:00Z" for i in range(120)
                },
                "cluster": {"api_server": "https://api.http-page.test:6443"},
                "cmdline": ["./vstorm", "--vms=120"],
            },
        )
        self.assertEqual(status, 201)

        status, summary = self._json("GET", "/v1/batches/http-page?view=summary")
        self.assertEqual(status, 200)
        self.assertEqual(summary["view"], "summary")
        self.assertEqual(summary["total_vms"], 120)
        self.assertNotIn("vms", summary.get("batch_payload") or {})
        self.assertNotIn("vm_dv_created", summary.get("batch_payload") or {})
        self.assertEqual(
            summary["batch_payload"]["cluster"]["api_server"],
            "https://api.http-page.test:6443",
        )
        self.assertEqual(summary["series"], [])
        self.assertEqual(summary["vms"], [])
        self.assertIsNone(summary.get("boot_stats"))

        status, page = self._json(
            "GET", "/v1/batches/http-page/vms?limit=50&offset=50"
        )
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 120)
        self.assertEqual(page["limit"], 50)
        self.assertEqual(page["offset"], 50)
        self.assertEqual(len(page["items"]), 50)
        self.assertEqual(page["items"][0]["vm_name"], "vm-050")
        self.assertEqual(page["items"][-1]["vm_name"], "vm-099")

        status, exported = self._json(
            "GET", "/v1/batches/http-page/vms?limit=120&offset=0&export=1"
        )
        self.assertEqual(status, 200)
        self.assertEqual(exported["total"], 120)
        self.assertEqual(exported["limit"], 120)
        self.assertEqual(len(exported["items"]), 120)

        status, capped = self._json(
            "GET", "/v1/batches/http-page/vms?limit=9999&offset=0"
        )
        self.assertEqual(status, 200)
        self.assertEqual(capped["limit"], 500)
        self.assertEqual(len(capped["items"]), 120)

        status, bad = self._json(
            "GET", "/v1/batches/http-page/vms?limit=nope&offset=0"
        )
        self.assertEqual(status, 400)
        self.assertIn("limit", bad.get("error", "").lower())

        status, pinned = self._json("GET", "/v1/batches/http-page/vms?limit=1&snapshot=7")
        self.assertEqual(status, 200)
        self.assertEqual(pinned["snapshot"], 7)
        for value in ("nope", "-1", "99999999999999999999"):
            status, bad = self._json("GET", f"/v1/batches/http-page/vms?snapshot={value}")
            self.assertEqual(status, 400, value)

        status, missing = self._json("GET", "/v1/batches/no-such/vms")
        self.assertEqual(status, 404)

        status, missing_batch = self._json(
            "GET", "/v1/batches/no-such?view=summary"
        )
        self.assertEqual(status, 404)

    def test_cors_preflight_and_get(self) -> None:
        origin = "http://127.0.0.1:5500"
        req = urllib.request.Request(
            self.base + "/v1/batches",
            method="OPTIONS",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), origin)
            allow = (resp.headers.get("Access-Control-Allow-Headers") or "").lower()
            self.assertIn("authorization", allow)
            methods = (resp.headers.get("Access-Control-Allow-Methods") or "").upper()
            self.assertIn("GET", methods)

        req = urllib.request.Request(
            self.base + "/healthz",
            method="GET",
            headers={"Origin": origin},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), origin)

    def test_delete_vm_http(self) -> None:
        self._json("POST", "/v1/results", _fio_payload(batch_id="xdv", vm="vm1", cycle=1))
        status, body = self._json("DELETE", "/v1/batches/xdv/vms/vm1")
        self.assertEqual(status, 200)
        self.assertEqual(body.get("vm_name"), "vm1")
        status, _ = self._json("DELETE", "/v1/batches/xdv/vms/vm1")
        self.assertEqual(status, 404)

    def test_delete_result_http(self) -> None:
        _, posted = self._json("POST", "/v1/results", _fio_payload(batch_id="xd1", cycle=1))
        rid = posted["result_id"]
        status, body = self._json(
            "DELETE", f"/v1/batches/xd1/results/{rid}"
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.get("deleted"))
        status, _ = self._json("GET", f"/v1/batches/xd1/results/{rid}")
        self.assertEqual(status, 404)
        status, missing = self._json("DELETE", "/v1/batches/xd1/results/nope")
        self.assertEqual(status, 404)
        self.assertIn("not found", missing.get("error", ""))

    def test_results_export_ndjson(self) -> None:
        self._json("POST", "/v1/results", _fio_payload(batch_id="x1", cycle=1))
        self._json("POST", "/v1/results", _fio_payload(batch_id="x1", cycle=2))

        req = urllib.request.Request(
            self.base + "/v1/batches/x1/results?export=1&record_type=result",
            method="GET",
        )
        req.add_header("Authorization", "Bearer secret")
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(
                (resp.headers.get("Content-Type") or "").startswith("application/x-ndjson")
            )
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            body = resp.read().decode("utf-8")

        lines = [ln for ln in body.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        payloads = [json.loads(ln) for ln in lines]
        self.assertTrue(all(p["record_type"] == "result" for p in payloads))
        self.assertEqual({p["cycle"] for p in payloads}, {1, 2})
        # Full payload survives the round-trip.
        self.assertTrue(all("fio_group_reporting" in p for p in payloads))

    def test_results_export_rejects_over_cap(self) -> None:
        for cycle in (1, 2, 3):
            self._json("POST", "/v1/results", _fio_payload(batch_id="cap1", cycle=cycle))

        original = wr.RESULTS_EXPORT_MAX
        wr.RESULTS_EXPORT_MAX = 2
        try:
            status, body = self._json(
                "GET", "/v1/batches/cap1/results?export=1&record_type=result"
            )
        finally:
            wr.RESULTS_EXPORT_MAX = original
        self.assertEqual(status, 413)
        self.assertIn("exceeds", body.get("error", ""))

    def test_results_export_at_cap_still_works(self) -> None:
        for cycle in (1, 2):
            self._json("POST", "/v1/results", _fio_payload(batch_id="cap2", cycle=cycle))

        original = wr.RESULTS_EXPORT_MAX
        wr.RESULTS_EXPORT_MAX = 2
        try:
            req = urllib.request.Request(
                self.base + "/v1/batches/cap2/results?export=1&record_type=result",
                method="GET",
            )
            req.add_header("Authorization", "Bearer secret")
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                lines = [ln for ln in resp.read().decode("utf-8").splitlines() if ln.strip()]
        finally:
            wr.RESULTS_EXPORT_MAX = original
        self.assertEqual(len(lines), 2)


class TestGenericMetrics(unittest.TestCase):
    """Generic metric model: per-workload metric bag, rc, and batch aggregation."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.store = wr.Store(Path(self._td.name))

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def _result_row(self, batch_id: str) -> dict:
        return self.store._conn.execute(
            "SELECT metrics_json, rc, iops, bw_bytes, lat_ns FROM results "
            "WHERE batch_id = ? AND record_type = 'result' ORDER BY cycle LIMIT 1",
            (batch_id,),
        ).fetchone()

    def _batch_metrics(self, batch_id: str) -> dict:
        row = self.store._conn.execute(
            "SELECT batch_metrics_json FROM batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        return json.loads(row["batch_metrics_json"]) if row and row["batch_metrics_json"] else {}

    def test_ingest_fio_populates_metrics_json_and_rc(self) -> None:
        self.store.ingest(_fio_payload(batch_id="gf1", fio_rc=0))
        row = self._result_row("gf1")
        self.assertEqual(
            json.loads(row["metrics_json"]),
            {"iops": 1000.0, "bw_bytes": 4096000.0, "lat_ns": 1500.0},
        )
        self.assertEqual(row["rc"], 0)
        # legacy columns stay populated for back-compat
        self.assertEqual(row["iops"], 1000.0)

    def test_ingest_hammerdb_populates_metrics_json_and_rc(self) -> None:
        self.store.ingest(_hdb_payload(batch_id="gh1", hdb_rc=0))
        row = self._result_row("gh1")
        self.assertEqual(json.loads(row["metrics_json"]), {"tpm": 27000.0, "nopm": 12000.0})
        self.assertEqual(row["rc"], 0)
        # hammerdb has no fio columns
        self.assertIsNone(row["iops"])

    def test_unknown_workload_ingests_with_empty_metrics(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "result",
                "source": "guest",
                "workload_kind": "stress-ng",
                "status": "ok",
                "batch_id": "gu1",
                "vm_name": "vm1",
                "cycle": 1,
            }
        )
        row = self._result_row("gu1")
        self.assertIsNone(row["metrics_json"])
        self.assertEqual(self._batch_metrics("gu1"), {})

    def test_batch_aggregation_hammerdb(self) -> None:
        self.store.ingest(_hdb_payload(batch_id="gh2", vm="vm1", cycle=1, tpm=100.0, nopm=40.0))
        self.store.ingest(_hdb_payload(batch_id="gh2", vm="vm2", cycle=1, tpm=300.0, nopm=60.0))
        agg = self._batch_metrics("gh2")
        self.assertEqual(agg["tpm"]["avg"], 200.0)
        self.assertEqual(agg["nopm"]["avg"], 50.0)
        self.assertNotIn("iops", agg)

    def test_batch_aggregation_fio(self) -> None:
        self.store.ingest(_fio_payload(batch_id="gf2", vm="vm1", cycle=1, iops=1000.0))
        self.store.ingest(_fio_payload(batch_id="gf2", vm="vm2", cycle=1, iops=3000.0))
        agg = self._batch_metrics("gf2")
        self.assertEqual(agg["iops"]["avg"], 2000.0)

    def test_metrics_json_backfill_from_legacy_columns(self) -> None:
        # Simulate a pre-existing row with only legacy fio columns set.
        self.store._conn.execute(
            """
            INSERT INTO results (result_id, batch_id, record_type, iops, bw_bytes, lat_ns,
                                 metrics_json, file_path, created_at)
            VALUES ('legacy1', 'gb1', 'result', 500.0, 2048.0, 900.0, NULL, 'x.json', 0)
            """
        )
        self.store._conn.commit()
        self.store._backfill_results_metrics_json()
        row = self.store._conn.execute(
            "SELECT metrics_json FROM results WHERE result_id = 'legacy1'"
        ).fetchone()
        self.assertEqual(
            json.loads(row["metrics_json"]),
            {"iops": 500.0, "bw_bytes": 2048.0, "lat_ns": 900.0},
        )

    def test_ingest_hammerdb_recognizes_hdb_timestamps(self) -> None:
        # Producer emits hdb_start/hdb_stop (no generic aliases); the collector
        # must index them so hammerdb runs get a duration.
        self.store.ingest(_hdb_payload(batch_id="gt1"))
        row = self.store._conn.execute(
            "SELECT started_at, stopped_at FROM results WHERE batch_id = 'gt1'"
        ).fetchone()
        self.assertEqual(row["started_at"], wr._coerce_unix("2026-07-22T05:50:50Z"))
        self.assertEqual(row["stopped_at"], wr._coerce_unix("2026-07-22T05:52:00Z"))

    def test_error_count_uses_generic_rc(self) -> None:
        # status 'ok' but a nonzero generic rc must still count as a failure.
        self.store.ingest(_hdb_payload(batch_id="gr1", hdb_rc=2, status="ok"))
        row = self.store._conn.execute(
            "SELECT error_count FROM batches WHERE batch_id = 'gr1'"
        ).fetchone()
        self.assertEqual(row["error_count"], 1)

    def test_error_count_includes_error_records(self) -> None:
        # A standalone error record (e.g. a guest-side setup_error with no
        # result) must count toward error_count so the runs list flags it.
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "error",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "er1",
                "vm_name": "vm1",
                "status": "setup_error",
                "error_message": "no data disk",
                "reported_at": "2026-07-22T05:55:00Z",
            }
        )
        row = self.store._conn.execute(
            "SELECT error_count, event_count, cycle_count"
            " FROM batches WHERE batch_id = 'er1'"
        ).fetchone()
        self.assertEqual(row["error_count"], 1)
        self.assertEqual(row["event_count"], 1)
        self.assertEqual(row["cycle_count"], 0)

    def test_backfill_counts_standalone_error_records(self) -> None:
        # Backfill path (cold-start on upgrade) must include standalone error/event
        # records in error_count, not just failed result cycles. Guards the SQL
        # predicate `OR record_type IN ('error','event')` in the backfill UPDATE.
        self.store.ingest(_fio_payload(batch_id="bf1", vm="vm1", cycle=1))
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "error",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "bf1",
                "vm_name": "vm2",
                "status": "setup_error",
                "error_message": "no data disk",
                "reported_at": "2026-07-22T05:55:00Z",
            }
        )
        # Simulate an upgrade: clear the denormalized columns so the backfill
        # recomputes them from scratch.
        self.store._conn.execute(
            "UPDATE batches SET error_count = 0, event_count = 0, cycle_count = 0,"
            " list_sort_at = NULL WHERE batch_id = 'bf1'"
        )
        self.store._conn.commit()
        self.store._backfill_batch_list_stats_columns()
        row = self.store._conn.execute(
            "SELECT error_count, event_count, cycle_count"
            " FROM batches WHERE batch_id = 'bf1'"
        ).fetchone()
        self.assertEqual(row["error_count"], 1)
        self.assertEqual(row["event_count"], 1)
        self.assertEqual(row["cycle_count"], 1)

    def test_migration_recounts_stale_error_count(self) -> None:
        # A DB whose list columns were populated before standalone error/event
        # records counted keeps a stale error_count: the list-stats backfill only
        # touches rows with list_sort_at IS NULL. The one-time user_version
        # migration must refresh error_count even when list_sort_at is set.
        self.store.ingest(_fio_payload(batch_id="mig1", vm="vm1", cycle=1))
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "error",
                "source": "guest",
                "workload_kind": "fio",
                "batch_id": "mig1",
                "vm_name": "vm2",
                "status": "setup_error",
                "error_message": "no data disk",
                "reported_at": "2026-07-22T05:55:00Z",
            }
        )
        # Simulate a pre-migration DB: stale error_count, list_sort_at already
        # populated (so the backfill skips it), version gate not yet advanced.
        self.store._conn.execute(
            "UPDATE batches SET error_count = 0, list_sort_at = 123"
            " WHERE batch_id = 'mig1'"
        )
        self.store._conn.execute("PRAGMA user_version = 0")
        self.store._conn.commit()
        self.store.close()
        # Reopen: _ensure_columns runs the one-time migration.
        store2 = wr.Store(Path(self._td.name))
        try:
            row = store2._conn.execute(
                "SELECT error_count FROM batches WHERE batch_id = 'mig1'"
            ).fetchone()
            self.assertEqual(row["error_count"], 1)
            # Gate advanced so the recount does not run again.
            self.assertEqual(
                int(store2._conn.execute("PRAGMA user_version").fetchone()[0]), 3
            )
        finally:
            store2.close()

    def test_migration_adds_os_release_and_kernel_version_columns(self) -> None:
        # Ingest a row on the current schema, then simulate an older DB that
        # predates the os_release/kernel_version columns by dropping them.
        self.store.ingest(_hdb_payload(batch_id="osmig1", vm="vm1", cycle=1))
        self.store._conn.execute("ALTER TABLE results DROP COLUMN os_release")
        self.store._conn.execute("ALTER TABLE results DROP COLUMN kernel_version")
        self.store._conn.commit()
        self.store.close()
        # Reopen: _ensure_columns must re-add both columns without losing the
        # pre-existing row.
        store2 = wr.Store(Path(self._td.name))
        try:
            cols = {r[1] for r in store2._conn.execute("PRAGMA table_info(results)")}
            self.assertIn("os_release", cols)
            self.assertIn("kernel_version", cols)
            old_row = store2._conn.execute(
                "SELECT vm_name, os_release, kernel_version FROM results"
                " WHERE batch_id = 'osmig1'"
            ).fetchone()
            self.assertEqual(old_row["vm_name"], "vm1")
            self.assertIsNone(old_row["os_release"])
            self.assertIsNone(old_row["kernel_version"])
            # New identity values can be ingested after the migration.
            store2.ingest(_hdb_payload(batch_id="osmig1", vm="vm2", cycle=1))
            new_row = store2._conn.execute(
                "SELECT os_release, kernel_version FROM results"
                " WHERE batch_id = 'osmig1' AND vm_name = 'vm2'"
            ).fetchone()
            self.assertEqual(new_row["os_release"], "Red Hat Enterprise Linux 9.9 (Plow)")
            self.assertEqual(new_row["kernel_version"], "5.14.0-427.13.1.el9_4.x86_64")
        finally:
            store2.close()

    def test_status_fallback_from_rc(self) -> None:
        # No status/agent_state: fall back to the generic rc, not fio_rc.
        base = {
            "schema_version": 1,
            "record_type": "result",
            "source": "guest",
            "workload_kind": "hammerdb",
            "vm_name": "vm1",
            "cycle": 1,
        }
        self.store.ingest({**base, "batch_id": "gs1", "hdb_rc": 0})
        self.store.ingest({**base, "batch_id": "gs2", "hdb_rc": 5})
        ok = self.store._conn.execute(
            "SELECT status FROM results WHERE batch_id = 'gs1'"
        ).fetchone()
        bad = self.store._conn.execute(
            "SELECT status FROM results WHERE batch_id = 'gs2'"
        ).fetchone()
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(bad["status"], "error")

    def test_non_finite_metrics_omitted(self) -> None:
        self.assertEqual(
            wr.extract_metrics("hammerdb", {"tpm": float("inf"), "nopm": 5}),
            {"nopm": 5.0},
        )
        self.assertEqual(
            wr.aggregate_metric_bags([{"tpm": float("nan")}, {"tpm": 10.0}]),
            {"tpm": {"avg": 10.0, "p50": 10.0, "p99": 10.0}},
        )

    def test_backfill_batch_metrics_json_cold_start(self) -> None:
        self.store.ingest(_hdb_payload(batch_id="gc1", vm="vm1", tpm=100.0, nopm=40.0))
        self.store.ingest(_hdb_payload(batch_id="gc1", vm="vm2", tpm=300.0, nopm=60.0))
        # Simulate an upgrade: clear the denormalized columns so the cold-start
        # backfill path recomputes them.
        self.store._conn.execute(
            "UPDATE batches SET batch_metrics_json = NULL, list_sort_at = NULL"
        )
        self.store._conn.commit()
        self.store._backfill_batch_list_stats_columns()
        agg = self._batch_metrics("gc1")
        self.assertEqual(agg["tpm"]["avg"], 200.0)
        self.assertEqual(agg["nopm"]["avg"], 50.0)

    def test_backfill_batch_metrics_json_null_without_metrics(self) -> None:
        self.store.ingest(
            {
                "schema_version": 1,
                "record_type": "result",
                "source": "guest",
                "workload_kind": "stress-ng",
                "status": "ok",
                "batch_id": "gc2",
                "vm_name": "vm1",
                "cycle": 1,
            }
        )
        self.store._conn.execute(
            "UPDATE batches SET batch_metrics_json = NULL, list_sort_at = NULL"
        )
        self.store._conn.commit()
        self.store._backfill_batch_list_stats_columns()
        row = self.store._conn.execute(
            "SELECT batch_metrics_json FROM batches WHERE batch_id = 'gc2'"
        ).fetchone()
        self.assertIsNone(row["batch_metrics_json"])


class DbEngineTypeTests(unittest.TestCase):
    """Type carries the database engine for HammerDB results."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = wr.Store(Path(self._tmp.name))
        self.addCleanup(lambda: self.store.close())

    def _ingest(self, record_type: str = "result", db: str | None = "pg") -> None:
        payload = {
            "schema_version": 1,
            "record_type": record_type,
            "source": "guest",
            "workload_kind": "hammerdb",
            "batch_id": "db1",
            "vm_name": "vm1",
            "status": "ok",
            "reported_at": "2026-07-22T06:00:00Z",
        }
        if db:
            payload["workload"] = {"HDB_DB": db}
        self.store.ingest(payload)

    def _types(self) -> tuple:
        return (
            self.store._batch_workload_kind("db1"),
            self.store.list_batch_vms("db1")["items"][0]["latest_job_type"],
            self.store.get_vm("db1", "vm1")["cycles"][0]["workload_kind"],
        )

    def test_payload_db_engine(self) -> None:
        self.assertEqual(wr.payload_db_engine({"workload": {"HDB_DB": "MSSQL"}}), "mssql")
        self.assertIsNone(wr.payload_db_engine({"workload": {"HDB_DB": "a b"}}))
        self.assertIsNone(wr.payload_db_engine({}))

    def test_type_appends_engine(self) -> None:
        self._ingest()
        self.assertEqual(self._types(), ("hammerdb-pg",) * 3)

    def test_type_without_engine_is_unchanged(self) -> None:
        self._ingest(db=None)
        self.assertEqual(self._types(), ("hammerdb",) * 3)

    def test_batch_type_ignores_error_without_engine(self) -> None:
        self._ingest()
        self._ingest("error", db=None)
        self.assertEqual(self.store._batch_workload_kind("db1"), "hammerdb-pg")

    def test_interrupted_backfill_is_retried(self) -> None:
        self._ingest()
        # Column added, but the process stopped before the backfill committed.
        self.store._conn.execute("UPDATE results SET db_engine = NULL")
        self.store._conn.execute("PRAGMA user_version = 2")
        self.store._conn.commit()
        self.store.close()
        self.store = wr.Store(Path(self._tmp.name))
        self.assertEqual(self._types(), ("hammerdb-pg",) * 3)

    def test_backfill_is_committed_on_reopen(self) -> None:
        self._ingest()
        self.store._conn.execute("UPDATE results SET db_engine = NULL")
        self.store._conn.execute("PRAGMA user_version = 2")
        self.store._conn.commit()
        self.store.close()
        self.store = wr.Store(Path(self._tmp.name))
        # A second connection only sees committed changes.
        other = sqlite3.connect(self.store._conn.execute("PRAGMA database_list").fetchone()[2])
        try:
            self.assertEqual(other.execute("PRAGMA user_version").fetchone()[0], 3)
        finally:
            other.close()

    def test_batch_type_keeps_kind_that_prefixes_another(self) -> None:
        for kind in ("stress", "stress-ng"):
            self.store.ingest(
                {
                    "schema_version": 1,
                    "record_type": "result",
                    "workload_kind": kind,
                    "batch_id": "db1",
                    "vm_name": "vm1",
                }
            )
        self.assertEqual(self.store._batch_workload_kind("db1"), "stress/stress-ng")

    def test_existing_database_is_backfilled(self) -> None:
        self._ingest()
        self.store._conn.execute("ALTER TABLE results DROP COLUMN db_engine")
        self.store._conn.execute("PRAGMA user_version = 2")
        self.store._conn.commit()
        self.store.close()
        self.store = wr.Store(Path(self._tmp.name))
        self.assertEqual(self._types(), ("hammerdb-pg",) * 3)


if __name__ == "__main__":
    unittest.main()
