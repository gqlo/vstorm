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

  it("fmtBwExact keeps fractions", () => {
    assert.equal(lib.fmtBwExact(0.3), "0.3 B/s");
    assert.equal(lib.fmtBwExact(1234567.25), "1,234,567.25 B/s");
    assert.equal(lib.fmtBwExact("abc"), "—");
  });
});

describe("systemInfoHtml", () => {
  it("shows CPU/RAM and OS/kernel from the payload", () => {
    const html = lib.systemInfoHtml({
      cpu_count: 4,
      mem_total_kb: 8 * 1024 * 1024,
      os_release: "Fedora <41>",
      kernel_version: "6.11.0",
    });
    assert.match(html, /<dt>CPU \/ RAM<\/dt><dd>4 \/ 8\.00 GiB<\/dd>/);
    assert.match(html, /<dt>OS \/ Kernel<\/dt><dd>Fedora &lt;41&gt; \/ 6\.11\.0<\/dd>/);
  });

  it("dashes missing fields and is empty when none are reported", () => {
    assert.match(lib.systemInfoHtml({ cpu_count: 2 }), /<dd>2 \/ —<\/dd>/);
    assert.equal(lib.systemInfoHtml({ record_type: "manifest" }), "");
    assert.equal(lib.systemInfoHtml(null), "");
  });
});

describe("jobMetricColumns", () => {
  it("enables only columns that have at least one value", () => {
    assert.deepEqual(
      lib.jobMetricColumns([
        { iops: 1000, bw_bytes: 4096, rc: 0 },
        { tpm: 27000, nopm: 12000, error_message: "boom" },
      ]),
      { rc: true, iops: true, bw: true, tpm: true, nopm: true,
 p95: false,
 p99: false, error: true }
    );
  });

  it("hides empty metric columns", () => {
    assert.deepEqual(lib.jobMetricColumns([{ status: "ok" }]), {
      rc: false,
      iops: false,
      bw: false,
      tpm: false,
      nopm: false,
      p95: false,
      p99: false,
      error: false,
    });
    assert.deepEqual(lib.jobMetricColumns([]), {
      rc: false,
      iops: false,
      bw: false,
      tpm: false,
      nopm: false,
      p95: false,
      p99: false,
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
      { iops: false, bw: false, tpm: true, nopm: true,
 p95: false,
 p99: false, error: true }
    );
  });

  it("enables fio-flavored columns instead of hammerdb ones", () => {
    assert.deepEqual(
      lib.vmsJobColumns([{ latest_job_iops: 1000, latest_job_bw_bytes: 4096 }]),
      { iops: true, bw: true, tpm: false, nopm: false,
 p95: false,
 p99: false, error: false }
    );
  });

  it("hides every optional column with no jobs yet", () => {
    assert.deepEqual(lib.vmsJobColumns([]), {
      iops: false,
      bw: false,
      tpm: false,
      nopm: false,
      p95: false,
      p99: false,
      error: false,
    });
  });
});

describe("vmsPagePath", () => {
  it("asks for the latest job stop first", () => {
    assert.equal(
      lib.vmsPagePath("a b", { limit: 100, offset: 0, failedOnly: false, snapshot: null }),
      "/v1/batches/a%20b/vms?limit=100&offset=0&sort=job_stop&order=desc"
    );
  });

  it("adds the failed filter and the snapshot, including snapshot 0", () => {
    const path = lib.vmsPagePath("b1", { limit: 100, offset: 100, failedOnly: true, snapshot: 0 });
    assert.match(path, /&sort=job_stop&order=desc&failed_only=1&snapshot=0$/);
  });
});

describe("payloadSummaryHtml", () => {
  it("shows status and error but no TPM, NOPM or latency", () => {
    const html = lib.payloadSummaryHtml(
      {
        hdb_rc: 1,
        status: "error",
        error_message: "<boom>",
        tpm: 161047,
        nopm: 70006,
        hammerdb_report: { latency: { NEWORD: { p50_ms: 1, p95_ms: 2, p99_ms: 5 } } },
      },
      {}
    );
    assert.match(html, /<dt>Exit \/ status<\/dt><dd>1 /);
    assert.match(html, /<dt>Error<\/dt><dd>&lt;boom&gt;<\/dd>/);
    assert.doesNotMatch(html, /TPM|NOPM|NEWORD|p95/);
  });
});

describe("vstormRunHtml / payloadSummaryHtml", () => {
  const run = {
    namespace: "ns-1",
    storage_class: "sc",
    volume_mode: "Block",
    cmdline: ["vstorm", "--env", "A=<1>"],
    guest_env: { HDB_VU: "4", RESULT_SERVER_URL: "http://x" },
  };

  it("lists namespace, storage, cmdline and guest env for the VM's run, escaped", () => {
    const html = lib.payloadSummaryHtml({}, {}, run);
    assert.match(html, /<dt>Namespace<\/dt><dd class="mono">ns-1<\/dd>/);
    assert.match(html, /<dt>Storage<\/dt><dd class="mono">sc \/ Block<\/dd>/);
    assert.match(html, /<dt>vstorm cmdline<\/dt><dd[^>]*>vstorm --env A=&lt;1&gt;<\/dd>/);
    assert.match(html, /<dt>guest env<\/dt><dd[^>]*>RESULT_SERVER_URL=http:\/\/x\nHDB_VU=4<\/dd>/);
  });

  it("adds nothing when no run settings were recorded", () => {
    for (const empty of [null, undefined, {}, { cmdline: [], guest_env: {} }]) {
      assert.equal(lib.vstormRunHtml(empty), "");
    }
    assert.doesNotMatch(lib.payloadSummaryHtml({}, {}, null), /vstorm cmdline|Namespace|guest env/);
  });
});

describe("vmIdentityHtml / vmJobsRowsHtml", () => {
  it("lists the VM's sizing and OS, escaped, skipping unknown fields", () => {
    const html = lib.vmIdentityHtml({ hostname: "h<1>", cpu_count: 4, mem_total_kb: 8388608 });
    assert.match(html, /<dt>Hostname<\/dt><dd class="mono">h&lt;1&gt;<\/dd>/);
    assert.match(html, /<dt>vCPUs<\/dt><dd class="mono">4<\/dd>/);
    assert.match(html, /<dt>Memory<\/dt><dd class="mono">8.0 GiB<\/dd>/);
    assert.doesNotMatch(html, /OS|Kernel/);
    assert.equal(lib.vmIdentityHtml(null), "");
  });

  it("renders one row per job linking to its payload", () => {
    const html = lib.vmJobsRowsHtml("b 1", [
      { result_id: "r1", workload_kind: "hammerdb", status: "ok", rc: 0, duration_s: 30, tpm: 100, nopm: 40 },
      { result_id: "r2", record_type: "error", status: "hammerdb_error", rc: 1 },
    ]);
    assert.equal((html.match(/<tr /g) || []).length, 2);
    assert.match(html, /data-href="#\/runs\/b%201\/payload\/r1"/);
    assert.match(html, /<td>30s<\/td>/);
    assert.match(html, /hammerdb_error/);
    assert.equal(lib.vmJobsRowsHtml("b", []), "");
  });
});

describe("vmDetailsHtml", () => {
  const identity = { hostname: "h1", cpu_count: 4, os_release: "RHEL" };
  const run = { namespace: "ns", cmdline: ["vstorm", "--vms=2"], guest_env: { A: "1" } };

  it("puts the vstorm cmdline right after the hostname", () => {
    const labels = [...lib.vmDetailsHtml(identity, run).matchAll(/<dt>([^<]+)<\/dt>/g)].map((m) => m[1]);
    assert.deepEqual(labels, ["Hostname", "vstorm cmdline", "vCPUs", "OS", "Namespace", "guest env"]);
  });

  it("still shows the cmdline first when there is no hostname, and works without a run", () => {
    const labels = [...lib.vmDetailsHtml({ cpu_count: 2 }, run).matchAll(/<dt>([^<]+)<\/dt>/g)].map((m) => m[1]);
    assert.deepEqual(labels.slice(0, 2), ["vstorm cmdline", "vCPUs"]);
    assert.match(lib.vmDetailsHtml(identity, null), /<dt>Hostname<\/dt>/);
    assert.equal(lib.vmDetailsHtml(null, null), "");
  });
});

describe("formatGuestEnv", () => {
  it("puts known knobs first, sorts the rest, skips blanks", () => {
    assert.equal(lib.formatGuestEnv({ B: "2", A: "1", FIO_BS: "4k", E: "" }), "FIO_BS=4k\nA=1\nB=2");
    assert.equal(lib.formatGuestEnv({}), "—");
    assert.equal(lib.formatGuestEnv(null), "—");
  });
});

describe("vmsTheadHtml / vmsColumnCount", () => {
  it("includes only the headers for enabled columns, after the 8 fixed ones", () => {
    const cols = { iops: false, bw: false, tpm: true, nopm: true,
 p95: false,
 p99: false, error: false };
    const html = lib.vmsTheadHtml(cols);
    assert.doesNotMatch(html, /<th>rc<\/th>/);
    assert.match(html, /<th>TPM<\/th>/);
    assert.match(html, /<th>NOPM<\/th>/);
    assert.doesNotMatch(html, /IOPS avg/);
    assert.doesNotMatch(html, /BW avg/);
    assert.doesNotMatch(html, /Error/);
    assert.equal(lib.vmsColumnCount(cols), 10);
  });

  it("counts 8 when no optional columns are enabled", () => {
    const cols = { iops: false, bw: false, tpm: false, nopm: false,
 p95: false,
 p99: false, error: false };
    assert.equal(lib.vmsColumnCount(cols), 8);
  });
});

describe("vmRowHtml", () => {
  const cols = { iops: true, bw: true, tpm: true, nopm: true,
 p95: false,
 p99: false, error: false };
  const vm = {
    vm_name: "vm-1",
    latest_job_result_id: "r 1",
    latest_job_type: "fio",
    latest_job_status: "ok",
    latest_job_iops: 1111,
    latest_job_bw_bytes: 2222,
    latest_job_tpm: 3333,
    latest_job_nopm: 4444,
  };

  it("fills each metric cell from its own latest_job field, in column order", () => {
    const html = lib.vmRowHtml("b1", vm, cols);
    assert.match(
      html,
      /<td>1,111<\/td>\s*<td>2,222 B\/s<\/td>\s*<td>3,333<\/td>\s*<td>4,444<\/td>/
    );
    assert.doesNotMatch(html, />Details</);
    assert.doesNotMatch(lib.vmRowHtml("b1", { ...vm, latest_job_result_id: null }, cols), />Payload</);
    assert.match(html, /<a href="#\/runs\/b1\/payload\/r%201">Payload<\/a>/);
  });

  it("renders a select checkbox keyed by VM name, and a select-all header", () => {
    assert.match(lib.vmRowHtml("b1", vm, cols), /class="vm-check" data-vm="vm-1"/);
    assert.match(lib.vmsTheadHtml(cols), /id="vm-check-all"/);
  });

  it("links to the VM page before any job reports, but has no payload link", () => {
    const html = lib.vmRowHtml("b1", { vm_name: "vm-2" }, cols);
    assert.match(html, /class="clickable" data-href="#\/runs\/b1\/vms\/vm-2"/);
    assert.match(html, /<a href="#\/runs\/b1\/vms\/vm-2">vm-2<\/a>/);
    assert.doesNotMatch(html, /\/payload\/|>Payload</);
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
    assert.equal(w.running, 3);
    assert.equal(w.failed, 1);
    assert.equal(w.queued, 1);
    assert.equal(w.waiting, 2);
    assert.equal(w.stale, 1);
    // succeeded = checked_in - running - queued - error - stale = 8-3-1-1-1 = 2 (idle)
    assert.equal(w.succeeded, 2);
  });

  it("never returns a negative succeeded", () => {
    const w = lib.summarizeWorkload({
      vm_summary: { configured: 4, checked_in: 1, running: 3, error: 0 },
    });
    assert.equal(w.succeeded, 0);
  });

  it("handles a missing vm_summary", () => {
    const w = lib.summarizeWorkload({ total_vms: 5 });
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

describe("buildVmsCsv", () => {
  it("writes the table columns without Status or job times, with raw numbers", () => {
    const csv = lib.buildVmsCsv([
      {
        vm_name: "vm-1",
        latest_job_type: "hammerdb",
        latest_job_status: "ok",
        latest_job_started_at: 0,
        latest_job_stopped_at: 90,
        latest_job_duration_s: 90,
        latest_job_tpm: 45000,
        latest_job_nopm: 19000,
      },
      { vm_name: "vm-2" },
    ]);
    assert.equal(
      csv,
      "VM,Type,Duration (s),TPM,NOPM\n" +
        "vm-1,hammerdb,90,45000,19000\n" +
        "vm-2,,,,\n"
    );
  });

  it("adds a column per transaction and percentile, one row per VM", () => {
    const csv = lib.buildVmsCsv([
      {
        vm_name: "vm-1",
        latest_job_neword_p50_ms: 1.224,
        latest_job_neword_p95_ms: 2.34,
        latest_job_neword_p99_ms: 4.797,
      },
      { vm_name: "vm-2", latest_job_payment_p99_ms: 4.614 },
      { vm_name: "vm-3" },
    ]);
    assert.equal(
      csv,
      "VM,Type,Duration (s),NEWORD p50 (ms),NEWORD p95 (ms),NEWORD p99 (ms),PAYMENT p99 (ms)\n" +
        "vm-1,,,1.224,2.34,4.797,\n" +
        "vm-2,,,,,,4.614\n" +
        "vm-3,,,,,,\n"
    );
  });

  it("quotes commas and disarms formula-like error text", () => {
    const csv = lib.buildVmsCsv([{ vm_name: "vm-1", latest_job_error_message: "=1+1,x" }]);
    assert.match(csv, /,Error\n/);
    assert.match(csv, /,"'=1\+1,x"\n/);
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

describe("HammerDB latency", () => {
  const item = {
    vm_name: "vm-1",
    latest_job_type: "hammerdb",
    latest_job_neword_p95_ms: 1234.56,
  };

  it("shows New Order latency only when present, unabbreviated", () => {
    const cols = lib.vmsJobColumns([item]);
    assert.equal(cols.p95, true);
    assert.equal(cols.p99, false);
    assert.match(lib.vmsTheadHtml(cols), /NewOrder p95 \(ms\)/);
    assert.doesNotMatch(lib.vmsTheadHtml(cols), /NewOrder p99/);
    assert.match(lib.vmRowHtml("b1", item, cols), /<td>1234\.6<\/td>/);
    assert.equal(lib.fmtMs(null), "—");
  });
});

describe("deleteVmsConfirmText", () => {
  it("lists a few names", () => {
    assert.equal(
      lib.deleteVmsConfirmText(["a", "b"]),
      "Delete 2 VMs (a, b) and all their stored results?"
    );
    assert.match(lib.deleteVmsConfirmText(["a"]), /Delete 1 VM \(a\)/);
  });

  it("caps long lists", () => {
    const names = Array.from({ length: 200 }, (_, i) => `vm${i}`);
    const text = lib.deleteVmsConfirmText(names);
    assert.ok(text.includes("vm4, ... and 195 more"));
    assert.ok(!text.includes("vm5,"));
  });
});

describe("deleteVmsSequentially", () => {
  it("continues past failures and treats 404 as deleted", async () => {
    const calls = [];
    const res = await lib.deleteVmsSequentially(["a", "b", "c", "d"], async (n) => {
      calls.push(n);
      if (n === "b") throw Object.assign(new Error("not found"), { status: 404 });
      if (n === "c") throw new Error("boom");
    });
    assert.deepEqual(calls, ["a", "b", "c", "d"]);
    assert.deepEqual(res.deleted, ["a", "b", "d"]);
    assert.deepEqual(res.failed, [{ name: "c", message: "boom" }]);
  });

  it("handles an empty list", async () => {
    assert.deepEqual(await lib.deleteVmsSequentially([], async () => {}), {
      deleted: [],
      failed: [],
    });
  });
});

describe("deleteVmsFailureText", () => {
  it("reports every failed VM", () => {
    const text = lib.deleteVmsFailureText([
      { name: "a", message: "x" },
      { name: "b", message: "y" },
    ]);
    assert.equal(text, "Delete failed for 2 VMs:\na: x\nb: y");
  });
});

describe("toggleCheckCell", () => {
  const cell = (isCheckCell, box) => ({
    matches: () => isCheckCell,
    querySelector: () => box,
  });
  const fakeBox = () => ({ clicks: 0, click() { this.clicks += 1; } });

  it("clicks the checkbox when the cell itself was hit", () => {
    const box = fakeBox();
    lib.toggleCheckCell(cell(true, box));
    assert.equal(box.clicks, 1);
  });

  it("ignores other targets and cells without a checkbox", () => {
    const box = fakeBox();
    lib.toggleCheckCell(cell(false, box));
    lib.toggleCheckCell(cell(true, null));
    lib.toggleCheckCell(null);
    assert.equal(box.clicks, 0);
  });
});

describe("gatePanelHtml", () => {
  const gate = { total: 10, ready: 8, failed: 0, started: 0, running: 0, released: false };

  it("is empty for ungated batches", () => {
    assert.equal(lib.gatePanelHtml(null, 100), "");
  });

  it("shows readiness and a Start now button while waiting", () => {
    const html = lib.gatePanelHtml({ ...gate, first_ready_at: 40 }, 100);
    assert.match(html, /Waiting for VMs/);
    assert.match(html, /8\/10/);
    assert.match(html, /60s/);
    assert.match(html, /btn-gate-release/);
  });

  it("shows 0 ready without a button while every VM is still in setup", () => {
    const html = lib.gatePanelHtml({ ...gate, ready: 0 }, 100);
    assert.match(html, /0\/10/);
    assert.doesNotMatch(html, /btn-gate-release/);
  });

  it("counts down after release, without the button", () => {
    const html = lib.gatePanelHtml({ ...gate, released: true, start_at: 123 }, 100);
    assert.match(html, /countdown-num">23<\/span> seconds to start/);
    assert.doesNotMatch(html, /btn-gate-release/);
  });

  it("shows start spread, elapsed time and unsynchronized VMs once started", () => {
    const html = lib.gatePanelHtml(
      { ...gate, released: true, start_at: 90, started: 10, running: 9,
        first_start_at: 90, spread_s: 2, unsynchronized: 1 },
      100,
    );
    assert.match(html, /Running/);
    assert.match(html, /10\/10/);
    assert.match(html, /2s/);
    assert.match(html, /Elapsed/);
    assert.match(html, /Unsynchronized/);
  });
});

describe("autoRefreshAction", () => {
  const act = (o) => lib.autoRefreshAction({ hidden: false, hasLive: true, ...o });

  it("updates the batch page in place, even with a checkbox focused", () => {
    assert.equal(act({ route: "run", focusTag: "INPUT", focusType: "checkbox" }), "live");
    assert.equal(act({ route: "run", hasLive: false }), "skip");
  });

  it("redraws list pages unless the user is typing", () => {
    assert.equal(act({ route: "runs" }), "render");
    assert.equal(act({ route: "vm", focusTag: "INPUT", focusType: "checkbox" }), "render");
    assert.equal(act({ route: "runs", focusTag: "INPUT", focusType: "text" }), "skip");
    assert.equal(act({ route: "runs", focusTag: "SELECT" }), "skip");
  });

  it("retries a batch page that failed to load", () => {
    assert.equal(act({ route: "run", hasLive: false, loadFailed: true }), "render");
    assert.equal(act({ route: "run", hasLive: false, loadFailed: true, hidden: true }), "skip");
  });

  it("leaves stored pages and hidden tabs alone", () => {
    for (const route of ["payload", "cycle", "timestamps", "batch-timestamps"]) {
      assert.equal(act({ route }), "skip");
    }
    assert.equal(act({ route: "runs", hidden: true }), "skip");
  });
});

describe("runStatsHtml and runWorkloadHtml", () => {
  it("shows the batch counts and workload totals", () => {
    const stats = lib.runStatsHtml({ started_at: 1784699425, total_vms: 4, dv_count: 0 });
    assert.match(stats, /2026-07-22T05:50:25Z/);
    assert.match(stats, /VMs<\/span><span class="stat-value">4</);
    assert.match(stats, /DVs<\/span><span class="stat-value">0</);
    const wl = lib.runWorkloadHtml({
      workload_kind: "fio",
      vm_summary: { configured: 4, checked_in: 3, error: 1 },
      latest_metrics: { iops: { sum: 1234 } },
    });
    assert.doesNotMatch(wl, /Type|fio/);
    assert.match(wl, /stat-value good">2</);
    assert.match(wl, /stat-value bad">1</);
    assert.match(wl, /1,234/);
  });

  it("dashes missing values and omits empty optional stats", () => {
    assert.match(lib.runStatsHtml({}), /Namespaces<\/span><span class="stat-value">—</);
    const wl = lib.runWorkloadHtml({});
    assert.match(wl, /Running<\/span><span class="stat-value">0</);
    assert.doesNotMatch(wl, /Queued|Stale|TPM|IOPS/);
  });

  it("escapes reported text", () => {
    assert.match(lib.runStatsHtml({ total_vms: "<b>" }), /&lt;b&gt;/);
  });
});

describe("gateForRun", () => {
  const syncStart = { total_vms: 3, batch_payload: { guest_env: { VSTORM_SYNC_START: "1" } } };

  it("prefers the collector's gate state", () => {
    const gate = { ready: 2 };
    assert.equal(lib.gateForRun({ ...syncStart, gate }, 10), gate);
  });

  it("starts at 0 ready for a gated batch and is null otherwise", () => {
    const idle = lib.gateForRun(syncStart, 10);
    assert.deepEqual([idle.total, idle.ready, idle.now], [3, 0, 10]);
    assert.equal(lib.gateForRun({}, 10), null);
  });
});

describe("checkboxSelector", () => {
  it("identifies table checkboxes, escaping their names", () => {
    assert.equal(lib.checkboxSelector({ id: "vm-check-all" }), "#vm-check-all");
    assert.equal(
      lib.checkboxSelector({ type: "checkbox", dataset: { batch: "abc123" } }),
      '.batch-check[data-batch="abc123"]',
    );
    assert.equal(
      lib.checkboxSelector({ type: "checkbox", dataset: { vm: 'a"b' } }),
      '.vm-check[data-vm="a\\"b"]',
    );
  });

  it("is null for anything else", () => {
    assert.equal(lib.checkboxSelector(null), null);
    assert.equal(lib.checkboxSelector({ id: "api-base", type: "text", dataset: {} }), null);
  });
});

// app.js run against a minimal DOM: elements exist per selector and hold what was set.
function loadApp(hash = "#/runs/b1") {
  const fs = require("node:fs");
  const vm = require("node:vm");
  const elements = new Map();
  const intervals = [];
  const element = () => ({
    innerHTML: "", textContent: "", hidden: false, isConnected: true,
    style: {}, dataset: {},
    addEventListener() {}, setAttribute() {}, closest() { return this.wrap; },
    querySelectorAll: () => [], wrap: { style: {} },
  });
  const $ = (sel) => {
    if (!elements.has(sel)) elements.set(sel, element());
    return elements.get(sel);
  };
  const context = vm.createContext({
    WorkloadDashboardLib: { ...lib, parseRoute: () => lib.parseRoute(hash) },
    URLSearchParams,
    document: { querySelector: $, querySelectorAll: () => [], addEventListener() {} },
    window: { addEventListener() {} },
    localStorage: { getItem: () => null, setItem() {} },
    location: { hash },
    setInterval: (fn) => intervals.push(fn),
    clearInterval() {},
  });
  const source = path.join(__dirname, "..", "webui", "app.js");
  vm.runInContext(fs.readFileSync(source, "utf8"), context);
  return { context, $, elements, intervals, state: vm.runInContext("state", context) };
}

const onePage = { items: [{ vm_name: "vm-1" }], total: 1, snapshot: 1 };

describe("app.js refresh lifecycle", () => {
  it("keeps the empty state when a quiet refresh fails", async () => {
    const { context, $ } = loadApp();
    let fail = false;
    context.api = async () => {
      if (fail) throw new Error("down");
      return { items: [], total: 0 };
    };
    const pager = await context.bindServerVmPager("b1");
    fail = true;
    await pager.refresh();
    assert.equal($("#vms-empty").style.display, "");
    assert.equal($("#vms-tbody").wrap.style.display, "none");
  });

  it("keeps the rows when a quiet refresh fails", async () => {
    const { context, $ } = loadApp();
    let fail = false;
    context.api = async () => {
      if (fail) throw new Error("down");
      return onePage;
    };
    const pager = await context.bindServerVmPager("b1");
    fail = true;
    await pager.refresh();
    assert.match($("#vms-tbody").innerHTML, /vm-1/);
  });

  it("returns focus to the redrawn VM checkbox", async () => {
    const { context, $ } = loadApp();
    context.api = async () => onePage;
    const pager = await context.bindServerVmPager("b1");
    context.document.activeElement = { type: "checkbox", dataset: { vm: "vm-1" }, isConnected: false };
    let focused = 0;
    $('.vm-check[data-vm="vm-1"]').focus = () => { focused += 1; };
    await pager.refresh();
    assert.ok(focused > 0);
  });

  it("binds the gate panel once, when a refresh first reports it", async () => {
    const { context, state, intervals, $ } = loadApp();
    let summary = {};
    context.api = async (url) => (url.includes("/vms?") ? onePage : summary);
    await context.renderRun($("#app"), "b1");
    assert.equal(intervals.length, 0);
    summary = { gate: { total: 1, ready: 0, failed: 0, started: 0, released: false, now: 1 } };
    await state.liveRefresh();
    await state.liveRefresh();
    assert.equal(intervals.length, 1);
    assert.match($("#gate-panel").innerHTML, /Waiting for VMs/);
  });

  it("ignores a render that finishes after its page is gone", async () => {
    const { context, state, elements, $ } = loadApp();
    let release;
    const slow = new Promise((resolve) => { release = resolve; });
    context.api = async (url) => (url.includes("/vms?") ? slow : {});
    const rendering = context.renderRun($("#app"), "b1");
    await new Promise(setImmediate);
    $("#run-stats").isConnected = false;
    elements.delete("#run-stats"); // the next batch page's element
    release(onePage);
    await rendering;
    assert.ok(!state.liveRefresh);
  });

  it("flags a failed load for retry and clears it on success", async () => {
    const { context, state, $ } = loadApp();
    context.api = async () => { throw new Error("down"); };
    await context.render();
    assert.equal(state.loadFailed, true);
    assert.match($("#app").innerHTML, /down/);
    context.api = async (url) => (url.includes("/vms?") ? onePage : {});
    await context.render();
    assert.equal(state.loadFailed, false);
    assert.equal(typeof state.liveRefresh, "function");
  });
});
