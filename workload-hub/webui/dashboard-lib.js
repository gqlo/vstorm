/* Pure helpers for the workload-hub dashboard (browser + Node tests). */

(function (root) {
  "use strict";

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtTs(ts) {
    // Always render as UTC ISO-8601 with Z (API stores unix UTC epoch seconds).
    if (ts == null) return "—";
    if (typeof ts === "string" && ts.trim()) {
      const s = ts.trim();
      const n = Number(s);
      if (Number.isFinite(n) && String(n) === s) {
        const d = new Date(n * 1000);
        if (!Number.isNaN(d.getTime())) return d.toISOString().replace(/\.\d{3}Z$/, "Z");
      }
      if (/[zZ]|[+-]\d{2}:?\d{2}$/.test(s)) {
        return s.endsWith("Z") || s.endsWith("z") ? s.replace(/z$/i, "Z") : s;
      }
      const d = new Date(s.includes("T") ? s + "Z" : s + "T00:00:00Z");
      if (!Number.isNaN(d.getTime())) return d.toISOString().replace(/\.\d{3}Z$/, "Z");
      return s;
    }
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return String(ts);
    return d.toISOString().replace(/\.\d{3}Z$/, "Z");
  }

  function displayTs(...vals) {
    for (const v of vals) {
      if (v == null || v === "") continue;
      if (typeof v === "string" && v.trim()) return v.trim();
      if (typeof v === "number" && Number.isFinite(v)) return fmtTs(v);
    }
    return "—";
  }

  function fmtNum(n, digits = 1) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    const x = Number(n);
    if (Math.abs(x) >= 1e9) return (x / 1e9).toFixed(digits) + "G";
    if (Math.abs(x) >= 1e6) return (x / 1e6).toFixed(digits) + "M";
    if (Math.abs(x) >= 1e3) return (x / 1e3).toFixed(digits) + "k";
    return x.toFixed(digits);
  }

  /** Exact integer with thousands separators (no k/M/G abbreviation), e.g. 18432 -> "18,432". */
  function fmtInt(n) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    return Math.round(Number(n)).toLocaleString("en-US");
  }

  /** Latency in milliseconds, one decimal, never abbreviated. */
  function fmtMs(ms) {
    if (ms == null || Number.isNaN(Number(ms))) return "—";
    return Number(ms).toFixed(1);
  }

  /** Exact bytes/s (no abbreviation or rounding) for tables where the full value matters. */
  function fmtBwExact(bps) {
    if (bps == null || Number.isNaN(Number(bps))) return "—";
    return Number(bps).toLocaleString("en-US", { maximumFractionDigits: 20 }) + " B/s";
  }

  function fmtBw(bps) {
    if (bps == null) return "—";
    return fmtNum(bps, 1) + " B/s";
  }

  /** Format MemTotal-style KiB as GiB (binary: / 1024^2). */
  function fmtMemGiB(memTotalKb, digits = 2) {
    if (memTotalKb == null || Number.isNaN(Number(memTotalKb))) return "—";
    const gib = Number(memTotalKb) / (1024 * 1024);
    if (!Number.isFinite(gib)) return "—";
    return gib.toFixed(digits) + " GiB";
  }

  /**
   * CPU/RAM and OS/kernel entries for the payload summary list; empty when the
   * payload reports none of them (e.g. the batch manifest).
   */
  function systemInfoHtml(payload) {
    const p = payload || {};
    const keys = ["cpu_count", "mem_total_kb", "os_release", "kernel_version"];
    if (keys.every((k) => p[k] == null || p[k] === "")) return "";
    const text = (v) => escapeHtml(v == null || v === "" ? "—" : v);
    return `<dt>CPU / RAM</dt><dd>${text(p.cpu_count)} / ${escapeHtml(fmtMemGiB(p.mem_total_kb))}</dd>
        <dt>OS / Kernel</dt><dd>${text(p.os_release)} / ${text(p.kernel_version)}</dd>`;
  }

  /**
   * Which optional Jobs-table metric columns have at least one value.
   * Used to hide empty rc / IOPS / BW / TPM / NOPM / Error columns.
   */
  function jobMetricColumns(records) {
    const list = records || [];
    let rc = false;
    let iops = false;
    let bw = false;
    let tpm = false;
    let nopm = false;
    let p95 = false;
    let p99 = false;
    let error = false;
    for (const c of list) {
      if (!c) continue;
      if (c.rc != null || c.fio_rc != null) rc = true;
      if (c.iops != null && Number.isFinite(Number(c.iops))) iops = true;
      if (c.bw_bytes != null && Number.isFinite(Number(c.bw_bytes))) bw = true;
      if (c.tpm != null && Number.isFinite(Number(c.tpm))) tpm = true;
      if (c.nopm != null && Number.isFinite(Number(c.nopm))) nopm = true;
      if (c.neword_p95_ms != null && Number.isFinite(Number(c.neword_p95_ms))) p95 = true;
      if (c.neword_p99_ms != null && Number.isFinite(Number(c.neword_p99_ms))) p99 = true;
      if (c.error_message) error = true;
    }
    return { rc, iops, bw, tpm, nopm, p95, p99, error };
  }

  /** Which optional latest-job columns (IOPS/BW/TPM/NOPM/Error) have data on this page. */
  function vmsJobColumns(items) {
    const { rc: _rc, ...cols } = jobMetricColumns(
      (items || []).map((v) => ({
        iops: v && v.latest_job_iops,
        bw_bytes: v && v.latest_job_bw_bytes,
        tpm: v && v.latest_job_tpm,
        nopm: v && v.latest_job_nopm,
        neword_p95_ms: v && v.latest_job_neword_p95_ms,
        neword_p99_ms: v && v.latest_job_neword_p99_ms,
        error_message: v && v.latest_job_error_message,
      }))
    );
    return cols;
  }

  /** Toggle the checkbox when the click hit the empty part of its table cell. */
  function toggleCheckCell(target) {
    if (!target || !target.matches || !target.matches(".col-check")) return;
    const box = target.querySelector('input[type="checkbox"]');
    if (box) box.click();
  }

  /** Header row for the run-detail VMs table, with optional columns per `cols`. */
  function vmsTheadHtml(cols) {
    return `<tr><th class="col-check"><input type="checkbox" id="vm-check-all" aria-label="Select all VMs" /></th><th>VM</th><th>Type</th><th>Status</th><th>job start</th><th>job stop</th><th>Duration</th>${
      cols.iops ? "<th>IOPS avg</th>" : ""
    }${cols.bw ? "<th>BW avg</th>" : ""}${cols.tpm ? "<th>TPM</th>" : ""}${
      cols.nopm ? "<th>NOPM</th>" : ""
    }${cols.p95 ? "<th>NewOrder p95 (ms)</th>" : ""}${
      cols.p99 ? "<th>NewOrder p99 (ms)</th>" : ""
    }${cols.error ? "<th>Error</th>" : ""}<th></th></tr>`;
  }

  /** One row of the run-detail VMs table, with the optional cells in `cols`. */
  function vmRowHtml(batchId, v, cols) {
    const rc = v.latest_job_rc;
    // The server's latest job includes error/event records and always names a
    // workload kind for them ("unknown" at least), so this covers setup errors.
    const hasJob = v.latest_job_type != null;
    const href = `#/runs/${encodeURIComponent(batchId)}/vms/${encodeURIComponent(v.vm_name)}`;
    // The VM page needs only the manifest (cluster/run settings), so it opens
    // before any job has reported.
    return `<tr class="clickable" data-href="${href}">
              <td class="col-check"><input type="checkbox" class="vm-check" data-vm="${escapeHtml(v.vm_name)}" aria-label="Select ${escapeHtml(v.vm_name)}" /></td>
              <td class="mono"><a href="${href}">${escapeHtml(v.vm_name)}</a></td>
              <td class="mono">${escapeHtml(v.latest_job_type || "—")}</td>
              <td>${
                v.ui_status === "running" || v.ui_status === "ready"
                  ? `<span class="badge warn">${v.ui_status}</span>`
                  : hasJob ? statusBadge(v.latest_job_status, rc) : "—"
              }</td>
              <td class="mono">${escapeHtml(fmtTs(v.latest_job_started_at))}</td>
              <td class="mono" title="${escapeHtml(fmtTs(v.latest_job_stopped_at))}">${escapeHtml(fmtRelativeTime(v.latest_job_stopped_at))}</td>
              <td>${escapeHtml(v.latest_job_duration_s != null ? v.latest_job_duration_s + "s" : "—")}</td>
              ${cols.iops ? `<td>${escapeHtml(fmtInt(v.latest_job_iops))}</td>` : ""}
              ${cols.bw ? `<td>${escapeHtml(fmtBwExact(v.latest_job_bw_bytes))}</td>` : ""}
              ${cols.tpm ? `<td>${escapeHtml(fmtInt(v.latest_job_tpm))}</td>` : ""}
              ${cols.nopm ? `<td>${escapeHtml(fmtInt(v.latest_job_nopm))}</td>` : ""}
              ${cols.p95 ? `<td>${escapeHtml(fmtMs(v.latest_job_neword_p95_ms))}</td>` : ""}
              ${cols.p99 ? `<td>${escapeHtml(fmtMs(v.latest_job_neword_p99_ms))}</td>` : ""}
              ${
                cols.error
                  ? `<td class="muted">${escapeHtml(v.latest_job_error_message || "—")}</td>`
                  : ""
              }
              <td>${
                v.latest_job_result_id
                  ? `<a href="#/runs/${encodeURIComponent(batchId)}/payload/${encodeURIComponent(v.latest_job_result_id)}">Payload</a>`
                  : "—"
              }</td>
            </tr>`;
  }

  /**
   * API path for one page of the run-detail VMs table, latest job stop first.
   * `snapshot` comes from the page 1 response and keeps later pages stable.
   */
  function vmsPagePath(batchId, { limit, offset, failedOnly, snapshot }) {
    return `/v1/batches/${encodeURIComponent(batchId)}/vms?limit=${limit}&offset=${offset}&sort=job_stop&order=desc${
      failedOnly ? "&failed_only=1" : ""
    }${snapshot != null ? `&snapshot=${encodeURIComponent(snapshot)}` : ""}`;
  }

  /** Launch-time guest env for display (FIO_* and related knobs first). */
  function formatGuestEnv(env) {
    if (!env || typeof env !== "object") return "—";
    const prefer = [
      "WORKLOAD_TYPE",
      "FIO_SIZE",
      "FIO_BS",
      "FIO_IODEPTH",
      "FIO_NUMJOBS",
      "FIO_DIRECT",
      "FIO_TIME_BASED",
      "FIO_RUNTIME",
      "FIO_DIRECTORY",
      "FIO_RW",
      "FIO_CUSTOM_OPTS",
      "WORKLOAD_RUN_MODE",
      "WORKLOAD_RUN_COUNT",
      "WORKLOAD_MAX_JOBS",
      "RESULT_SERVER_URL",
    ];
    const lines = [];
    const seen = new Set();
    for (const k of prefer) {
      if (env[k] == null || String(env[k]).trim() === "") continue;
      lines.push(`${k}=${env[k]}`);
      seen.add(k);
    }
    for (const k of Object.keys(env).sort()) {
      if (seen.has(k)) continue;
      if (env[k] == null || String(env[k]).trim() === "") continue;
      lines.push(`${k}=${env[k]}`);
    }
    return lines.length ? lines.join("\n") : "—";
  }

  /** `<dt>/<dd>` summary-list entries from [label, value, extraAttrs] rows. */
  function dlRowsHtml(rows) {
    return rows
      .map(([k, v, attr]) => `<dt>${k}</dt><dd class="mono"${attr || ""}>${escapeHtml(v)}</dd>`)
      .join("\n        ");
  }

  /** Rows for the settings of the vstorm run that created a VM; empty when none. */
  function vstormRunRows(run) {
    if (!run || typeof run !== "object") return [];
    const rows = [];
    if (run.namespace) rows.push(["Namespace", run.namespace, ""]);
    if (run.storage_class || run.volume_mode) {
      rows.push(["Storage", `${run.storage_class || "—"} / ${run.volume_mode || "—"}`, ""]);
    }
    if (Array.isArray(run.cmdline) && run.cmdline.length) {
      rows.push(["vstorm cmdline", run.cmdline.join(" "), ' style="white-space:pre-wrap"']);
    }
    if (run.guest_env && Object.keys(run.guest_env).length) {
      rows.push(["guest env", formatGuestEnv(run.guest_env), ' style="white-space:pre-wrap"']);
    }
    return rows;
  }

  /**
   * Settings of the vstorm run that created a VM (namespace, storage, cmdline,
   * guest env), as summary-list entries; empty when none were recorded.
   */
  function vstormRunHtml(run) {
    return dlRowsHtml(vstormRunRows(run));
  }

  /** Rows for the VM's host, sizing and OS; empty when unknown. */
  function vmIdentityRows(identity) {
    const id = identity || {};
    const rows = [];
    if (id.hostname) rows.push(["Hostname", id.hostname]);
    if (id.cpu_count != null) rows.push(["vCPUs", String(id.cpu_count)]);
    if (id.mem_total_kb != null) {
      rows.push(["Memory", `${(Number(id.mem_total_kb) / 1048576).toFixed(1)} GiB`]);
    }
    if (id.os_release) rows.push(["OS", id.os_release]);
    if (id.kernel_version) rows.push(["Kernel", id.kernel_version]);
    return rows;
  }

  /** Identity entries (host, sizing, OS) of the VM detail page; empty when unknown. */
  function vmIdentityHtml(identity) {
    return dlRowsHtml(vmIdentityRows(identity));
  }

  /**
   * The VM detail page's summary list: identity first, with the vstorm cmdline
   * straight after the hostname, then the rest of the run's settings.
   */
  function vmDetailsHtml(identity, run) {
    const rows = vmIdentityRows(identity);
    const runRows = vstormRunRows(run);
    const cmd = runRows.find((r) => r[0] === "vstorm cmdline");
    const rest = runRows.filter((r) => r !== cmd);
    if (cmd) rows.splice(rows.findIndex((r) => r[0] === "Hostname") + 1, 0, cmd);
    return dlRowsHtml([...rows, ...rest]);
  }

  /** Table rows of one VM's jobs (newest first), each linking to its payload. */
  function vmJobsRowsHtml(batchId, cycles) {
    return (cycles || [])
      .map((c) => {
        const href = `#/runs/${encodeURIComponent(batchId)}/payload/${encodeURIComponent(c.result_id)}`;
        const rc = c.rc ?? c.fio_rc;
        return `<tr class="clickable" data-href="${href}">
              <td class="mono">${escapeHtml(c.workload_kind || c.record_type || "—")}</td>
              <td>${statusBadge(c.status, rc)}</td>
              <td class="mono">${escapeHtml(fmtTs(c.started_at))}</td>
              <td class="mono">${escapeHtml(fmtTs(c.stopped_at))}</td>
              <td>${escapeHtml(c.duration_s != null ? c.duration_s + "s" : "—")}</td>
              <td>${escapeHtml(fmtInt(c.tpm))}</td>
              <td>${escapeHtml(fmtInt(c.nopm))}</td>
              <td><a href="${href}">Payload</a></td>
            </tr>`;
      })
      .join("");
  }

  /** Entries of the payload view's summary list. */
  function payloadSummaryHtml(payload, meta, vstormRun) {
    const rc = payload.rc ?? payload.hdb_rc ?? payload.fio_rc;
    const command = Array.isArray(payload.fio_command)
      ? payload.fio_command.join(" ")
      : (payload.cmdline || []).join?.(" ") || "—";
    return `${systemInfoHtml(payload)}
        <dt>job start</dt><dd class="mono">${escapeHtml(displayTs(payload.fio_start, payload.fio_start_unix, payload.hdb_start, payload.started_at))}</dd>
        <dt>job stop</dt><dd class="mono" title="${escapeHtml(displayTs(payload.fio_stop, payload.fio_stop_unix, payload.hdb_stop, payload.stopped_at))}">${escapeHtml(fmtRelativeTime(payload.fio_stop_unix ?? payload.stopped_at ?? meta.stopped_at))}</dd>
        <dt>Reported</dt><dd class="mono">${escapeHtml(displayTs(payload.reported_at, payload.reported_at_unix))}</dd>
        <dt>Command</dt><dd class="mono">${escapeHtml(command)}</dd>
        ${vstormRunHtml(vstormRun)}
        <dt>Exit / status</dt><dd>${escapeHtml(String(rc ?? "—"))} ${statusBadge(payload.status, rc)}</dd>
        ${payload.error_message ? `<dt>Error</dt><dd>${escapeHtml(payload.error_message)}</dd>` : ""}`;
  }

  /** Total column count for the run-detail VMs table (8 fixed + optional ones). */
  function vmsColumnCount(cols) {
    return 8 + Object.values(cols).filter(Boolean).length;
  }

  /** Summary-strip totals for the runs list: batch count, configured VMs, error records. */
  function summarizeBatchList(items) {
    const list = items || [];
    let batches = 0;
    let configured = 0;
    let error = 0;
    for (const b of list) {
      const s = (b && b.vm_summary) || {};
      batches += 1;
      configured += Number(s.configured || (b && b.total_vms) || 0);
      // error_count counts error/event records (e.g. a guest setup_error),
      // not just VMs in agent error state — the runs list flags those batches.
      error += Number((b && b.error_count) || 0);
    }
    return { batches, configured, error };
  }

  /**
   * Workload progress for a single batch summary, for the batch-detail
   * "Workload" panel. `succeeded` = checked-in VMs that finished cleanly
   * (idle); `failed` = VMs in agent error state. `stale` (agent stopped
   * reporting) is tracked separately rather than folded into succeeded, since
   * a stale VM may have crashed mid-workload.
   */
  function summarizeWorkload(b) {
    const vs = (b && b.vm_summary) || {};
    const num = (x) => Number(x) || 0;
    const configured = num(vs.configured != null ? vs.configured : b && b.total_vms);
    const running = num(vs.running);
    const failed = num(vs.error);
    const queued = num(vs.queued);
    const ready = num(vs.ready);
    const waiting = num(vs.waiting);
    const stale = num(vs.stale);
    const checkedIn = num(vs.checked_in);
    // checked_in = idle + running + queued + error + stale; subtracting the
    // non-idle states leaves the VMs that reported in and finished cleanly.
    const succeeded = Math.max(0, checkedIn - running - ready - queued - failed - stale);
    return {
      configured,
      running,
      succeeded,
      failed,
      queued,
      ready,
      waiting,
      stale,
      checkedIn,
      metrics: workloadMetricSums(b),
    };
  }

  /**
   * Workload-panel totals: sum of each VM's latest result metrics.
   * Reads only `latest_metrics` (`{metric: {sum, vms}}`) — no all-results avg fallback.
   */
  function workloadMetricSums(b) {
    const latest = (b && b.latest_metrics) || {};
    const pick = (name) => {
      const agg = latest[name];
      if (!agg || typeof agg !== "object") return null;
      if (agg.sum != null && Number.isFinite(Number(agg.sum))) return Number(agg.sum);
      return null;
    };
    const out = {};
    const tpm = pick("tpm");
    const nopm = pick("nopm");
    const iops = pick("iops");
    if (tpm != null) out.tpm = tpm;
    if (nopm != null) out.nopm = nopm;
    if (iops != null) out.iops = iops;
    return out;
  }

  /** Human "x min/hours/days ago" for a unix-seconds timestamp; `nowSec` for tests. */
  function fmtRelativeTime(ts, nowSec) {
    if (ts == null || ts === "") return "—";
    const t = Number(ts);
    if (!Number.isFinite(t)) return fmtTs(ts); // non-numeric (e.g. ISO) → absolute
    const now = nowSec != null ? Number(nowSec) : Date.now() / 1000;
    let diff = now - t;
    if (diff < 0) diff = 0; // clock skew / future stamp
    const MIN = 60;
    const HOUR = 3600;
    const DAY = 86400;
    if (diff < 45) return "just now";
    if (diff < 90) return "1 min ago";
    if (diff < 60 * MIN) return `${Math.round(diff / MIN)} min ago`;
    if (diff < 90 * MIN) return "1 hour ago";
    if (diff < 24 * HOUR) return `${Math.round(diff / HOUR)} hours ago`;
    if (diff < 48 * HOUR) return "1 day ago";
    if (diff < 30 * DAY) return `${Math.round(diff / DAY)} days ago`;
    const MONTH = 30 * DAY;
    const YEAR = 365 * DAY;
    if (diff < YEAR) {
      const m = Math.min(11, Math.max(1, Math.round(diff / MONTH)));
      return `${m} month${m === 1 ? "" : "s"} ago`;
    }
    const y = Math.max(1, Math.round(diff / YEAR));
    return `${y} year${y === 1 ? "" : "s"} ago`;
  }

  /** UTC YYYY-MM-DD for `days` days before `now` (default today); for date-range filters. */
  function utcDateDaysAgo(days, now) {
    const base =
      now instanceof Date ? now : now != null ? new Date(now) : new Date();
    const d = new Date(
      Date.UTC(base.getUTCFullYear(), base.getUTCMonth(), base.getUTCDate())
    );
    d.setUTCDate(d.getUTCDate() - Number(days || 0));
    return d.toISOString().slice(0, 10);
  }

  /** Parse location hash (or a hash string) into a route object. */
  function parseRoute(hash) {
    const raw =
      hash != null
        ? String(hash)
        : typeof location !== "undefined"
          ? location.hash || "#/runs"
          : "#/runs";
    const h = raw.replace(/^#/, "");
    const parts = h.split("/").filter(Boolean);
    if (parts[0] === "timestamps") return { name: "timestamps" };
    if (parts[0] !== "runs") return { name: "runs" };
    if (parts.length === 1) return { name: "runs" };
    const batchId = decodeURIComponent(parts[1]);
    if (parts.length === 2) return { name: "run", batchId };
    if (parts[2] === "timestamps") return { name: "batch-timestamps", batchId };
    if (parts[2] === "payload" && parts[3]) {
      return { name: "payload", batchId, resultId: decodeURIComponent(parts[3]) };
    }
    if (parts[2] === "vms" && parts[3]) {
      const vm = decodeURIComponent(parts[3]);
      if (parts[4] === "cycles" && parts[5] != null) {
        return { name: "cycle", batchId, vm, cycle: decodeURIComponent(parts[5]) };
      }
      return { name: "vm", batchId, vm };
    }
    return { name: "run", batchId };
  }

  /**
   * Start-gate panel body for the run page, or "" for ungated batches.
   * `now` is the collector's clock (unix seconds), advanced by the caller.
   */
  function gatePanelHtml(gate, now) {
    if (!gate) return "";
    const total = gate.total != null ? gate.total : "?";
    const stat = (label, value, cls) =>
      `<div class="stat"><span class="stat-label">${label}</span><span class="stat-value ${cls || ""}">${escapeHtml(String(value))}</span></div>`;
    const since = (t) => (t != null ? `${Math.max(0, now - t)}s` : "—");
    const stats = [];
    let button = "";
    let countdown = "";
    if (!gate.started && !gate.released) {
      stats.push(stat("State", "Waiting for VMs"));
      stats.push(stat("Ready", `${gate.ready}/${total}`));
      stats.push(stat("Failed", gate.failed, gate.failed ? "bad" : ""));
      stats.push(stat("Waiting for", since(gate.first_ready_at)));
      if (gate.ready) {
        button = '<button type="button" class="btn" id="btn-gate-release">Start now</button>';
      }
    } else if (gate.released && now < gate.start_at) {
      const left = gate.start_at - now;
      countdown = `<div class="countdown" role="timer"><span class="countdown-num">${escapeHtml(String(left))}</span> seconds to start</div>`;
      stats.push(stat("State", "Starting"));
      stats.push(stat("Ready", `${gate.ready}/${total}`));
    } else {
      stats.push(stat("State", gate.running ? "Running" : gate.started ? "Finished" : "Released"));
      stats.push(stat("Started", `${gate.started}/${total}`));
      stats.push(stat("First start", fmtTs(gate.first_start_at)));
      stats.push(stat("Start spread", gate.spread_s != null ? `${gate.spread_s}s` : "—"));
      if (gate.running) stats.push(stat("Elapsed", since(gate.first_start_at)));
    }
    if (gate.unsynchronized) {
      stats.push(stat("Unsynchronized", gate.unsynchronized, "bad"));
    }
    return `<div class="row" style="justify-content:space-between"><h3 style="margin-top:0">Synchronized start</h3>${button}</div>${countdown}<div class="stats">${stats.join("")}</div>`;
  }

  /**
   * What an auto-refresh tick does: "live" updates the page in place, "render"
   * redraws it, "skip" leaves it alone. Redrawing loses scroll position and
   * table paging, so only small or list pages are redrawn.
   */
  function autoRefreshAction({ route, hidden, hasLive, loadFailed, focusTag, focusType }) {
    if (hidden) return "skip";
    // A run page that failed to load is redrawn; one still loading is left to finish.
    if (route === "run") return hasLive ? "live" : loadFailed ? "render" : "skip";
    if (route !== "runs" && route !== "vm") return "skip";
    const typing =
      focusTag === "SELECT" ||
      focusTag === "TEXTAREA" ||
      (focusTag === "INPUT" && focusType !== "checkbox");
    return typing ? "skip" : "render";
  }

  function statusBadge(status, fioRc) {
    const st = status || (fioRc != null && Number(fioRc) !== 0 ? "fio_error" : "ok");
    if (!st || st === "ok") return '<span class="badge ok">ok</span>';
    if (st === "post_error") return `<span class="badge warn">${escapeHtml(st)}</span>`;
    return `<span class="badge err">${escapeHtml(st)}</span>`;
  }

  function createAnchorUnix(vm, batchDvCreatedAt, batchStartedAt) {
    if (vm && vm.dv_created_at_unix != null && Number.isFinite(Number(vm.dv_created_at_unix))) {
      return Number(vm.dv_created_at_unix);
    }
    if (batchDvCreatedAt != null && Number.isFinite(Number(batchDvCreatedAt))) {
      return Number(batchDvCreatedAt);
    }
    if (batchStartedAt != null && Number.isFinite(Number(batchStartedAt))) {
      return Number(batchStartedAt);
    }
    return null;
  }

  function bootDurationsSeconds(vms, batchStartedAt, batchDvCreatedAt) {
    const list = vms || [];
    const hasPerVmDv = list.some(
      (v) => v.dv_created_at_unix != null && Number.isFinite(Number(v.dv_created_at_unix))
    );
    const out = [];
    for (const v of list) {
      const boot = v.boot_timestamp_unix;
      if (boot == null) continue;
      let anchor = null;
      if (v.dv_created_at_unix != null && Number.isFinite(Number(v.dv_created_at_unix))) {
        anchor = Number(v.dv_created_at_unix);
      } else if (!hasPerVmDv) {
        anchor = createAnchorUnix(v, batchDvCreatedAt, batchStartedAt);
      }
      if (anchor == null) continue;
      const s = Number(boot) - Number(anchor);
      if (!Number.isFinite(s) || s < 0) continue;
      out.push({ vm_name: v.vm_name, seconds: s });
    }
    return out;
  }

  function fmtBootTimeSummary(vms, batchStartedAt, batchDvCreatedAt) {
    const samples = bootDurationsSeconds(vms, batchStartedAt, batchDvCreatedAt);
    if (!samples.length) return "Boot time —";
    const seconds = samples.map((s) => s.seconds);
    const min = Math.min(...seconds);
    const max = Math.max(...seconds);
    const avg = seconds.reduce((a, b) => a + b, 0) / seconds.length;
    const label =
      batchDvCreatedAt != null || (vms || []).some((v) => v.dv_created_at_unix != null)
        ? "DV→boot"
        : "Boot time";
    return `${label} avg ${Math.round(avg)}s · min ${Math.round(min)}s · max ${Math.round(max)}s`;
  }

  function csvEscape(val) {
    const s = val == null ? "" : String(val);
    if (/[",\n\r]/.test(s)) return `"${s.replace(/"/g, '""')}"`;
    return s;
  }

  /** CSV cell for guest-reported text: a leading =, +, - or @ must not run as a formula. */
  function csvText(val) {
    const s = val == null ? "" : String(val);
    return csvEscape(/^[=+\-@]/.test(s) ? "'" + s : s);
  }

  /** One CSV column per HammerDB transaction and percentile that any VM has. */
  function latencyCsvColumns(items) {
    const columns = [];
    for (const txn of ["neword", "payment", "delivery", "slev", "ostat"]) {
      for (const stat of ["p50", "p95", "p99"]) {
        const key = `latest_job_${txn}_${stat}_ms`;
        if ((items || []).some((v) => v && v[key] != null)) {
          columns.push([`${txn.toUpperCase()} ${stat} (ms)`, (v) => csvEscape(v[key])]);
        }
      }
    }
    return columns;
  }

  /**
   * The run-detail VMs table as CSV, without the Status, job start and job stop
   * columns. Numbers are raw; optional columns follow the table's, except that
   * latency covers every transaction.
   */
  function buildVmsCsv(items) {
    const cols = vmsJobColumns(items);
    const columns = [
      ["VM", (v) => csvText(v.vm_name)],
      ["Type", (v) => csvText(v.latest_job_type)],
      ["Duration (s)", (v) => csvEscape(v.latest_job_duration_s)],
      cols.iops && ["IOPS avg", (v) => csvEscape(v.latest_job_iops)],
      cols.bw && ["BW avg (B/s)", (v) => csvEscape(v.latest_job_bw_bytes)],
      cols.tpm && ["TPM", (v) => csvEscape(v.latest_job_tpm)],
      cols.nopm && ["NOPM", (v) => csvEscape(v.latest_job_nopm)],
      ...latencyCsvColumns(items),
      cols.error && ["Error", (v) => csvText(v.latest_job_error_message)],
    ].filter(Boolean);
    const rows = [columns.map(([name]) => name)].concat(
      (items || []).map((v) => columns.map(([, cell]) => cell(v)))
    );
    return rows.map((r) => r.join(",")).join("\n") + "\n";
  }

  /** End − start in whole seconds; empty string if either side is missing. */
  function durationSeconds(endUnix, startUnix) {
    if (endUnix == null || startUnix == null) return "";
    const end = Number(endUnix);
    const start = Number(startUnix);
    if (!Number.isFinite(end) || !Number.isFinite(start)) return "";
    return String(Math.round(end - start));
  }

  const CSV_DURATION_HEADERS = [
    "base_dv_creation_s",
    "snapshot_creation_s",
    "dv_creation_s",
    "data_dv_creation_s",
    "vm_ready_s",
    "vm_provision_s",
  ];

  function timingDurationCells({
    baseDvCreated,
    baseDvBound,
    snapshotCreated,
    snapshotReady,
    dvCreated,
    pvcBound,
    dataDvCreated,
    dataPvcBound,
    boot,
  }) {
    return [
      durationSeconds(baseDvBound, baseDvCreated),
      durationSeconds(snapshotReady, snapshotCreated),
      durationSeconds(pvcBound, dvCreated),
      durationSeconds(dataPvcBound, dataDvCreated),
      durationSeconds(boot, dvCreated),
      durationSeconds(boot, pvcBound),
    ];
  }

  function buildBootTimesCsv(batchId, vms, batchStartedAt, batchDvCreatedAt) {
    const header = [
      "batch_id",
      "vm_name",
      "namespace",
      ...CSV_DURATION_HEADERS,
      "batch_started_at_utc",
      "base_dv_created_at_utc",
      "base_dv_ready_at_utc",
      "base_dv_bound_at_utc",
      "snapshot_created_at_utc",
      "snapshot_ready_at_utc",
      "dv_created_at_utc",
      "dv_ready_at_utc",
      "pvc_created_at_utc",
      "pvc_bound_at_utc",
      "data_dv_created_at_utc",
      "data_dv_ready_at_utc",
      "data_pvc_created_at_utc",
      "data_pvc_bound_at_utc",
      "ssh_ready_at_utc",
      "boot_timestamp_utc",
    ];
    const startedIso = fmtTs(batchStartedAt);
    const rows = [header.join(",")];
    for (const v of vms || []) {
      const boot = v.boot_timestamp_unix;
      const baseDv = v.base_dv_created_at_unix;
      const baseDvReady = v.base_dv_ready_at_unix;
      const baseDvBound = v.base_dv_bound_at_unix;
      const snap = v.snapshot_created_at_unix;
      const snapReady = v.snapshot_ready_at_unix;
      const dv = v.dv_created_at_unix;
      const dvReady = v.dv_ready_at_unix;
      const pvc = v.pvc_created_at_unix;
      const pvcBound = v.pvc_bound_at_unix;
      const dataDv = v.data_dv_created_at_unix;
      const dataDvReady = v.data_dv_ready_at_unix;
      const dataPvc = v.data_pvc_created_at_unix;
      const dataPvcBound = v.data_pvc_bound_at_unix;
      const sshReady = v.ssh_ready_at_unix;
      rows.push(
        [
          csvEscape(batchId),
          csvEscape(v.vm_name),
          csvEscape(v.namespace || ""),
          ...timingDurationCells({
            baseDvCreated: baseDv,
            baseDvBound,
            snapshotCreated: snap,
            snapshotReady: snapReady,
            dvCreated: dv,
            pvcBound,
            dataDvCreated: dataDv,
            dataPvcBound,
            boot,
          }),
          csvEscape(startedIso === "—" ? "" : startedIso),
          csvEscape(baseDv != null ? fmtTs(baseDv) : ""),
          csvEscape(baseDvReady != null ? fmtTs(baseDvReady) : ""),
          csvEscape(baseDvBound != null ? fmtTs(baseDvBound) : ""),
          csvEscape(snap != null ? fmtTs(snap) : ""),
          csvEscape(snapReady != null ? fmtTs(snapReady) : ""),
          csvEscape(dv != null ? fmtTs(dv) : ""),
          csvEscape(dvReady != null ? fmtTs(dvReady) : ""),
          csvEscape(pvc != null ? fmtTs(pvc) : ""),
          csvEscape(pvcBound != null ? fmtTs(pvcBound) : ""),
          csvEscape(dataDv != null ? fmtTs(dataDv) : ""),
          csvEscape(dataDvReady != null ? fmtTs(dataDvReady) : ""),
          csvEscape(dataPvc != null ? fmtTs(dataPvc) : ""),
          csvEscape(dataPvcBound != null ? fmtTs(dataPvcBound) : ""),
          csvEscape(sshReady != null ? fmtTs(sshReady) : ""),
          csvEscape(boot != null ? fmtTs(boot) : ""),
        ].join(",")
      );
    }
    return rows.join("\n") + "\n";
  }

  function buildCrossBatchTimestampsCsv(items) {
    const header = [
      "batch_id",
      "basename",
      "cloudinit",
      "vm_name",
      "namespace",
      ...CSV_DURATION_HEADERS,
      "batch_started_at_utc",
      "base_dv_created_at_utc",
      "base_dv_ready_at_utc",
      "base_dv_bound_at_utc",
      "snapshot_created_at_utc",
      "snapshot_ready_at_utc",
      "dv_created_at_utc",
      "dv_ready_at_utc",
      "pvc_created_at_utc",
      "pvc_bound_at_utc",
      "data_dv_created_at_utc",
      "data_dv_ready_at_utc",
      "data_pvc_created_at_utc",
      "data_pvc_bound_at_utc",
      "ssh_ready_at_utc",
      "boot_timestamp_utc",
    ];
    const rows = [header.join(",")];
    for (const it of items || []) {
      rows.push(
        [
          csvEscape(it.batch_id),
          csvEscape(it.basename || ""),
          csvEscape(it.cloudinit || ""),
          csvEscape(it.vm_name || ""),
          csvEscape(it.namespace || ""),
          ...timingDurationCells({
            baseDvCreated: it.base_dv_created_at,
            baseDvBound: it.base_dv_bound_at,
            snapshotCreated: it.snapshot_created_at,
            snapshotReady: it.snapshot_ready_at,
            dvCreated: it.dv_created_at,
            pvcBound: it.pvc_bound_at,
            dataDvCreated: it.data_dv_created_at,
            dataPvcBound: it.data_pvc_bound_at,
            boot: it.boot_timestamp,
          }),
          csvEscape(it.batch_started_at != null ? fmtTs(it.batch_started_at) : ""),
          csvEscape(it.base_dv_created_at != null ? fmtTs(it.base_dv_created_at) : ""),
          csvEscape(it.base_dv_ready_at != null ? fmtTs(it.base_dv_ready_at) : ""),
          csvEscape(it.base_dv_bound_at != null ? fmtTs(it.base_dv_bound_at) : ""),
          csvEscape(it.snapshot_created_at != null ? fmtTs(it.snapshot_created_at) : ""),
          csvEscape(it.snapshot_ready_at != null ? fmtTs(it.snapshot_ready_at) : ""),
          csvEscape(it.dv_created_at != null ? fmtTs(it.dv_created_at) : ""),
          csvEscape(it.dv_ready_at != null ? fmtTs(it.dv_ready_at) : ""),
          csvEscape(it.pvc_created_at != null ? fmtTs(it.pvc_created_at) : ""),
          csvEscape(it.pvc_bound_at != null ? fmtTs(it.pvc_bound_at) : ""),
          csvEscape(it.data_dv_created_at != null ? fmtTs(it.data_dv_created_at) : ""),
          csvEscape(it.data_dv_ready_at != null ? fmtTs(it.data_dv_ready_at) : ""),
          csvEscape(it.data_pvc_created_at != null ? fmtTs(it.data_pvc_created_at) : ""),
          csvEscape(it.data_pvc_bound_at != null ? fmtTs(it.data_pvc_bound_at) : ""),
          csvEscape(it.ssh_ready_at != null ? fmtTs(it.ssh_ready_at) : ""),
          csvEscape(it.boot_timestamp != null ? fmtTs(it.boot_timestamp) : ""),
        ].join(",")
      );
    }
    return rows.join("\n") + "\n";
  }

  /** Default rows per page for dashboard tables. */
  const DEFAULT_PAGE_SIZE = 100;

  function pagerMeta(total, page, pageSize) {
    const size = Math.max(1, Math.floor(Number(pageSize) || DEFAULT_PAGE_SIZE));
    const n = Math.max(0, Math.floor(Number(total) || 0));
    const totalPages = Math.max(1, Math.ceil(n / size) || 1);
    let p = Math.floor(Number(page) || 1);
    if (!Number.isFinite(p) || p < 1) p = 1;
    if (p > totalPages) p = totalPages;
    const start = n === 0 ? 0 : (p - 1) * size;
    const end = Math.min(start + size, n);
    return { page: p, pageSize: size, total: n, totalPages, start, end };
  }

  // Confirm prompt for deleting VMs: names are capped so a select-all on a big
  // run does not produce an unreadable dialog.
  function deleteVmsConfirmText(names, maxShown) {
    const list = Array.isArray(names) ? names : [];
    const max = Math.max(1, Math.floor(Number(maxShown) || 5));
    const shown = list.slice(0, max).join(", ");
    const more = list.length > max ? `, ... and ${list.length - max} more` : "";
    const n = list.length;
    return `Delete ${n} VM${n === 1 ? "" : "s"} (${shown}${more}) and all their stored results?`;
  }

  // Delete names one by one without stopping at the first failure. A 404 means
  // the VM is already gone (another tab, a retry) and counts as deleted.
  async function deleteVmsSequentially(names, deleteFn) {
    const deleted = [];
    const failed = [];
    for (const name of names) {
      try {
        await deleteFn(name);
        deleted.push(name);
      } catch (err) {
        if (err && err.status === 404) deleted.push(name);
        else failed.push({ name, message: err && err.message ? err.message : String(err) });
      }
    }
    return { deleted, failed };
  }

  function deleteVmsFailureText(failed) {
    const list = Array.isArray(failed) ? failed : [];
    return (
      `Delete failed for ${list.length} VM${list.length === 1 ? "" : "s"}:\n` +
      list.map((f) => `${f.name}: ${f.message}`).join("\n")
    );
  }

  function slicePage(items, page, pageSize) {
    const list = items || [];
    const meta = pagerMeta(list.length, page, pageSize);
    return { meta, items: list.slice(meta.start, meta.end) };
  }

  function normalizeApiBase(raw) {
    let s = String(raw == null ? "" : raw).trim();
    if (!s) return "";
    s = s.replace(/\/+$/, "");
    if (!/^https?:\/\//i.test(s)) {
      s = "http://" + s;
    }
    return s;
  }

  /** Build an absolute or same-origin API URL from optional base + path. */
  function apiUrl(path, base) {
    const b = normalizeApiBase(base);
    const p = path.startsWith("/") ? path : "/" + path;
    return b ? b + p : p;
  }

  /** Default TTL for in-memory GET response cache (Option A). */
  const DEFAULT_API_CACHE_TTL_MS = 30_000;

  function apiCacheKey(apiBase, method, path) {
    const m = String(method || "GET").toUpperCase();
    const p = path.startsWith("/") ? path : "/" + path;
    return `${normalizeApiBase(apiBase)}|${m}|${p}`;
  }

  function cloneJson(value) {
    if (value == null) return value;
    return JSON.parse(JSON.stringify(value));
  }

  /** In-memory GET cache with TTL (fresh hit returns data; stale/miss returns null). */
  function createApiCache(options) {
    const ttlMs =
      options && options.ttlMs != null ? Number(options.ttlMs) : DEFAULT_API_CACHE_TTL_MS;
    const store = new Map();

    function get(apiBase, method, path, now) {
      const ts = now != null ? Number(now) : Date.now();
      const key = apiCacheKey(apiBase, method, path);
      const hit = store.get(key);
      if (!hit) return null;
      if (ts - hit.fetchedAt >= ttlMs) {
        store.delete(key);
        return null;
      }
      return cloneJson(hit.data);
    }

    function set(apiBase, method, path, data, now) {
      const key = apiCacheKey(apiBase, method, path);
      store.set(key, {
        data: cloneJson(data),
        fetchedAt: now != null ? Number(now) : Date.now(),
      });
    }

    function clear() {
      store.clear();
    }

    function invalidatePathPrefix(pathPrefix) {
      const needle = pathPrefix.startsWith("/") ? pathPrefix : "/" + pathPrefix;
      for (const key of store.keys()) {
        if (key.includes(needle)) store.delete(key);
      }
    }

    return {
      ttlMs,
      get,
      set,
      clear,
      invalidatePathPrefix,
      apiCacheKey,
    };
  }

  function runStatsHtml(b) {
    return `
          <div class="stat"><span class="stat-label">Batch started</span><span class="stat-value mono">${escapeHtml(fmtTs(b.started_at))}</span></div>
          <div class="stat"><span class="stat-label">VMs</span><span class="stat-value">${escapeHtml(String(b.total_vms ?? "—"))}</span></div>
          <div class="stat"><span class="stat-label">Namespaces</span><span class="stat-value">${escapeHtml(String(b.total_namespaces ?? "—"))}</span></div>
          <div class="stat"><span class="stat-label">DVs</span><span class="stat-value">${escapeHtml(String(b.dv_count ?? "—"))}</span></div>
          <div class="stat"><span class="stat-label">PVCs</span><span class="stat-value">${escapeHtml(String(b.pvc_count ?? "—"))}</span></div>`;
  }

  function runWorkloadHtml(b) {
    const wl = summarizeWorkload(b);
    return `
          <div class="stat"><span class="stat-label">Running</span><span class="stat-value">${escapeHtml(String(wl.running))}</span></div>
          <div class="stat"><span class="stat-label">Succeeded</span><span class="stat-value ${wl.succeeded ? "good" : ""}">${escapeHtml(String(wl.succeeded))}</span></div>
          <div class="stat"><span class="stat-label">Failed</span><span class="stat-value ${wl.failed ? "bad" : ""}">${escapeHtml(String(wl.failed))}</span></div>
          ${wl.queued ? `<div class="stat"><span class="stat-label">Queued</span><span class="stat-value">${escapeHtml(String(wl.queued))}</span></div>` : ""}
          ${wl.waiting ? `<div class="stat"><span class="stat-label">Waiting</span><span class="stat-value">${escapeHtml(String(wl.waiting))}</span></div>` : ""}
          ${wl.stale ? `<div class="stat"><span class="stat-label">Stale</span><span class="stat-value">${escapeHtml(String(wl.stale))}</span></div>` : ""}
          ${
            wl.metrics && wl.metrics.tpm != null
              ? `<div class="stat" title="Sum of TPM from each VM's latest job"><span class="stat-label">TPM (sum)</span><span class="stat-value">${escapeHtml(fmtInt(wl.metrics.tpm))}</span></div>`
              : ""
          }
          ${
            wl.metrics && wl.metrics.nopm != null
              ? `<div class="stat" title="Sum of NOPM from each VM's latest job"><span class="stat-label">NOPM (sum)</span><span class="stat-value">${escapeHtml(fmtInt(wl.metrics.nopm))}</span></div>`
              : ""
          }
          ${
            wl.metrics && wl.metrics.iops != null
              ? `<div class="stat" title="Sum of IOPS from each VM's latest job"><span class="stat-label">IOPS (sum)</span><span class="stat-value">${escapeHtml(fmtInt(wl.metrics.iops))}</span></div>`
              : ""
          }`;
  }

  /**
   * Gate state for the run page's start-gate panel, or null for ungated batches.
   * `nowSec` stands in for the collector clock until it reports a gate.
   */
  function gateForRun(b, nowSec) {
    if (b.gate) return b.gate;
    const env = (b.batch_payload || {}).guest_env || {};
    if (env.VSTORM_SYNC_START !== "1") return null;
    // Until a VM reports ready the collector has no gate state: show 0 ready.
    return { total: b.total_vms, ready: 0, failed: 0, started: 0, released: false, now: nowSec };
  }

  /** Selector finding a redrawn table checkbox again, or null for other elements. */
  function checkboxSelector(el) {
    if (!el) return null;
    if (["batch-check-all", "vm-check-all"].includes(el.id)) return `#${el.id}`;
    const quote = (v) => String(v).replace(/["\\]/g, "\\$&");
    for (const [key, cls] of [["batch", "batch-check"], ["vm", "vm-check"]]) {
      const value = el.dataset && el.dataset[key];
      if (value != null && el.type === "checkbox") return `.${cls}[data-${key}="${quote(value)}"]`;
    }
    return null;
  }

  const api = {
    escapeHtml,
    runStatsHtml,
    runWorkloadHtml,
    gateForRun,
    checkboxSelector,
    fmtTs,
    displayTs,
    fmtNum,
    fmtBw,
    fmtMemGiB,
    systemInfoHtml,
    fmtInt,
    fmtBwExact,
    fmtMs,
    jobMetricColumns,
    vmsJobColumns,
    vmsTheadHtml,
    vmRowHtml,
    vmsPagePath,
    payloadSummaryHtml,
    formatGuestEnv,
    vmIdentityHtml,
    vmDetailsHtml,
    vmJobsRowsHtml,
    vstormRunHtml,
    vmsColumnCount,
    toggleCheckCell,
    summarizeBatchList,
    summarizeWorkload,
    workloadMetricSums,
    fmtRelativeTime,
    utcDateDaysAgo,
    buildVmsCsv,
    parseRoute,
    statusBadge,
    gatePanelHtml,
    autoRefreshAction,
    createAnchorUnix,
    bootDurationsSeconds,
    fmtBootTimeSummary,
    csvEscape,
    durationSeconds,
    buildBootTimesCsv,
    buildCrossBatchTimestampsCsv,
    DEFAULT_PAGE_SIZE,
    pagerMeta,
    slicePage,
    deleteVmsConfirmText,
    deleteVmsSequentially,
    deleteVmsFailureText,
    normalizeApiBase,
    apiUrl,
    DEFAULT_API_CACHE_TTL_MS,
    apiCacheKey,
    createApiCache,
  };

  root.WorkloadDashboardLib = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
