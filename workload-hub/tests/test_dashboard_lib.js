#!/usr/bin/env node
"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const lib = require(path.join(
  __dirname,
  "..",
  "webui",
  "dashboard-lib.js"
));

describe("fmtTs", () => {
  it("formats unix seconds as UTC Z", () => {
    assert.equal(lib.fmtTs(1784699425), "2026-07-22T05:50:25Z");
  });

  it("passes through ISO with Z", () => {
    assert.equal(lib.fmtTs("2026-07-22T05:50:25Z"), "2026-07-22T05:50:25Z");
  });

  it("treats naive ISO as UTC", () => {
    assert.equal(lib.fmtTs("2026-07-22T05:50:25"), "2026-07-22T05:50:25Z");
  });

  it("returns em dash for null", () => {
    assert.equal(lib.fmtTs(null), "—");
  });
});

describe("fmtInt / fmtBwExact", () => {
  it("shows exact integers with thousands separators, never k/M", () => {
    assert.equal(lib.fmtInt(18432), "18,432");
    assert.equal(lib.fmtInt(45000), "45,000");
    assert.equal(lib.fmtInt(999), "999");
    assert.equal(lib.fmtInt(1234567), "1,234,567");
  });

  it("rounds fractions and handles missing values", () => {
    assert.equal(lib.fmtInt(18431.6), "18,432");
    assert.equal(lib.fmtInt(0), "0");
    assert.equal(lib.fmtInt(null), "—");
    assert.equal(lib.fmtInt(undefined), "—");
    assert.equal(lib.fmtInt("abc"), "—");
  });

  it("fmtBwExact appends B/s without abbreviating", () => {
    assert.equal(lib.fmtBwExact(45678901), "45,678,901 B/s");
    assert.equal(lib.fmtBwExact(null), "—");
  });
});

describe("fmtMemGiB", () => {
  it("converts MemTotal KiB to GiB", () => {
    assert.equal(lib.fmtMemGiB(1024 * 1024), "1.00 GiB");
    assert.equal(lib.fmtMemGiB(647000), "0.62 GiB");
  });

  it("returns em dash for missing values", () => {
    assert.equal(lib.fmtMemGiB(null), "—");
    assert.equal(lib.fmtMemGiB(undefined), "—");
  });
});

describe("jobMetricColumns", () => {
  it("enables only columns that have at least one value", () => {
    assert.deepEqual(
      lib.jobMetricColumns([
        { iops: 1000, bw_bytes: 4096, rc: 0 },
        { tpm: 27000, nopm: 12000, error_message: "boom" },
      ]),
      { rc: true, iops: true, bw: true, tpm: true, nopm: true, error: true }
    );
  });

  it("hides empty metric columns", () => {
    assert.deepEqual(lib.jobMetricColumns([{ status: "ok" }]), {
      rc: false,
      iops: false,
      bw: false,
      tpm: false,
      nopm: false,
      error: false,
    });
    assert.deepEqual(lib.jobMetricColumns([]), {
      rc: false,
      iops: false,
      bw: false,
      tpm: false,
      nopm: false,
      error: false,
    });
  });
});

describe("vmsJobColumns", () => {
  it("enables only the columns the batch's latest jobs actually have", () => {
    // A hammerdb-only batch: TPM/NOPM show, IOPS/BW/Error stay hidden; rc is never a column.
    assert.deepEqual(
      lib.vmsJobColumns([
        { latest_job_tpm: 27000, latest_job_nopm: 12000 },
        { latest_job_error_message: "boom" },
      ]),
      { iops: false, bw: false, tpm: true, nopm: true, error: true }
    );
  });

  it("enables fio-flavored columns instead of hammerdb ones", () => {
    assert.deepEqual(
      lib.vmsJobColumns([{ latest_job_iops: 1000, latest_job_bw_bytes: 4096 }]),
      { iops: true, bw: true, tpm: false, nopm: false, error: false }
    );
  });

  it("hides every optional column with no jobs yet", () => {
    assert.deepEqual(lib.vmsJobColumns([]), {
      iops: false,
      bw: false,
      tpm: false,
      nopm: false,
      error: false,
    });
  });
});

describe("vmsTheadHtml / vmsColumnCount", () => {
  it("includes only the headers for enabled columns, after the 6 fixed ones", () => {
    const cols = { iops: false, bw: false, tpm: true, nopm: true, error: false };
    const html = lib.vmsTheadHtml(cols);
    assert.doesNotMatch(html, /<th>rc<\/th>/);
    assert.match(html, /<th>TPM<\/th>/);
    assert.match(html, /<th>NOPM<\/th>/);
    assert.doesNotMatch(html, /IOPS avg/);
    assert.doesNotMatch(html, /BW avg/);
    assert.doesNotMatch(html, /Error/);
    assert.equal(lib.vmsColumnCount(cols), 8);
  });

  it("counts 6 when no optional columns are enabled", () => {
    const cols = { iops: false, bw: false, tpm: false, nopm: false, error: false };
    assert.equal(lib.vmsColumnCount(cols), 6);
  });
});

describe("summarizeBatchList", () => {
  it("counts batches and configured VMs, and sums error_count", () => {
    const totals = lib.summarizeBatchList([
      { error_count: 2, vm_summary: { configured: 5, error: 0 } },
      { error_count: 0, vm_summary: { configured: 3, error: 1 } },
      { error_count: 1, total_vms: 4 },
    ]);
    assert.deepEqual(totals, { batches: 3, configured: 12, error: 3 });
  });

  it("flags a batch whose only error is a standalone error record", () => {
    // vm_summary.error stays 0 for a setup_error record, but error_count is 1.
    const totals = lib.summarizeBatchList([
      { error_count: 1, vm_summary: { configured: 1, error: 0 } },
    ]);
    assert.equal(totals.error, 1);
  });

  it("handles missing fields and empty input", () => {
    assert.deepEqual(lib.summarizeBatchList([]), {
      batches: 0,
      configured: 0,
      error: 0,
    });
    assert.deepEqual(lib.summarizeBatchList([{}]), {
      batches: 1,
      configured: 0,
      error: 0,
    });
  });
});

describe("summarizeWorkload", () => {
  it("derives running/succeeded/failed from vm_summary states", () => {
    // checked_in = idle + running + queued + error + stale = 2+3+1+1+1 = 8
    const w = lib.summarizeWorkload({
      workload_kind: "fio",
      vm_summary: {
        configured: 10,
        checked_in: 8,
        idle: 2,
        running: 3,
        queued: 1,
        error: 1,
        stale: 1,
        waiting: 2,
      },
    });
    assert.equal(w.kind, "fio");
    assert.equal(w.running, 3);
    assert.equal(w.failed, 1);
    assert.equal(w.queued, 1);
    assert.equal(w.waiting, 2);
    assert.equal(w.stale, 1);
    // succeeded = checked_in - running - queued - error - stale = 8-3-1-1-1 = 2 (idle)
    assert.equal(w.succeeded, 2);
  });

  it("joins multiple kinds and never returns a negative succeeded", () => {
    const w = lib.summarizeWorkload({
      workload_kind: "fio/stress-ng",
      vm_summary: { configured: 4, checked_in: 1, running: 3, error: 0 },
    });
    assert.equal(w.kind, "fio/stress-ng");
    assert.equal(w.succeeded, 0);
  });

  it("handles missing workload_kind and vm_summary", () => {
    const w = lib.summarizeWorkload({ total_vms: 5 });
    assert.equal(w.kind, null);
    assert.equal(w.configured, 5);
    assert.deepEqual(
      [w.running, w.succeeded, w.failed, w.queued, w.waiting, w.stale, w.checkedIn],
      [0, 0, 0, 0, 0, 0, 0]
    );
    assert.deepEqual(w.metrics, {});
  });

  it("exposes TPM/NOPM/IOPS sums when present", () => {
    const w = lib.summarizeWorkload({
      latest_metrics: {
        tpm: { sum: 75135, vms: 1 },
        nopm: { sum: 32617, vms: 1 },
      },
      vm_summary: { configured: 1, checked_in: 1, idle: 1 },
    });
    assert.deepEqual(w.metrics, { tpm: 75135, nopm: 32617 });
  });
});

describe("workloadMetricSums", () => {
  it("sums from latest_metrics only", () => {
    assert.deepEqual(
      lib.workloadMetricSums({
        latest_metrics: {
          tpm: { sum: 12000, vms: 2 },
          nopm: { sum: 500, vms: 2 },
        },
        batch_metrics_json: '{"tpm":{"avg":999}}',
        iops_avg: 12345,
      }),
      { tpm: 12000, nopm: 500 }
    );
  });

  it("returns empty when latest_metrics is missing", () => {
    assert.deepEqual(
      lib.workloadMetricSums({
        batch_metrics_json: '{"tpm":{"avg":999}}',
        iops_avg: 12345,
      }),
      {}
    );
  });
});

describe("compareJobsNewestFirst", () => {
  it("sorts by stopped_at descending", () => {
    const older = { stopped_at: 200, cycle: 1 };
    const newer = { stopped_at: 400, cycle: 2 };
    assert.equal(lib.compareJobsNewestFirst(newer, older) < 0, true);
    assert.equal(lib.compareJobsNewestFirst(older, newer) > 0, true);
  });

  it("falls back to started_at, then reported_at, then created_at", () => {
    const onlyReported = { reported_at: 900, cycle: 1 };
    const onlyCreated = { created_at: 800, cycle: 1 };
    // No stop/start on either side: reported_at (900) beats created_at (800).
    assert.equal(lib.compareJobsNewestFirst(onlyReported, onlyCreated) < 0, true);
    // A stopped_at on one side still wins over a reported_at on the other.
    const stopped = { stopped_at: 700, cycle: 1 };
    assert.equal(lib.compareJobsNewestFirst(onlyReported, stopped) < 0, true);
    // started_at is preferred over reported_at on the same row.
    const withStart = { started_at: 950, reported_at: 10, cycle: 1 };
    assert.equal(lib.compareJobsNewestFirst(withStart, onlyReported) < 0, true);
  });

  it("breaks timestamp ties by higher cycle number first", () => {
    const a = { stopped_at: 500, cycle: 3 };
    const b = { stopped_at: 500, cycle: 7 };
    assert.equal(lib.compareJobsNewestFirst(b, a) < 0, true);
    assert.equal(lib.compareJobsNewestFirst(a, b) > 0, true);
    // Equal timestamps and cycles are a stable tie (comparator returns 0).
    assert.equal(lib.compareJobsNewestFirst(a, { ...a }), 0);
  });

  it("treats rows without timestamps as oldest", () => {
    const noTs = { cycle: 9 };
    const withTs = { reported_at: 1, cycle: 1 };
    assert.equal(lib.compareJobsNewestFirst(noTs, withTs) > 0, true);
    assert.equal(lib.compareJobsNewestFirst(withTs, noTs) < 0, true);
    assert.equal(lib.compareJobsNewestFirst(null, undefined), 0);
  });
});

describe("pruneJobSelection", () => {
  it("keeps only ids still present among the cycles' result_id", () => {
    const cycles = [{ result_id: "a" }, { result_id: "b" }];
    assert.deepEqual(lib.pruneJobSelection(["a", "b", "c"], cycles), ["a", "b"]);
  });

  it("drops a selected id whose job was deleted", () => {
    const cycles = [{ result_id: "a" }];
    assert.deepEqual(lib.pruneJobSelection(["a", "deleted"], cycles), ["a"]);
  });

  it("handles an empty selection or an empty/missing cycles list", () => {
    assert.deepEqual(lib.pruneJobSelection([], [{ result_id: "a" }]), []);
    assert.deepEqual(lib.pruneJobSelection(["a"], []), []);
    assert.deepEqual(lib.pruneJobSelection(["a"], undefined), []);
  });
});

describe("computeJobLabels", () => {
  it("numbers result/cycle rows descending, newest first", () => {
    const cycles = [
      { record_type: "result" },
      { record_type: "cycle" },
      { record_type: "result" },
    ];
    assert.deepEqual(lib.computeJobLabels(cycles), ["3", "2", "1"]);
  });

  it("gives error/event rows a dash and does not consume a number", () => {
    const cycles = [
      { record_type: "result" },
      { record_type: "error" },
      { record_type: "result" },
      { record_type: "event" },
    ];
    assert.deepEqual(lib.computeJobLabels(cycles), ["2", "—", "1", "—"]);
  });

  it("returns an empty array for an empty list", () => {
    assert.deepEqual(lib.computeJobLabels([]), []);
  });
});

describe("hasExportableResults", () => {
  it("is true when a result or cycle record is present", () => {
    assert.equal(lib.hasExportableResults([{ record_type: "result" }]), true);
    assert.equal(lib.hasExportableResults([{ record_type: "cycle" }]), true);
    // Missing record_type is treated as an exportable (legacy) result.
    assert.equal(lib.hasExportableResults([{ cycle: 1 }]), true);
  });

  it("is false when only error/event records are present", () => {
    assert.equal(
      lib.hasExportableResults([
        { record_type: "error" },
        { record_type: "event" },
      ]),
      false
    );
  });

  it("is false for empty or missing input", () => {
    assert.equal(lib.hasExportableResults([]), false);
    assert.equal(lib.hasExportableResults(null), false);
  });
});

describe("fmtRelativeTime", () => {
  const now = 1_000_000; // fixed "now" in unix seconds

  it("buckets recent times into min/hours/days ago", () => {
    assert.equal(lib.fmtRelativeTime(now - 10, now), "just now");
    assert.equal(lib.fmtRelativeTime(now - 60, now), "1 min ago");
    assert.equal(lib.fmtRelativeTime(now - 5 * 60, now), "5 min ago");
    assert.equal(lib.fmtRelativeTime(now - 60 * 60, now), "1 hour ago");
    assert.equal(lib.fmtRelativeTime(now - 3 * 3600, now), "3 hours ago");
    assert.equal(lib.fmtRelativeTime(now - 24 * 3600, now), "1 day ago");
    assert.equal(lib.fmtRelativeTime(now - 5 * 86400, now), "5 days ago");
  });

  it("extends to months and years", () => {
    assert.equal(lib.fmtRelativeTime(now - 30 * 86400, now), "1 month ago");
    assert.equal(lib.fmtRelativeTime(now - 60 * 86400, now), "2 months ago");
    assert.equal(lib.fmtRelativeTime(now - 365 * 86400, now), "1 year ago");
    assert.equal(lib.fmtRelativeTime(now - 2 * 365 * 86400, now), "2 years ago");
  });

  it("clamps future timestamps and handles null", () => {
    assert.equal(lib.fmtRelativeTime(now + 500, now), "just now");
    assert.equal(lib.fmtRelativeTime(null, now), "—");
  });
});

describe("utcDateDaysAgo", () => {
  it("returns the UTC date N days before the given instant", () => {
    const now = new Date("2026-12-07T03:00:00Z");
    assert.equal(lib.utcDateDaysAgo(0, now), "2026-12-07");
    assert.equal(lib.utcDateDaysAgo(6, now), "2026-12-01");
  });

  it("crosses month boundaries", () => {
    assert.equal(
      lib.utcDateDaysAgo(7, new Date("2026-01-03T12:00:00Z")),
      "2025-12-27"
    );
  });

  it("accepts a unix-ms timestamp and defaults days to 0", () => {
    assert.equal(lib.utcDateDaysAgo(1, Date.UTC(2026, 11, 7)), "2026-12-06");
    assert.equal(typeof lib.utcDateDaysAgo(undefined, Date.UTC(2026, 11, 7)), "string");
  });
});

describe("resultsExportPath", () => {
  it("builds a batch-scoped export path", () => {
    assert.equal(
      lib.resultsExportPath("a1b2c3"),
      "/v1/batches/a1b2c3/results?export=1&record_type=result"
    );
  });

  it("adds the vm filter when given", () => {
    assert.equal(
      lib.resultsExportPath("a1b2c3", { vm: "vm-1" }),
      "/v1/batches/a1b2c3/results?export=1&record_type=result&vm=vm-1"
    );
  });

  it("honors a custom record_type and encodes the batch id", () => {
    assert.equal(
      lib.resultsExportPath("a b/c", { recordType: "error" }),
      "/v1/batches/a%20b%2Fc/results?export=1&record_type=error"
    );
  });
});

describe("resultsExportFilename", () => {
  it("names batch and vm scopes", () => {
    assert.equal(lib.resultsExportFilename("a1b2c3"), "results-a1b2c3.ndjson");
    assert.equal(
      lib.resultsExportFilename("a1b2c3", "vm-1"),
      "results-a1b2c3-vm-1.ndjson"
    );
  });
});

describe("parseRoute", () => {
  it("defaults to runs list", () => {
    assert.deepEqual(lib.parseRoute("#/runs"), { name: "runs" });
    assert.deepEqual(lib.parseRoute(""), { name: "runs" });
  });

  it("parses batch detail", () => {
    assert.deepEqual(lib.parseRoute("#/runs/a1b2c3"), {
      name: "run",
      batchId: "a1b2c3",
    });
  });

  it("parses vm and cycle routes", () => {
    assert.deepEqual(lib.parseRoute("#/runs/a1b2c3/vms/vm-1"), {
      name: "vm",
      batchId: "a1b2c3",
      vm: "vm-1",
    });
    assert.deepEqual(lib.parseRoute("#/runs/a1b2c3/vms/vm-1/cycles/2"), {
      name: "cycle",
      batchId: "a1b2c3",
      vm: "vm-1",
      cycle: "2",
    });
  });

  it("parses timestamps routes", () => {
    assert.deepEqual(lib.parseRoute("#/timestamps"), { name: "timestamps" });
    assert.deepEqual(lib.parseRoute("#/runs/a1b2c3/timestamps"), {
      name: "batch-timestamps",
      batchId: "a1b2c3",
    });
  });

  it("parses payload route", () => {
    assert.deepEqual(lib.parseRoute("#/runs/a1b2c3/payload/deadbeef"), {
      name: "payload",
      batchId: "a1b2c3",
      resultId: "deadbeef",
    });
  });
});

describe("boot durations and CSV", () => {
  const started = 1000;
  const dvCreated = 1020;
  const vms = [
    { vm_name: "vm-a", namespace: "ns1", boot_timestamp_unix: 1045, dv_created_at_unix: 1020 },
    { vm_name: "vm-b", namespace: "ns1", boot_timestamp_unix: 1100, dv_created_at_unix: 1030 },
    { vm_name: "vm-c", namespace: "ns1", boot_timestamp_unix: null },
  ];

  it("computes DV→boot durations preferring per-VM dv_created", () => {
    assert.deepEqual(lib.bootDurationsSeconds(vms, started, dvCreated), [
      { vm_name: "vm-a", seconds: 25 },
      { vm_name: "vm-b", seconds: 70 },
    ]);
  });

  it("skips VMs missing per-VM dv when any VM has dv_created", () => {
    const mixed = [
      { vm_name: "vm-a", boot_timestamp_unix: 1060, dv_created_at_unix: 1000 },
      { vm_name: "vm-b", boot_timestamp_unix: 5000, dv_created_at_unix: null },
    ];
    assert.deepEqual(lib.bootDurationsSeconds(mixed, 900, 1000), [
      { vm_name: "vm-a", seconds: 60 },
    ]);
  });

  it("falls back to batch started_at when no DV times", () => {
    const plain = [
      { vm_name: "vm-a", boot_timestamp_unix: 1045 },
      { vm_name: "vm-b", boot_timestamp_unix: 1100 },
    ];
    assert.deepEqual(lib.bootDurationsSeconds(plain, started), [
      { vm_name: "vm-a", seconds: 45 },
      { vm_name: "vm-b", seconds: 100 },
    ]);
  });

  it("summarizes avg/min/max", () => {
    assert.equal(
      lib.fmtBootTimeSummary(vms, started, dvCreated),
      "DV→boot avg 48s · min 25s · max 70s"
    );
    assert.equal(lib.fmtBootTimeSummary([], started), "Boot time —");
  });

  it("builds boot times CSV with DV columns", () => {
    const csv = lib.buildBootTimesCsv("a1b2c3", vms, started, dvCreated);
    const lines = csv.trim().split("\n");
    assert.equal(
      lines[0],
      "batch_id,vm_name,namespace,base_dv_creation_s,snapshot_creation_s,dv_creation_s,data_dv_creation_s,vm_ready_s,vm_provision_s,batch_started_at_utc,base_dv_created_at_utc,base_dv_ready_at_utc,base_dv_bound_at_utc,snapshot_created_at_utc,snapshot_ready_at_utc,dv_created_at_utc,dv_ready_at_utc,pvc_created_at_utc,pvc_bound_at_utc,data_dv_created_at_utc,data_dv_ready_at_utc,data_pvc_created_at_utc,data_pvc_bound_at_utc,ssh_ready_at_utc,boot_timestamp_utc"
    );
    const a = lines[1].split(",");
    const b = lines[2].split(",");
    const c = lines[3].split(",");
    assert.equal(a[0], "a1b2c3");
    assert.equal(a[1], "vm-a");
    assert.equal(a[2], "ns1");
    assert.equal(a[7], "25"); // vm_ready_s: 1045-1020
    assert.equal(a[8], ""); // no pvc_bound → empty vm_provision_s
    assert.equal(a[9], lib.fmtTs(started));
    assert.equal(a[15], lib.fmtTs(1020));
    assert.equal(a[24], lib.fmtTs(1045));
    assert.equal(b[1], "vm-b");
    assert.equal(b[7], "70"); // 1100-1030
    assert.equal(b[8], "");
    assert.equal(b[15], lib.fmtTs(1030));
    assert.equal(b[24], lib.fmtTs(1100));
    assert.equal(c[1], "vm-c");
    assert.equal(c[7], ""); // no boot → empty vm_ready_s
    assert.equal(c[8], "");
    assert.equal(c[24], ""); // null boot → empty cell
  });

  it("fills base DV and snapshot columns in boot times CSV", () => {
    const rich = [
      {
        vm_name: "vm-a",
        namespace: "ns1",
        boot_timestamp_unix: 1100,
        base_dv_created_at_unix: 1005,
        base_dv_ready_at_unix: 1010,
        base_dv_bound_at_unix: 1011,
        snapshot_created_at_unix: 1015,
        snapshot_ready_at_unix: 1018,
        dv_created_at_unix: 1020,
        dv_ready_at_unix: 1022,
        pvc_created_at_unix: 1025,
        pvc_bound_at_unix: 1026,
        data_dv_created_at_unix: 1028,
        data_dv_ready_at_unix: 1029,
        data_pvc_created_at_unix: 1030,
        data_pvc_bound_at_unix: 1031,
        ssh_ready_at_unix: 1050,
      },
    ];
    const csv = lib.buildBootTimesCsv("a1b2c3", rich, started, dvCreated);
    const cols = csv.trim().split("\n")[1].split(",");
    assert.equal(cols[0], "a1b2c3");
    assert.equal(cols[1], "vm-a");
    assert.equal(cols[2], "ns1");
    // durations: bound-created / ready-created / pvc_bound-dv_created / data / boot-dv
    assert.equal(cols[3], "6"); // 1011-1005
    assert.equal(cols[4], "3"); // 1018-1015
    assert.equal(cols[5], "6"); // 1026-1020
    assert.equal(cols[6], "3"); // 1031-1028
    assert.equal(cols[7], "80"); // 1100-1020
    assert.equal(cols[8], "74"); // 1100-1026 vm_provision_s
    assert.equal(cols[9], lib.fmtTs(started));
    assert.equal(cols[10], lib.fmtTs(1005));
    assert.equal(cols[11], lib.fmtTs(1010));
    assert.equal(cols[12], lib.fmtTs(1011));
    assert.equal(cols[13], lib.fmtTs(1015));
    assert.equal(cols[14], lib.fmtTs(1018));
    assert.equal(cols[15], lib.fmtTs(1020));
    assert.equal(cols[23], lib.fmtTs(1050));
    assert.equal(cols[24], lib.fmtTs(1100));
  });

  it("builds cross-batch timestamps CSV", () => {
    const csv = lib.buildCrossBatchTimestampsCsv([
      {
        batch_id: "b1",
        basename: "rhel9",
        cloudinit: "workload/x.yaml",
        vm_name: "vm-a",
        namespace: "ns1",
        batch_started_at: 1000,
        base_dv_created_at: 1005,
        base_dv_ready_at: 1010,
        base_dv_bound_at: 1011,
        snapshot_created_at: 1015,
        snapshot_ready_at: 1018,
        dv_created_at: 1020,
        dv_ready_at: 1022,
        pvc_created_at: 1025,
        pvc_bound_at: 1026,
        data_dv_created_at: 1028,
        data_dv_ready_at: 1029,
        data_pvc_created_at: 1030,
        data_pvc_bound_at: 1031,
        ssh_ready_at: 1050,
        boot_timestamp: 1100,
      },
    ]);
    const lines = csv.trim().split("\n");
    assert.equal(
      lines[0],
      "batch_id,basename,cloudinit,vm_name,namespace,base_dv_creation_s,snapshot_creation_s,dv_creation_s,data_dv_creation_s,vm_ready_s,vm_provision_s,batch_started_at_utc,base_dv_created_at_utc,base_dv_ready_at_utc,base_dv_bound_at_utc,snapshot_created_at_utc,snapshot_ready_at_utc,dv_created_at_utc,dv_ready_at_utc,pvc_created_at_utc,pvc_bound_at_utc,data_dv_created_at_utc,data_dv_ready_at_utc,data_pvc_created_at_utc,data_pvc_bound_at_utc,ssh_ready_at_utc,boot_timestamp_utc"
    );
    assert.ok(lines[1].startsWith("b1,rhel9,workload/x.yaml,vm-a,ns1,"));
    assert.ok(lines[1].endsWith(lib.fmtTs(1100)));
    const cols = lines[1].split(",");
    assert.equal(cols[5], "6");
    assert.equal(cols[6], "3");
    assert.equal(cols[7], "6");
    assert.equal(cols[8], "3");
    assert.equal(cols[9], "80");
    assert.equal(cols[10], "74"); // boot - pvc_bound
    assert.equal(cols[12], lib.fmtTs(1005));
    assert.equal(cols[13], lib.fmtTs(1010));
    assert.equal(cols[14], lib.fmtTs(1011));
    assert.equal(cols[15], lib.fmtTs(1015));
    assert.equal(cols[16], lib.fmtTs(1018));
    assert.equal(cols[25], lib.fmtTs(1050));
  });

  it("leaves base/snapshot CSV cells empty when absent", () => {
    const csv = lib.buildBootTimesCsv(
      "a1b2c3",
      [{ vm_name: "vm-a", namespace: "ns1", boot_timestamp_unix: 1045, dv_created_at_unix: 1020 }],
      started,
      dvCreated
    );
    const cols = csv.trim().split("\n")[1].split(",");
    // duration cols empty except vm_ready (boot - dv)
    assert.equal(cols[3], "");
    assert.equal(cols[4], "");
    assert.equal(cols[5], "");
    assert.equal(cols[6], "");
    assert.equal(cols[7], "25");
    assert.equal(cols[8], "");
    // absolute base/snapshot empty; dv present
    assert.equal(cols[10], "");
    assert.equal(cols[11], "");
    assert.equal(cols[12], "");
    assert.equal(cols[13], "");
    assert.equal(cols[15], lib.fmtTs(1020));
  });

  it("durationSeconds returns empty when either side is missing", () => {
    assert.equal(lib.durationSeconds(null, 10), "");
    assert.equal(lib.durationSeconds(20, null), "");
    assert.equal(lib.durationSeconds(25, 10), "15");
  });

  it("escapes CSV fields", () => {
    assert.equal(lib.csvEscape('a,b'), '"a,b"');
    assert.equal(lib.csvEscape('say "hi"'), '"say ""hi"""');
  });
});

describe("pagination", () => {
  it("defaults to 100 rows per page", () => {
    assert.equal(lib.DEFAULT_PAGE_SIZE, 100);
  });

  it("pagerMeta clamps page and computes slice bounds", () => {
    const m = lib.pagerMeta(250, 2, 100);
    assert.deepEqual(m, {
      page: 2,
      pageSize: 100,
      total: 250,
      totalPages: 3,
      start: 100,
      end: 200,
    });
    assert.equal(lib.pagerMeta(250, 0, 100).page, 1);
    assert.equal(lib.pagerMeta(250, 99, 100).page, 3);
    assert.equal(lib.pagerMeta(0, 1, 100).totalPages, 1);
  });

  it("slicePage returns the requested window", () => {
    const items = Array.from({ length: 105 }, (_, i) => i + 1);
    const first = lib.slicePage(items, 1, 100);
    assert.equal(first.meta.page, 1);
    assert.deepEqual(first.items, items.slice(0, 100));
    const last = lib.slicePage(items, 2, 100);
    assert.equal(last.meta.page, 2);
    assert.deepEqual(last.items, items.slice(100));
  });
});

describe("escapeHtml / statusBadge", () => {
  it("escapes HTML", () => {
    assert.equal(lib.escapeHtml('<a "x">'), "&lt;a &quot;x&quot;&gt;");
  });

  it("renders status badges", () => {
    assert.equal(lib.statusBadge("ok"), '<span class="badge ok">ok</span>');
    assert.ok(lib.statusBadge("post_error").includes("warn"));
    assert.ok(lib.statusBadge(null, 1).includes("fio_error"));
  });
});

describe("normalizeApiBase / apiUrl", () => {
  it("normalizes empty and strips trailing slashes", () => {
    assert.equal(lib.normalizeApiBase(""), "");
    assert.equal(lib.normalizeApiBase("  "), "");
    assert.equal(lib.normalizeApiBase("http://lab:8080/"), "http://lab:8080");
    assert.equal(lib.normalizeApiBase("http://lab:8080///"), "http://lab:8080");
  });

  it("adds http:// when scheme missing", () => {
    assert.equal(lib.normalizeApiBase("127.0.0.1:8080"), "http://127.0.0.1:8080");
    assert.equal(lib.normalizeApiBase("lab.example:8080"), "http://lab.example:8080");
  });

  it("builds same-origin or absolute API URLs", () => {
    assert.equal(lib.apiUrl("/v1/batches", ""), "/v1/batches");
    assert.equal(lib.apiUrl("v1/batches", ""), "/v1/batches");
    assert.equal(
      lib.apiUrl("/v1/batches", "http://lab:8080"),
      "http://lab:8080/v1/batches"
    );
    assert.equal(
      lib.apiUrl("/healthz", "http://lab:8080/"),
      "http://lab:8080/healthz"
    );
  });
});

describe("createApiCache", () => {
  it("returns null on miss and cloned data on fresh hit", () => {
    const cache = lib.createApiCache({ ttlMs: 30_000 });
    assert.equal(cache.get("http://lab:8080", "GET", "/v1/batches?archived=0"), null);
    cache.set("http://lab:8080", "GET", "/v1/batches?archived=0", { items: [{ batch_id: "a1" }] }, 1000);
    const hit = cache.get("http://lab:8080", "GET", "/v1/batches?archived=0", 1010);
    assert.deepEqual(hit, { items: [{ batch_id: "a1" }] });
    hit.items[0].batch_id = "mutated";
    const hit2 = cache.get("http://lab:8080", "GET", "/v1/batches?archived=0", 1020);
    assert.equal(hit2.items[0].batch_id, "a1");
  });

  it("expires entries after TTL", () => {
    const cache = lib.createApiCache({ ttlMs: 1000 });
    cache.set("http://lab:8080", "GET", "/v1/batches", { items: [] }, 1000);
    assert.notEqual(cache.get("http://lab:8080", "GET", "/v1/batches", 1500), null);
    assert.equal(cache.get("http://lab:8080", "GET", "/v1/batches", 2001), null);
  });

  it("keys include api base, method, and path", () => {
    const cache = lib.createApiCache();
    assert.equal(
      cache.apiCacheKey("http://lab:8080/", "get", "v1/batches"),
      "http://lab:8080|GET|/v1/batches"
    );
    assert.equal(
      cache.apiCacheKey("", "GET", "/healthz"),
      "|GET|/healthz"
    );
  });

  it("invalidatePathPrefix removes matching entries", () => {
    const cache = lib.createApiCache({ ttlMs: 60_000 });
    cache.set("", "GET", "/v1/batches", { items: [] }, 1);
    cache.set("", "GET", "/v1/batches/a1", { batch_id: "a1" }, 1);
    cache.set("", "GET", "/v1/timestamps", { items: [] }, 1);
    cache.invalidatePathPrefix("/v1/batches");
    assert.equal(cache.get("", "GET", "/v1/batches", 2), null);
    assert.equal(cache.get("", "GET", "/v1/batches/a1", 2), null);
    assert.notEqual(cache.get("", "GET", "/v1/timestamps", 2), null);
  });
});
