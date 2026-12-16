#!/bin/bash
# One-shot HammerDB TPROC-C workload: init the DB, build the schema once, run the
# timed benchmark, then emit a structured JSON result and (optionally) POST it.
# Optional RESULT_SERVER_URL: POST one result JSON when the run finishes.
# Override via env: HDB_DB, HDB_WAREHOUSES, HDB_VU, HDB_RAMPUP, HDB_DURATION.
# HDB_DB selects the database: pg (default), mysql, maria, mssql. The guest
#   image must already contain that database server plus the client library
#   HammerDB's driver needs (libpq / libmysqlclient / MariaDB client / ODBC
#   Driver 18 for SQL Server).
# Result sync: RESULT_SERVER_URL, RESULT_SERVER_TOKEN, RESULT_RETRY, RESULT_TIMEOUT,
#   VSTORM_BATCH_ID, VSTORM_VM_NAME — see docs/workload-result-sync-and-dashboard.md
# Paths (defaults target a RHEL guest; tests override them): HDB_HOME, PGDATA,
#   MYSQL_DATADIR, MARIADB_DATADIR, HDB_MYSQL_CNF_DIR, HDB_BUILD_TCL, HDB_RUN_TCL,
#   HDB_BUILD_MARKER, HDB_BUILD_LOG, HDB_RESULT_TXT, HDB_RESULTS_DIR.
# Dedicated DB disk (optional): HDB_DATA_DISK runs the database on its own block
#   volume, so DB I/O is isolated from the root disk for storage benchmarking. It
#   defaults to VSTORM_DATA_DISK, which vstorm auto-injects as the data disk's stable
#   /dev/disk/by-id/virtio-<serial> path when --data-disk-size is set -- so you don't
#   hardcode a kernel device name. The disk is mounted at HDB_DATA_MOUNT and the
#   engine datadir stays a subdirectory of it -- so a filesystem that creates
#   lost+found at its root (ext4) doesn't make the data dir non-empty for init.
#   HDB_DATA_FSTYPE sets the filesystem (default xfs). With no data disk the
#   workload refuses to run (a root-disk DB pollutes storage results); set
#   HDB_ALLOW_ROOT_DISK=1 to opt into running on the root filesystem.
# PostgreSQL tuning (optional, HDB_DB=pg only; unset = engine default). Sizes
#   (N<kB|MB|GB|TB>): HDB_PG_SHARED_BUFFERS,
#   HDB_PG_EFFECTIVE_CACHE_SIZE, HDB_PG_WORK_MEM, HDB_PG_MAINTENANCE_WORK_MEM.
#   Counts: HDB_PG_MAX_CONNECTIONS, HDB_PG_AUTOVACUUM_MAX_WORKERS,
#   HDB_PG_MAX_WORKER_PROCESSES, HDB_PG_MAX_PARALLEL_WORKERS,
#   HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER, HDB_PG_MAX_PARALLEL_MAINTENANCE_WORKERS.
#   On/off: HDB_PG_JIT. Written to postgresql.auto.conf before the server starts
#   (see docs/hammerdb-tuning.md).
# SQL Server (HDB_DB=mssql only): HDB_MSSQL_ACCEPT_EULA (default Y: accepts
#   Microsoft's license terms), HDB_MSSQL_SA_PASSWORD (test default), HDB_MSSQL_PID (edition),
#   HDB_MSSQL_MEMORY_MB (server memory cap). Its data, logs and tempdb all live
#   under /var/opt/mssql, which is where a dedicated data disk is mounted.
# SQL Server tuning (optional; unset leaves the server's value). Whole numbers:
#   HDB_MSSQL_MAX_SERVER_MEMORY_MB, HDB_MSSQL_MIN_SERVER_MEMORY_MB,
#   HDB_MSSQL_MAXDOP, HDB_MSSQL_COST_THRESHOLD, HDB_MSSQL_MAX_WORKER_THREADS,
#   HDB_MSSQL_TEMPDB_FILES (see docs/hammerdb-tuning.md).

set -euo pipefail

export HDB_DB="${HDB_DB:-pg}"
case "$HDB_DB" in
    pg|mysql|maria|mssql) ;;
    *)
        echo "ERROR: unsupported HDB_DB=$HDB_DB (want pg|mysql|maria|mssql)" >&2
        exit 1
        ;;
esac

if [[ "$HDB_DB" != pg && -n "$(compgen -A variable HDB_PG_ || true)" ]]; then
    echo "WARNING: HDB_PG_* settings only apply to HDB_DB=pg; ignored for $HDB_DB" >&2
fi

if [[ "$HDB_DB" != mssql && -n "$(compgen -A variable HDB_MSSQL_ || true)" ]]; then
    echo "WARNING: HDB_MSSQL_* settings only apply to HDB_DB=mssql; ignored for $HDB_DB" >&2
fi

export HDB_WAREHOUSES="${HDB_WAREHOUSES:-4}"
export HDB_VU="${HDB_VU:-4}"
export HDB_RAMPUP="${HDB_RAMPUP:-2}"
export HDB_DURATION="${HDB_DURATION:-5}"
# Per-transaction latency via HammerDB's time profiler; HDB_TIMEPROFILE=false
# turns it off (e.g. to compare NOPM/TPM with unprofiled runs).
export HDB_TIMEPROFILE="${HDB_TIMEPROFILE:-true}"

# Overridable paths. Defaults match the pre-installed image layout; tests point
# these at temp dirs so the script runs end-to-end under mock binaries.
HDB_HOME="${HDB_HOME:-/opt/HammerDB}"
PGDATA="${PGDATA:-/var/lib/pgsql/data}"
MYSQL_DATADIR="${MYSQL_DATADIR:-/var/lib/mysql}"
MARIADB_DATADIR="${MARIADB_DATADIR:-/var/lib/mysql}"
HDB_MYSQL_CNF_DIR="${HDB_MYSQL_CNF_DIR:-/etc/my.cnf.d}"
MSSQL_DIR="${MSSQL_DIR:-/var/opt/mssql}"
HDB_MSSQL_CONF="${HDB_MSSQL_CONF:-/opt/mssql/bin/mssql-conf}"
HDB_MSSQL_TOOLS_DIR="${HDB_MSSQL_TOOLS_DIR:-/opt/mssql-tools18/bin}"
HDB_MSSQL_WAIT="${HDB_MSSQL_WAIT:-60}"
HDB_MEMINFO="${HDB_MEMINFO:-/proc/meminfo}"
if [[ "$HDB_DB" == mssql ]]; then
    # build.tcl / run.tcl read the password from the environment.
    export HDB_MSSQL_ACCEPT_EULA="${HDB_MSSQL_ACCEPT_EULA:-Y}"
    export HDB_MSSQL_SA_PASSWORD="${HDB_MSSQL_SA_PASSWORD:-Vstorm-Hdb-1}"
    export HDB_MSSQL_PID="${HDB_MSSQL_PID:-EnterpriseDeveloper}"
    # sqlcmd, plus bcp which HammerDB's schema build calls.
    PATH="$PATH:$HDB_MSSQL_TOOLS_DIR"
fi
HDB_BUILD_TCL="${HDB_BUILD_TCL:-/opt/cloudinit-hammerdb/build.tcl}"
HDB_RUN_TCL="${HDB_RUN_TCL:-/opt/cloudinit-hammerdb/run.tcl}"
BUILD_MARKER="${HDB_BUILD_MARKER:-/var/lib/vstorm-hammerdb-build.done}"
HDB_BUILD_LOG="${HDB_BUILD_LOG:-/root/hammerdb-build.log}"
HDB_RESULT_TXT="${HDB_RESULT_TXT:-/root/hammerdb-result.txt}"
HDB_RESULTS_DIR="${HDB_RESULTS_DIR:-/root/hammerdb-results}"
# Live pg_settings snapshot taken after the server starts (pg only).
PG_EFFECTIVE_FILE="${HDB_RESULTS_DIR}/pg-effective-settings.txt"
# The same for SQL Server's sys.configurations (mssql only).
MSSQL_EFFECTIVE_FILE="${HDB_RESULTS_DIR}/mssql-effective-settings.txt"

# Optional dedicated DB disk. Defaults to VSTORM_DATA_DISK (the by-id path vstorm
# injects for --data-disk-size); both empty leaves the engine on the root filesystem.
HDB_DATA_DISK="${HDB_DATA_DISK:-${VSTORM_DATA_DISK:-}}"
HDB_DATA_FSTYPE="${HDB_DATA_FSTYPE:-xfs}"

# Resolve the engine datadir + default mount. PostgreSQL keeps the RHEL default
# layout (mount parent /var/lib/pgsql, data in .../data). MySQL/MariaDB package
# datadirs are often the leaf itself (/var/lib/mysql), so a dedicated disk mounts
# at /var/lib/vstorm-dbdata and the engine uses a subdirectory (avoids mounting
# over /var/lib and keeps lost+found off the datadir).
case "$HDB_DB" in
    pg)
        DB_DATADIR="$PGDATA"
        DB_DATA_OWNER="postgres:postgres"
        : "${HDB_DATA_MOUNT:=$(dirname "$DB_DATADIR")}"
        ;;
    mysql)
        DB_DATADIR="$MYSQL_DATADIR"
        DB_DATA_OWNER="mysql:mysql"
        : "${HDB_DATA_MOUNT:=/var/lib/vstorm-dbdata}"
        ;;
    maria)
        DB_DATADIR="$MARIADB_DATADIR"
        DB_DATA_OWNER="mysql:mysql"
        : "${HDB_DATA_MOUNT:=/var/lib/vstorm-dbdata}"
        ;;
    mssql)
        DB_DATADIR="$MSSQL_DIR/data"
        DB_DATA_OWNER="mssql:mssql"
        : "${HDB_DATA_MOUNT:=$MSSQL_DIR}"
        if [[ -n "$HDB_DATA_DISK" && "$HDB_DATA_MOUNT" != "$MSSQL_DIR" ]]; then
            echo "ERROR: HDB_DB=mssql keeps its data under $MSSQL_DIR; unset HDB_DATA_MOUNT" >&2
            exit 1
        fi
        ;;
esac
# When a data disk is in use for non-pg engines, relocate the datadir under the
# mount so we do not fight the package's root-disk files.
if [[ -n "$HDB_DATA_DISK" && ( "$HDB_DB" == mysql || "$HDB_DB" == maria ) ]]; then
    DB_DATADIR="$HDB_DATA_MOUNT/$HDB_DB"
    case "$HDB_DB" in
        mysql) MYSQL_DATADIR="$DB_DATADIR" ;;
        maria) MARIADB_DATADIR="$DB_DATADIR" ;;
    esac
fi

RESULT_RETRY="${RESULT_RETRY:-3}"
RESULT_TIMEOUT="${RESULT_TIMEOUT:-30}"
JOB_NAME="tproc-c"

mkdir -p "$HDB_RESULTS_DIR"

echo "Starting HammerDB TPROC-C: db=$HDB_DB warehouses=$HDB_WAREHOUSES vu=$HDB_VU"
if [[ -n "${RESULT_SERVER_URL:-}" ]]; then
    echo "RESULT_SERVER_URL=$RESULT_SERVER_URL (heartbeat at start; result POST after run)"
else
    echo "RESULT_SERVER_URL unset: run locally only (no POST)"
fi

# Boot timestamp is written by vstorm-boot-timestamp.service (/root/timestamp.txt).
# Only used to annotate result payloads (standalone fallback: create if missing).
SERVICE_START_UNIX=$(date -u +%s)
BOOT_TIMESTAMP_FILE="${RESULT_TIMESTAMP_FILE:-/root/timestamp.txt}"
if [[ ! -f "$BOOT_TIMESTAMP_FILE" ]]; then
    _ts_human=$(date -u -d "@$SERVICE_START_UNIX" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
        || date -u '+%Y-%m-%dT%H:%M:%SZ')
    if ! mkdir -p "$(dirname "$BOOT_TIMESTAMP_FILE")" 2>/dev/null \
        || ! printf '%s, %s\n' "$SERVICE_START_UNIX" "$_ts_human" > "$BOOT_TIMESTAMP_FILE"; then
        BOOT_TIMESTAMP_FILE="${HDB_RESULTS_DIR}/timestamp.txt"
        mkdir -p "$(dirname "$BOOT_TIMESTAMP_FILE")"
        printf '%s, %s\n' "$SERVICE_START_UNIX" "$_ts_human" > "$BOOT_TIMESTAMP_FILE"
    fi
fi
BOOT_TIMESTAMP_UNIX=""
while IFS=',' read -r _bu _bt || [[ -n "${_bu:-}" ]]; do
    _bu="${_bu//[[:space:]]/}"
    if [[ "$_bu" =~ ^[0-9]+$ ]]; then
        BOOT_TIMESTAMP_UNIX="$_bu"
        break
    fi
done < "$BOOT_TIMESTAMP_FILE"
[[ -n "$BOOT_TIMESTAMP_UNIX" ]] || BOOT_TIMESTAMP_UNIX="$SERVICE_START_UNIX"

# OS/kernel identity is written once at boot by vstorm-boot-timestamp.service
# (/root/vstorm-system-info.txt); annotate result payloads with it (standalone
# fallback: derive it here if missing).
SYSTEM_INFO_FILE="${RESULT_SYSTEM_INFO_FILE:-/root/vstorm-system-info.txt}"
if [[ ! -f "$SYSTEM_INFO_FILE" ]]; then
    _os_release=$(. /etc/os-release 2>/dev/null; printf '%s' "${PRETTY_NAME:-unknown}")
    _kernel_version=$(uname -r 2>/dev/null || echo unknown)
    if ! mkdir -p "$(dirname "$SYSTEM_INFO_FILE")" 2>/dev/null \
        || ! printf 'OS_RELEASE=%s\nKERNEL_VERSION=%s\n' "$_os_release" "$_kernel_version" > "$SYSTEM_INFO_FILE"; then
        SYSTEM_INFO_FILE="${HDB_RESULTS_DIR}/vstorm-system-info.txt"
        mkdir -p "$(dirname "$SYSTEM_INFO_FILE")"
        printf 'OS_RELEASE=%s\nKERNEL_VERSION=%s\n' "$_os_release" "$_kernel_version" > "$SYSTEM_INFO_FILE"
    fi
fi
OS_RELEASE=$(sed -n 's/^OS_RELEASE=//p' "$SYSTEM_INFO_FILE" | tail -1)
KERNEL_VERSION=$(sed -n 's/^KERNEL_VERSION=//p' "$SYSTEM_INFO_FILE" | tail -1)
[[ -n "$OS_RELEASE" ]] || OS_RELEASE=unknown
[[ -n "$KERNEL_VERSION" ]] || KERNEL_VERSION=$(uname -r 2>/dev/null || echo unknown)

# POST a payload file to the collector with retry. Mirrors workload/fio/fio_workload.sh.
_post_payload_file() {
    local file="$1" label="$2"
    local attempt=1 curl_err curl_body http_code
    local -a auth_args=()
    if [[ ! -s "$file" ]]; then
        echo "$label: missing or empty file $file"
        return 1
    fi
    [[ -n "${RESULT_SERVER_TOKEN:-}" ]] && auth_args+=(-H "Authorization: Bearer ${RESULT_SERVER_TOKEN}")
    while (( attempt <= RESULT_RETRY )); do
        curl_err=$(mktemp)
        curl_body=$(mktemp)
        http_code=$(curl -sS -X POST -H "Content-Type: application/json" \
            --data-binary @"$file" \
            --connect-timeout "$RESULT_TIMEOUT" \
            --max-time "$RESULT_TIMEOUT" \
            "${auth_args[@]}" \
            -o "$curl_body" -w '%{http_code}' \
            "$RESULT_SERVER_URL" 2>"$curl_err") || true
        if [[ "$http_code" =~ ^2[0-9][0-9]$ ]]; then
            rm -f "$curl_err" "$curl_body"
            echo "$label: posted to $RESULT_SERVER_URL"
            return 0
        fi
        echo "$label: POST failed attempt $attempt/$RESULT_RETRY: HTTP ${http_code:-000} curl=$(tr '\n' ' ' <"$curl_err") body=$(tr '\n' ' ' <"$curl_body" | head -c 500)"
        rm -f "$curl_err" "$curl_body"
        # No backoff after the final attempt -- it only delays the spool fallback.
        if (( attempt < RESULT_RETRY )); then
            sleep $((attempt < 4 ? attempt * 2 : 8))
        fi
        ((attempt++)) || true
    done
    return 1
}

post_agent_heartbeat() {
    local state="$1" job="${2:-}"
    [[ -n "${RESULT_SERVER_URL:-}" ]] || return 0
    command -v python3 &>/dev/null || return 0
    command -v curl &>/dev/null || return 0
    local vm_name hostname_s hb_file
    vm_name="${VSTORM_VM_NAME:-$(hostname -s 2>/dev/null || hostname || echo unknown)}"
    hostname_s=$(hostname -s 2>/dev/null || hostname || echo unknown)
    hb_file=$(mktemp)
    if ! HB_STATE="$state" HB_JOB="$job" python3 - "$hb_file" \
        "${VSTORM_BATCH_ID:-}" "$vm_name" "$hostname_s" <<'PY'
import json, os, sys
from datetime import datetime, timezone
out, batch_id, vm_name, hostname = sys.argv[1:5]
now = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
payload = {
    "schema_version": 1,
    "record_type": "heartbeat",
    "source": "guest",
    "workload_kind": "hammerdb",
    "status": os.environ.get("HB_STATE") or "idle",
    "agent_state": os.environ.get("HB_STATE") or "idle",
    "reported_at": now,
    "hostname": hostname,
    "batch_id": batch_id,
    "vm_name": vm_name,
}
if os.environ.get("HB_JOB"):
    payload["job_started_at"] = now
    payload["start_gate"] = os.environ.get("VSTORM_GATE_STATUS") or None
with open(out, "w", encoding="utf-8") as f:
    json.dump(payload, f)
    f.write("\n")
PY
    then
        rm -f "$hb_file"
        return 1
    fi
    if _post_payload_file "$hb_file" "Agent heartbeat ($state)"; then
        rm -f "$hb_file"
        return 0
    fi
    rm -f "$hb_file"
    return 1
}

# Build the canonical vstorm result payload and POST it (with pending spool).
report_result() {
    local run_rc="$1" started_at="$2" stopped_at="$3" hdb_json="$4" nopm="$5" tpm="$6"

    [[ -n "${RESULT_SERVER_URL:-}" ]] || return 0
    if ! command -v python3 &>/dev/null; then
        echo "Cannot build result payload (python3 missing)"
        return 0
    fi

    local payload_file="${HDB_RESULTS_DIR}/${JOB_NAME}-payload.json"
    local pending_dir="${HDB_RESULTS_DIR}/pending"
    mkdir -p "$pending_dir"

    local status="ok" error_message=""
    if [[ "$run_rc" -ne 0 ]]; then
        status="hammerdb_error"
        error_message="hammerdbcli exited with status ${run_rc}"
    fi
    if [[ -z "$nopm" || -z "$tpm" ]]; then
        [[ "$status" == "ok" ]] && status="missing_result"
        error_message="${error_message:+$error_message; }NOPM/TPM not found in run output"
    fi
    if [[ -n "$hdb_json" && ! -s "$hdb_json" ]]; then
        error_message="${error_message:+$error_message; }HammerDB JSON report missing or empty: ${hdb_json}"
        hdb_json=""
    fi

    local vm_name hostname_s cpu_count mem_total_kb reported_at_unix
    vm_name="${VSTORM_VM_NAME:-$(hostname -s 2>/dev/null || hostname || echo unknown)}"
    hostname_s=$(hostname -s 2>/dev/null || hostname || echo unknown)
    cpu_count=$(nproc 2>/dev/null || echo 0)
    mem_total_kb=$(awk '/MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)
    reported_at_unix=$(date -u +%s)

    [[ -n "${VSTORM_BATCH_ID:-}" ]] || \
        echo "WARN: VSTORM_BATCH_ID unset; collector will reject result POSTs" >&2

    local mssql_vars="HDB_MSSQL_PID HDB_MSSQL_MEMORY_MB HDB_MSSQL_TEMPDB_FILES" tunable
    for tunable in "${MSSQL_TUNABLES[@]}"; do
        tunable="${tunable#*:}"
        mssql_vars+=" ${tunable%%:*}"
    done
    local pg_vars="" entry var
    for entry in "${PG_TUNABLES[@]}"; do
        var="${entry#*:}"
        pg_vars+="${pg_vars:+ }${var%%:*}"
    done
    if ! RESULT_STATUS="$status" RESULT_ERROR_MESSAGE="$error_message" HDB_PG_VARS="$pg_vars" \
    HDB_PG_EFFECTIVE_FILE="$PG_EFFECTIVE_FILE" \
    HDB_MSSQL_VARS="$mssql_vars" HDB_MSSQL_EFFECTIVE_FILE="$MSSQL_EFFECTIVE_FILE" \
    python3 - "${hdb_json:-}" "$payload_file" \
        "$reported_at_unix" "$started_at" "$stopped_at" \
        "$BOOT_TIMESTAMP_UNIX" "$SERVICE_START_UNIX" \
        "$hostname_s" "${VSTORM_BATCH_ID:-}" "$vm_name" \
        "$cpu_count" "$mem_total_kb" "$run_rc" \
        "$nopm" "$tpm" \
        "$HDB_DB" "$HDB_WAREHOUSES" "$HDB_VU" "$HDB_RAMPUP" "$HDB_DURATION" \
        "$JOB_NAME" "$OS_RELEASE" "$KERNEL_VERSION" <<'PY'
import json, os, sys
from datetime import datetime, timezone

def parse_unix(val, default=0):
    try:
        return int(str(val).strip() or default)
    except (TypeError, ValueError):
        return int(default)

def parse_int(val):
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None

def fmt_utc(unix):
    return datetime.fromtimestamp(int(unix), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

hdb_path, out_path = sys.argv[1], sys.argv[2]
reported_at_unix = parse_unix(sys.argv[3])
started_unix = parse_unix(sys.argv[4])
stopped_unix = parse_unix(sys.argv[5])
boot_unix = parse_unix(sys.argv[6])
service_start_unix = parse_unix(sys.argv[7])
hostname, batch_id, vm_name = sys.argv[8], sys.argv[9], sys.argv[10]
cpu_count, mem_total_kb, run_rc = map(parse_unix, sys.argv[11:14])
nopm, tpm = parse_int(sys.argv[14]), parse_int(sys.argv[15])
db, warehouses, vu, rampup, duration = sys.argv[16:21]
job_name = sys.argv[21]
os_release, kernel_version = sys.argv[22], sys.argv[23]
status = os.environ.get("RESULT_STATUS") or "ok"
error_message = os.environ.get("RESULT_ERROR_MESSAGE") or ""

hdb = None
# Skip 0-byte stubs (broken HammerDB `jobs save`); omit hammerdb_report rather
# than marking hammerdb_json_error when nopm/tpm are present.
if hdb_path and os.path.isfile(hdb_path) and os.path.getsize(hdb_path) > 0:
    try:
        with open(hdb_path, encoding="utf-8") as f:
            hdb = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        status = "hammerdb_json_error" if status == "ok" else status
        extra = f"failed to parse HammerDB JSON: {exc}"
        error_message = f"{error_message}; {extra}" if error_message else extra

payload = {
    "schema_version": 1,
    "start_gate": os.environ.get("VSTORM_GATE_STATUS") or None,
    "record_type": "result",
    "source": "guest",
    "workload_kind": "hammerdb",
    "status": status,
    "error_message": error_message or None,
    "hdb_start": fmt_utc(started_unix),
    "hdb_stop": fmt_utc(stopped_unix),
    "reported_at": fmt_utc(reported_at_unix),
    "boot_timestamp": fmt_utc(boot_unix) if boot_unix else None,
    "service_start": fmt_utc(service_start_unix) if service_start_unix else None,
    "hostname": hostname,
    "batch_id": batch_id,
    "vm_name": vm_name,
    "cycle": 1,
    "job_name": job_name,
    "cpu_count": cpu_count,
    "mem_total_kb": mem_total_kb,
    "os_release": os_release or None,
    "kernel_version": kernel_version or None,
    "hdb_rc": run_rc,
    "nopm": nopm,
    "tpm": tpm,
    "hammerdb_report": hdb,
    "workload": {
        "HDB_DB": db,
        "HDB_WAREHOUSES": warehouses,
        "HDB_VU": vu,
        "HDB_RAMPUP": rampup,
        "HDB_DURATION": duration,
    },
}
if db == "mssql":
    # Every setting is listed; null means unset (the server's value applied).
    for key in os.environ.get("HDB_MSSQL_VARS", "").split():
        payload["workload"][key] = os.environ.get(key) or None
    # Values in use, from sys.configurations: name|value per line.
    eff_path = os.environ.get("HDB_MSSQL_EFFECTIVE_FILE", "")
    if eff_path and os.path.isfile(eff_path):
        effective = {}
        with open(eff_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                name, sep, value = line.strip().partition("|")
                if sep and name:
                    effective[name] = value
        if effective:
            payload["mssql_effective"] = effective
# Record the PostgreSQL tuning the run used.
if db == "pg":
    # Every tunable is listed; null means unset (the engine default applied).
    for key in os.environ.get("HDB_PG_VARS", "").split():
        payload["workload"][key] = os.environ.get(key, "").strip() or None
    # What the server actually used (defaults included), from pg_settings:
    # name|setting|unit|source per line. Omitted when the query did not run.
    eff_path = os.environ.get("HDB_PG_EFFECTIVE_FILE", "")
    if eff_path and os.path.isfile(eff_path):
        effective = {}
        with open(eff_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("|")
                if len(parts) == 4 and parts[0]:
                    effective[parts[0]] = {
                        "value": parts[1],
                        "unit": parts[2] or None,
                        "source": parts[3],
                    }
        if effective:
            payload["pg_effective"] = effective
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(payload, f)
    f.write("\n")
PY
    then
        echo "ERROR: failed to build result payload JSON" >&2
        return 1
    fi
    if [[ ! -s "$payload_file" ]]; then
        echo "ERROR: result payload missing or empty: $payload_file" >&2
        return 1
    fi

    # Spool under a unique per-run name so one run cannot overwrite or discard
    # another run's pending result (the results dir persists across boots).
    local spool_file="${pending_dir}/${JOB_NAME}-${reported_at_unix}-$$.json"

    # Without curl we cannot POST, but the payload is already built -- spool it so
    # a later run (or manual collection) can still recover the result.
    if ! command -v curl &>/dev/null; then
        echo "curl missing; spooling result payload for later POST"
        cp -f "$payload_file" "$spool_file" 2>/dev/null || \
            echo "ERROR: failed to spool $payload_file into $pending_dir" >&2
        return 0
    fi

    local pending
    shopt -s nullglob
    for pending in "$pending_dir"/*.json; do
        if _post_payload_file "$pending" "Pending $(basename "$pending")"; then
            rm -f "$pending"
        else
            break
        fi
    done
    shopt -u nullglob

    if _post_payload_file "$payload_file" "Result ($status)"; then
        return 0
    fi

    if ! cp -f "$payload_file" "$spool_file"; then
        echo "ERROR: failed to spool $payload_file into $pending_dir" >&2
    fi
    echo "Collector unreachable; payload spooled under $pending_dir"
    return 0
}

# Put the engine datadir on a dedicated block disk (e.g. /dev/vdb from
# `vstorm --data-disk-size`) so DB I/O is isolated from the root disk when
# benchmarking storage. The disk is mounted at HDB_DATA_MOUNT and DB_DATADIR
# lives in a subdirectory of it, so a filesystem that seeds lost+found at its
# root (ext4) cannot make the data dir non-empty and break init. Formats ONLY
# when the disk has no filesystem, so a reboot re-mounts the existing DB instead
# of wiping it. No-op unless HDB_DATA_DISK is set. Every required step returns
# non-zero on failure -- the function runs under `if !` (errexit off), so the
# caller only aborts when we propagate failures explicitly.
prepare_data_disk() {
	local dev="$1"
	# lsblk fails for a missing/non-block path -- fail fast on misconfiguration
	# rather than mkfs'ing the wrong thing.
	if ! lsblk "$dev" &>/dev/null; then
		echo "HDB_DATA_DISK=$dev is not a usable block device; aborting" >&2
		return 1
	fi
	mkdir -p "$HDB_DATA_MOUNT" || return 1
	if mountpoint -q "$HDB_DATA_MOUNT"; then
		# Already mounted (e.g. a reboot): it must be our configured disk, else the
		# DB would silently run on the wrong volume. Compare *resolved* device nodes:
		# $dev is typically a by-id symlink (VSTORM_DATA_DISK=/dev/disk/by-id/virtio-*)
		# while findmnt reports the canonical kernel name (/dev/vdb), so canonicalize
		# both with readlink -f before comparing. Never format in this case.
		local src src_real dev_real
		src=$(findmnt -n -o SOURCE "$HDB_DATA_MOUNT" 2>/dev/null || true)
		src_real=$(readlink -f "$src" 2>/dev/null || printf '%s' "$src")
		dev_real=$(readlink -f "$dev" 2>/dev/null || printf '%s' "$dev")
		if [[ -n "$src_real" && "$src_real" == "$dev_real" ]]; then
			echo "$HDB_DATA_MOUNT already mounted from $dev; leaving it mounted"
		else
			echo "$HDB_DATA_MOUNT is mounted from '${src:-unknown}', not $dev; aborting" >&2
			return 1
		fi
	else
		# A disk mounted somewhere else belongs to another user of it; mounting it
		# twice would let two databases write into the same directories.
		local elsewhere
		elsewhere=$(findmnt -n -o TARGET -S "$(readlink -f "$dev" 2>/dev/null || printf '%s' "$dev")" 2>/dev/null || true)
		if [[ -n "$elsewhere" ]]; then
			echo "$dev is already mounted at ${elsewhere//$'\n'/, }; aborting" >&2
			return 1
		fi
		# Not mounted: format only a blank disk, then mount it.
		if blkid "$dev" &>/dev/null; then
			echo "Data disk $dev already has a filesystem; mounting without reformat"
		else
			echo "Formatting data disk $dev as $HDB_DATA_FSTYPE"
			"mkfs.$HDB_DATA_FSTYPE" "$dev" || return 1
		fi
		mount "$dev" "$HDB_DATA_MOUNT" || return 1
	fi
	# SQL Server's data directory has the same name as PostgreSQL's ("data"), so
	# a disk reused from a pg run would otherwise be taken over.
	if [[ "$HDB_DB" == mssql && -f "$DB_DATADIR/PG_VERSION" ]]; then
		echo "$DB_DATADIR on $dev holds a PostgreSQL database; use an empty disk" >&2
		umount "$HDB_DATA_MOUNT" || true
		return 1
	fi
	# Datadir is a subdirectory of the mounted disk (never the fs root).
	mkdir -p "$DB_DATADIR" || return 1
	chown "$DB_DATA_OWNER" "$HDB_DATA_MOUNT" "$DB_DATADIR" 2>/dev/null || true
	if command -v restorecon &>/dev/null; then
		restorecon -R "$HDB_DATA_MOUNT" 2>/dev/null || true
	fi
	return 0
}

# Start (and optionally enable) a DB unit. With a dedicated data disk, do NOT
# enable on boot: the unit would race the remount. This one-shot workload starts
# the DB after the mount each boot.
_start_db_unit() {
	local unit="$1"
	if [[ -n "$HDB_DATA_DISK" ]]; then
		systemctl start "$unit"
	else
		systemctl enable --now "$unit"
	fi
}

# Point MySQL/MariaDB at DB_DATADIR when it is not the package default
# (/var/lib/mysql) -- a dedicated data disk or a custom MYSQL_DATADIR/MARIADB_DATADIR.
_write_mysql_family_datadir_cnf() {
	local conf_dir="$1" server_id="$2"
	mkdir -p "$conf_dir"
	cat > "$conf_dir/vstorm-datadir.cnf" <<EOF
[$server_id]
datadir=$DB_DATADIR
EOF
}

# Echo the MySQL server major.minor version from `mysqld --version` (e.g. "8.4"),
# or nothing when the version string cannot be parsed.
_mysql_server_version() {
	local ver
	ver=$(mysqld --version 2>/dev/null || true)
	if [[ "$ver" =~ ([0-9]+)\.([0-9]+) ]]; then
		printf '%s.%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
	fi
}

# Ensure TCP password auth for local HammerDB connections (socket auth alone is
# not enough: build.tcl/run.tcl use host 127.0.0.1 with socket null).
# Optional 2nd arg: auth clause fragment, e.g. "WITH mysql_native_password"
# (MySQL 8 defaults to caching_sha2_password, which rejects cleartext TCP
# without SSL — HammerDB then fails with "Authentication requires secure
# connection").
_mysql_family_set_root_password() {
	local pass="$1"
	local auth_with="${2:-}"
	local -a mysql_cmd=(mysql -u root)
	# Prefer socket as root (fresh --initialize-insecure / install-db); else
	# the password we already set on a prior run.
	if ! mysql -u root -e "SELECT 1" &>/dev/null; then
		mysql_cmd=(mysql -u root -p"$pass")
	fi
	"${mysql_cmd[@]}" <<SQL
ALTER USER 'root'@'localhost' IDENTIFIED ${auth_with} BY '${pass}';
CREATE USER IF NOT EXISTS 'root'@'127.0.0.1' IDENTIFIED ${auth_with} BY '${pass}';
ALTER USER 'root'@'127.0.0.1' IDENTIFIED ${auth_with} BY '${pass}';
CREATE USER IF NOT EXISTS 'root'@'::1' IDENTIFIED ${auth_with} BY '${pass}';
ALTER USER 'root'@'::1' IDENTIFIED ${auth_with} BY '${pass}';
GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION;
GRANT ALL PRIVILEGES ON *.* TO 'root'@'127.0.0.1' WITH GRANT OPTION;
GRANT ALL PRIVILEGES ON *.* TO 'root'@'::1' WITH GRANT OPTION;
FLUSH PRIVILEGES;
SQL
}

# PostgreSQL settings vstorm can manage: "<parameter>:<env var>:<kind>", where kind
# is "mem" (a size: N<kB|MB|GB|TB>), "int" (a non-negative integer) or "bool"
# (on|off).
PG_TUNABLES=(
	shared_buffers:HDB_PG_SHARED_BUFFERS:mem
	effective_cache_size:HDB_PG_EFFECTIVE_CACHE_SIZE:mem
	work_mem:HDB_PG_WORK_MEM:mem
	maintenance_work_mem:HDB_PG_MAINTENANCE_WORK_MEM:mem
	max_connections:HDB_PG_MAX_CONNECTIONS:int
	autovacuum_max_workers:HDB_PG_AUTOVACUUM_MAX_WORKERS:int
	jit:HDB_PG_JIT:bool
	max_worker_processes:HDB_PG_MAX_WORKER_PROCESSES:int
	max_parallel_workers:HDB_PG_MAX_PARALLEL_WORKERS:int
	max_parallel_workers_per_gather:HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER:int
	max_parallel_maintenance_workers:HDB_PG_MAX_PARALLEL_MAINTENANCE_WORKERS:int
)

# Size in kB of a "<N><kB|MB|GB|TB>" value. The digit cap depends on the unit so
# the multiplication cannot overflow 64-bit arithmetic (15 digits of kB, 12 of GB
# and 9 of TB all stay below 2^63) while ten-digit kB values still convert.
_pg_size_kb() {
	local val="$1" num unit
	[[ "$val" =~ ^([1-9][0-9]*)(kB|MB|GB|TB)$ ]] || return 1
	num="${BASH_REMATCH[1]}" unit="${BASH_REMATCH[2]}"
	case "$unit" in
		kB) (( ${#num} <= 15 )) || return 1; echo "$num" ;;
		MB) (( ${#num} <= 15 )) || return 1; echo $((num * 1024)) ;;
		GB) (( ${#num} <= 12 )) || return 1; echo $((num * 1048576)) ;;
		TB) (( ${#num} <= 9 )) || return 1; echo $((num * 1073741824)) ;;
	esac
}

# "<min_kB> <max_kB>" PostgreSQL accepts for a memory setting (8kB pages, 64-bit).
_pg_mem_bounds_kb() {
	case "$1" in
		shared_buffers) echo "128 8589934587" ;;
		effective_cache_size) echo "8 17179869176" ;;
		work_mem) echo "64 2147483647" ;;
		maintenance_work_mem) echo "1024 2147483647" ;;
	esac
}

# Maximum PostgreSQL accepts for an integer setting.
_pg_int_max() {
	case "$1" in
		max_parallel_workers|max_parallel_workers_per_gather|max_parallel_maintenance_workers) echo 1024 ;;
		*) echo 262143 ;;
	esac
}

# Print the postgresql.auto.conf lines for the requested PostgreSQL settings
# (nothing when none are set). Exits non-zero with an ERROR on stderr for a
# malformed value. Warns (does not fail) when a parallel-worker limit exceeds the
# pool it draws from, because PostgreSQL silently caps it there.
_pg_conf_lines() {
	local entry key var kind val
	local -A want=()
	for entry in "${PG_TUNABLES[@]}"; do
		IFS=: read -r key var kind <<<"$entry"
		val="${!var:-}"
		[[ -n "$val" ]] || continue
		want[$key]="$val"
		case "$kind" in
			mem)
				# A unit is required: PostgreSQL reads a bare number as 8kB pages
				# (or kB), which is too easy to misread.
				if [[ ! "$val" =~ ^[1-9][0-9]*(kB|MB|GB|TB)$ ]]; then
					echo "ERROR: invalid $var=$val (want a size like 512MB or 2GB: a whole number plus kB, MB, GB or TB)" >&2
					return 1
				fi
				local kb lo hi
				read -r lo hi <<<"$(_pg_mem_bounds_kb "$key")"
				if ! kb=$(_pg_size_kb "$val") || (( kb < lo || kb > hi )); then
					echo "ERROR: invalid $var=$val (out of range: PostgreSQL accepts ${lo}kB to ${hi}kB for $key)" >&2
					return 1
				fi
				printf "%s = '%s'\n" "$key" "$val"
				;;
			int)
				if [[ ! "$val" =~ ^[0-9]+$ ]]; then
					echo "ERROR: invalid $var=$val (want a non-negative integer)" >&2
					return 1
				fi
				# Strip leading zeros as text, then range-check before any arithmetic
				# so a huge value cannot overflow into an accepted one.
				local digits="${val#"${val%%[!0]*}"}" imax
				imax=$(_pg_int_max "$key")
				if (( ${#digits} > 6 )) || (( 10#${digits:-0} > imax )); then
					echo "ERROR: invalid $var=$val (out of range: at most $imax)" >&2
					return 1
				fi
				want[$key]=$((10#${digits:-0}))
				# These two cannot be 0: the server would refuse to start.
				if [[ "$key" == max_connections || "$key" == autovacuum_max_workers ]] && (( want[$key] < 1 )); then
					echo "ERROR: invalid $var=$val (must be at least 1)" >&2
					return 1
				fi
				# The server also reserves superuser_reserved_connections (3) slots
				# and refuses to start unless max_connections exceeds them.
				if [[ "$key" == max_connections ]] && (( want[$key] <= 3 )); then
					echo "ERROR: invalid $var=$val (must be above the 3 reserved superuser connections, so at least 4)" >&2
					return 1
				fi
				printf '%s = %s\n' "$key" "${want[$key]}"
				;;
			bool)
				case "${val,,}" in
					on|true) printf "%s = 'on'\n" "$key" ;;
					off|false) printf "%s = 'off'\n" "$key" ;;
					*)
						echo "ERROR: invalid $var=$val (want on or off)" >&2
						return 1
						;;
				esac
				;;
		esac
	done
	# PostgreSQL's default for each pool is 8 when unset.
	local pool="${want[max_worker_processes]:-8}" par="${want[max_parallel_workers]:-8}"
	if [[ -n "${want[max_parallel_workers]:-}" ]] && (( par > pool )); then
		echo "WARNING: HDB_PG_MAX_PARALLEL_WORKERS=$par exceeds max_worker_processes=$pool; PostgreSQL will cap it at $pool" >&2
	fi
	if [[ -n "${want[max_connections]:-}" ]] && (( want[max_connections] < HDB_VU )); then
		echo "WARNING: HDB_PG_MAX_CONNECTIONS=${want[max_connections]} is below HDB_VU=$HDB_VU; virtual users will fail to connect" >&2
	fi
	# PostgreSQL refuses to start when connections, autovacuum workers (plus the
	# launcher), background workers and WAL senders together exceed 262143
	# (MAX_BACKENDS). Unset settings count at their defaults; the exact accounting
	# varies slightly by PostgreSQL version, so this catches only clear overruns.
	local backends=$(( ${want[max_connections]:-100} + ${want[autovacuum_max_workers]:-3} + 1 + pool + 10 ))
	if (( backends > 262143 )); then
		echo "ERROR: max_connections + autovacuum_max_workers + max_worker_processes (+ launcher and 10 WAL senders) = $backends exceeds PostgreSQL's limit of 262143" >&2
		return 1
	fi
	for key in max_parallel_workers_per_gather max_parallel_maintenance_workers; do
		if [[ -n "${want[$key]:-}" ]] && (( want[$key] > par || want[$key] > pool )); then
			echo "WARNING: $key=${want[$key]} exceeds the available parallel worker pool (max_parallel_workers=$par, max_worker_processes=$pool); PostgreSQL will cap it" >&2
		fi
	done
}

# Make postgresql.auto.conf carry exactly the settings requested now: replace any
# earlier vstorm-written values for the managed keys, and drop them when the
# variable is no longer set so a rerun falls back to the engine default. The file
# is replaced via a same-directory temp file, chowned to postgres, then renamed. Sets
# PG_CONF_CHANGED=1 when the contents changed.
_apply_pg_conf() {
	local lines="$1" conf="$DB_DATADIR/postgresql.auto.conf" old new entry keys=""
	PG_RESTART_MARKER="$DB_DATADIR/vstorm-pg-restart-pending"
	for entry in "${PG_TUNABLES[@]}"; do
		keys+="${keys:+|}${entry%%:*}"
	done
	PG_CONF_CHANGED=0
	old=$(cat "$conf" 2>/dev/null || true)
	new=$(grep -vE "^[[:space:]]*($keys)[[:space:]]*=" <<<"$old" || true)
	if [[ -n "$lines" ]]; then
		new+=${new:+$'\n'}$lines
	fi
	[[ "$new" == "$old" ]] && return 0
	# Remember the settings are not live until a restart/start succeeds. Create the
	# marker before writing, so a retry after an interruption (file possibly already
	# updated) or a failed restart still restarts.
	: > "$PG_RESTART_MARKER"
	# Replace atomically (temp file in the same directory, then rename) so a crash
	# mid-write cannot leave a truncated postgresql.auto.conf.
	local tmp
	tmp=$(mktemp "$conf.XXXXXX") || return 1
	printf '%s\n' "$new" > "$tmp" && chown "$DB_DATA_OWNER" "$tmp" && mv -f "$tmp" "$conf" \
		|| { rm -f "$tmp"; return 1; }
	PG_CONF_CHANGED=1
}

init_postgres() {
	# Resolve the tuning settings first so a bad value fails before initdb.
	local pg_conf pg_names="" entry
	pg_conf=$(_pg_conf_lines)
	for entry in "${PG_TUNABLES[@]}"; do
		pg_names+="${pg_names:+,}'${entry%%:*}'"
	done
	# HammerDB connects over TCP as the superuser WITH a password, so the
	# postgres role needs a password and pg_hba must allow password auth on
	# loopback (default RHEL pg_hba uses ident/peer).
	if [[ ! -d "$DB_DATADIR/base" ]]; then
		# postgresql-setup uses the packaged PGDATA; keep PGDATA in sync.
		PGDATA="$DB_DATADIR" postgresql-setup --initdb
	fi
	if [[ -f "$DB_DATADIR/pg_hba.conf" ]]; then
		sed -i -E '/^[[:space:]]*host[[:space:]].*[[:space:]](127\.0\.0\.1\/32|::1\/128)[[:space:]]/d' \
			"$DB_DATADIR/pg_hba.conf"
	fi
	printf 'host all all 127.0.0.1/32 md5\nhost all all ::1/128 md5\n' \
		>> "$DB_DATADIR/pg_hba.conf"
	_apply_pg_conf "$pg_conf"
	# A server that is already up (enabled at boot, or a rerun) keeps its old
	# settings until restarted; shared_buffers is read only at server start.
	if { (( PG_CONF_CHANGED )) || [[ -e "$PG_RESTART_MARKER" ]]; } \
		&& systemctl is-active --quiet postgresql; then
		systemctl restart postgresql
	else
		_start_db_unit postgresql
	fi
	rm -f "$PG_RESTART_MARKER"
	if [[ -n "$pg_conf" ]]; then
		echo "PostgreSQL tuning settings in effect:"
		sudo -u postgres psql -tAc "SELECT name || ' = ' || setting || ' ' || coalesce(unit, '') || ' (' || source || ')' FROM pg_settings WHERE name IN ($pg_names) ORDER BY name;" || true
	fi
	# Record what the server actually runs with (defaults included) for the result
	# payload. Best effort: a failed query just leaves the payload without it.
	rm -f "$PG_EFFECTIVE_FILE"
	sudo -u postgres psql -tAF '|' -c "SELECT name, setting, coalesce(unit, ''), source FROM pg_settings WHERE name IN ($pg_names) ORDER BY name;" \
		> "$PG_EFFECTIVE_FILE" 2>/dev/null || rm -f "$PG_EFFECTIVE_FILE"
	# Passwords must match build.tcl / run.tcl.
	sudo -u postgres psql -c "ALTER ROLE postgres WITH PASSWORD 'postgres';"
	sudo -u postgres psql -tc "SELECT 1 FROM pg_roles WHERE rolname='tpcc'" \
		| grep -q 1 || sudo -u postgres psql -c \
		"CREATE ROLE tpcc WITH LOGIN SUPERUSER PASSWORD 'tpcc';"
}

init_mysql() {
	if [[ "$DB_DATADIR" != "/var/lib/mysql" ]]; then
		_write_mysql_family_datadir_cnf "$HDB_MYSQL_CNF_DIR" mysqld
	fi
	# Fresh datadir: initialize without a root password so we can set one over the socket.
	if [[ ! -d "$DB_DATADIR/mysql" ]]; then
		echo "Initializing MySQL datadir at $DB_DATADIR"
		mysqld --initialize-insecure --datadir="$DB_DATADIR" --user=mysql
		chown -R mysql:mysql "$DB_DATADIR" 2>/dev/null || true
	fi
	# Password must match build.tcl / run.tcl (mysql). Use mysql_native_password
	# so HammerDB can auth over TCP without SSL. MySQL 8.4 ships the plugin
	# disabled by default and 9.x removes it entirely, so gate on the server
	# version: enable it via cnf before start on 8.4, and fall back to the
	# default authentication on 9.x (where IDENTIFIED WITH would just fail).
	local -a auth_arg=("WITH mysql_native_password")
	local ver major minor
	ver="$(_mysql_server_version)"
	if [[ -n "$ver" ]]; then
		major="${ver%%.*}"
		minor="${ver#*.}"
		if (( major == 8 && minor >= 4 )); then
			mkdir -p "$HDB_MYSQL_CNF_DIR"
			cat > "$HDB_MYSQL_CNF_DIR/vstorm-auth.cnf" <<EOF
[mysqld]
mysql_native_password=ON
EOF
		elif (( major >= 9 )); then
			auth_arg=()
		fi
	fi
	_start_db_unit mysqld
	_mysql_family_set_root_password mysql "${auth_arg[*]}"
}

init_maria() {
	if [[ "$DB_DATADIR" != "/var/lib/mysql" ]]; then
		_write_mysql_family_datadir_cnf "$HDB_MYSQL_CNF_DIR" mysqld
	fi
	if [[ ! -d "$DB_DATADIR/mysql" ]]; then
		echo "Initializing MariaDB datadir at $DB_DATADIR"
		if command -v mysql_install_db &>/dev/null; then
			mysql_install_db --datadir="$DB_DATADIR" --user=mysql
		else
			mariadb-install-db --datadir="$DB_DATADIR" --user=mysql
		fi
		chown -R mysql:mysql "$DB_DATADIR" 2>/dev/null || true
	fi
	# Unit name is mariadb on RHEL-family; fall back to mysql if needed.
	# list-unit-files exits 0 with "0 unit files listed" for a missing unit on
	# older systemd (EL8/EL9), so detect by output, not exit code.
	if systemctl list-unit-files mariadb.service 2>/dev/null | grep -q mariadb; then
		_start_db_unit mariadb
	else
		_start_db_unit mysqld
	fi
	# Password must match build.tcl / run.tcl (maria).
	_mysql_family_set_root_password maria
}

# Echo the SQL Server memory cap in MB: HDB_MSSQL_MEMORY_MB, else 60% of the
# VM's RAM (at least 2048) so HammerDB in the same guest keeps the rest.
_mssql_memory_mb() {
	local mb="${HDB_MSSQL_MEMORY_MB:-}" total_kb
	if [[ -n "$mb" ]]; then
		if [[ ! "$mb" =~ ^[1-9][0-9]{0,8}$ ]] || (( mb < 2048 )); then
			echo "ERROR: HDB_MSSQL_MEMORY_MB=$mb (want a whole number of MB, at least 2048)" >&2
			return 1
		fi
	else
		total_kb=$(awk '/^MemTotal:/ {print $2}' "$HDB_MEMINFO")
		mb=$(( total_kb * 60 / 100 / 1024 ))
		(( mb >= 2048 )) || mb=2048
	fi
	printf '%s\n' "$mb"
}

_mssql_query() {
	SQLCMDPASSWORD="$HDB_MSSQL_SA_PASSWORD" sqlcmd -S localhost -U sa -C -b -Q "$1" "${@:2}"
}

# SQL Server settings vstorm can manage:
# "<sp_configure name>:<env var>:<lowest>:<highest>".
MSSQL_TUNABLES=(
	'max server memory (MB):HDB_MSSQL_MAX_SERVER_MEMORY_MB:128:2147483647'
	'min server memory (MB):HDB_MSSQL_MIN_SERVER_MEMORY_MB:0:2147483647'
	'max degree of parallelism:HDB_MSSQL_MAXDOP:0:32767'
	'cost threshold for parallelism:HDB_MSSQL_COST_THRESHOLD:0:32767'
	'max worker threads:HDB_MSSQL_MAX_WORKER_THREADS:0:65535'
)

# Reject a bad tuning value before the server is touched.
_mssql_check_tuning() {
	local entry name var low high val
	for entry in "${MSSQL_TUNABLES[@]}" 'tempdb files:HDB_MSSQL_TEMPDB_FILES:1:64'; do
		IFS=: read -r name var low high <<< "$entry"
		val="${!var:-}"
		[[ -z "$val" ]] && continue
		if [[ ! "$val" =~ ^(0|[1-9][0-9]{0,9})$ ]] || (( val < low || val > high )); then
			echo "ERROR: $var=$val (want a whole number from $low to $high)" >&2
			return 1
		fi
	done
	val="${HDB_MSSQL_MAX_WORKER_THREADS:-0}"
	if (( val > 0 && val < 128 )); then
		echo "ERROR: HDB_MSSQL_MAX_WORKER_THREADS=$val (want 0 for automatic, or at least 128)" >&2
		return 1
	fi
	if [[ -n "${HDB_MSSQL_MIN_SERVER_MEMORY_MB:-}" && -n "${HDB_MSSQL_MAX_SERVER_MEMORY_MB:-}" ]] \
		&& (( HDB_MSSQL_MIN_SERVER_MEMORY_MB > HDB_MSSQL_MAX_SERVER_MEMORY_MB )); then
		echo "ERROR: HDB_MSSQL_MIN_SERVER_MEMORY_MB is above HDB_MSSQL_MAX_SERVER_MEMORY_MB" >&2
		return 1
	fi
}

# Echo the T-SQL that adds tempdb data files until there are $1 of them, each the
# size and growth of the first one and in the same directory.
_mssql_tempdb_sql() {
	cat <<SQL
DECLARE @want int = $1, @have int, @dir nvarchar(260), @size nvarchar(30), @growth nvarchar(30), @sql nvarchar(max);
SELECT @dir = LEFT(physical_name, LEN(physical_name) - PATINDEX('%[/\]%', REVERSE(physical_name)) + 1),
    @size = CONCAT(CAST(size AS bigint) * 8, 'KB'),
    @growth = CASE WHEN is_percent_growth = 1 THEN CONCAT(growth, '%') ELSE CONCAT(CAST(growth AS bigint) * 8, 'KB') END
    FROM tempdb.sys.database_files WHERE file_id = 1;
SELECT @have = COUNT(*) FROM tempdb.sys.database_files WHERE type = 0;
WHILE @have < @want
BEGIN
    SET @have += 1;
    SET @sql = CONCAT('ALTER DATABASE tempdb ADD FILE (NAME = vstorm_temp', @have,
        ', FILENAME = ''', @dir, 'vstorm_temp', @have, '.ndf'', SIZE = ', @size, ', FILEGROWTH = ', @growth, ')');
    EXEC (@sql);
END
SQL
}

# Apply the requested settings to the running server, then record what it runs
# with for the result payload.
_mssql_apply_tuning() {
	local entry name var low high sql="" names=""
	for entry in "${MSSQL_TUNABLES[@]}"; do
		IFS=: read -r name var low high <<< "$entry"
		names+="${names:+,}'$name'"
		[[ -z "${!var:-}" ]] && continue
		echo "SQL Server setting: $name = ${!var}"
		sql+="EXEC sp_configure '$name', ${!var}; RECONFIGURE; "
	done
	if [[ -n "$sql" ]]; then
		_mssql_query "EXEC sp_configure 'show advanced options', 1; RECONFIGURE; $sql"
	fi
	if [[ -n "${HDB_MSSQL_TEMPDB_FILES:-}" ]]; then
		echo "SQL Server setting: tempdb data files >= $HDB_MSSQL_TEMPDB_FILES"
		_mssql_query "$(_mssql_tempdb_sql "$HDB_MSSQL_TEMPDB_FILES")"
	fi
	# Best effort: a failed query just leaves the payload without it.
	_mssql_query "SET NOCOUNT ON; SELECT name, CAST(value_in_use AS bigint) FROM sys.configurations WHERE name IN ($names) UNION ALL SELECT 'tempdb data files', COUNT(*) FROM tempdb.sys.database_files WHERE type = 0;" \
		-h -1 -W -s '|' > "$MSSQL_EFFECTIVE_FILE" 2>/dev/null || rm -f "$MSSQL_EFFECTIVE_FILE"
}

# The server accepts logins some seconds after its unit reports started.
_mssql_wait_ready() {
	local -i i
	for (( i = 0; i < HDB_MSSQL_WAIT; i++ )); do
		if _mssql_query "SELECT 1" &>/dev/null; then
			return 0
		fi
		sleep 2
	done
	echo "ERROR: SQL Server did not accept the sa login; check HDB_MSSQL_SA_PASSWORD and $MSSQL_DIR/log/errorlog" >&2
	return 1
}

init_mssql() {
	local memory_mb
	if [[ "$HDB_MSSQL_ACCEPT_EULA" != Y ]]; then
		echo "ERROR: HDB_DB=mssql needs HDB_MSSQL_ACCEPT_EULA=Y (the default) to accept Microsoft's license terms (https://aka.ms/useterms)" >&2
		return 1
	fi
	_mssql_check_tuning
	memory_mb=$(_mssql_memory_mb)
	if [[ -n "${HDB_MSSQL_MAX_SERVER_MEMORY_MB:-}" ]] && (( HDB_MSSQL_MAX_SERVER_MEMORY_MB >= memory_mb )); then
		echo "WARNING: HDB_MSSQL_MAX_SERVER_MEMORY_MB should be below the ${memory_mb} MB memory limit" >&2
	fi
	# No master database: first boot, or a freshly mounted data disk. An image
	# that is already configured keeps its sa password.
	if [[ ! -f "$DB_DATADIR/master.mdf" ]]; then
		echo "Configuring SQL Server (edition $HDB_MSSQL_PID)"
		# A new server has no tpcc, whatever an earlier run recorded.
		rm -f "$BUILD_MARKER"
		ACCEPT_EULA=Y MSSQL_PID="$HDB_MSSQL_PID" MSSQL_SA_PASSWORD="$HDB_MSSQL_SA_PASSWORD" \
			"$HDB_MSSQL_CONF" -n setup
	fi
	# A stop sent while the server is still starting can hang the restart below,
	# so wait until it is up (setup, or boot on a configured image, started it).
	systemctl start mssql-server
	_mssql_wait_ready
	echo "SQL Server memory limit: ${memory_mb} MB"
	"$HDB_MSSQL_CONF" set memory.memorylimitmb "$memory_mb"
	# Setup enables the unit; with a data disk it must not start before the mount.
	if [[ -n "$HDB_DATA_DISK" ]]; then
		systemctl disable mssql-server
	else
		systemctl enable mssql-server
	fi
	systemctl restart mssql-server
	_mssql_wait_ready
	rm -f "$MSSQL_EFFECTIVE_FILE"
	_mssql_apply_tuning
	export HDB_MSSQL_MEMORY_MB="$memory_mb"
}

drop_tpcc_schema() {
	case "$HDB_DB" in
		pg)
			sudo -u postgres psql -c "DROP DATABASE IF EXISTS tpcc;"
			;;
		mysql)
			mysql -u root -pmysql -e "DROP DATABASE IF EXISTS tpcc;"
			;;
		maria)
			mysql -u root -pmaria -e "DROP DATABASE IF EXISTS tpcc;"
			;;
		mssql)
			# A failed build can leave sessions open on the database.
			_mssql_query "IF DB_ID('tpcc') IS NOT NULL BEGIN ALTER DATABASE tpcc SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE tpcc; END"
			;;
	esac
}

post_agent_heartbeat running || true

# An image with SQL Server already configured starts it at boot; stop it before
# the data disk is mounted over its directory.
if [[ "$HDB_DB" == mssql && -n "$HDB_DATA_DISK" ]] && ! mountpoint -q "$HDB_DATA_MOUNT"; then
	systemctl stop mssql-server || true
fi

if [[ -n "$HDB_DATA_DISK" ]]; then
	echo "Using dedicated DB disk $HDB_DATA_DISK for $HDB_DB datadir ($DB_DATADIR)"
	if ! prepare_data_disk "$HDB_DATA_DISK"; then
		post_agent_heartbeat error || true
		exit 1
	fi
elif [[ "${HDB_ALLOW_ROOT_DISK:-0}" == "1" ]]; then
	echo "WARNING: no data disk (HDB_DATA_DISK/VSTORM_DATA_DISK unset); HDB_ALLOW_ROOT_DISK=1 set, running $HDB_DB ($DB_DATADIR) on the root filesystem"
else
	echo "ERROR: no data disk for $HDB_DB (HDB_DATA_DISK/VSTORM_DATA_DISK unset); re-run vstorm with --data-disk-size, or set HDB_ALLOW_ROOT_DISK=1 to run on the root filesystem" >&2
	post_agent_heartbeat error || true
	exit 1
fi

# 1) Initialize and start the selected database, then set up credentials.
#    A failed init is terminal: the ERR trap posts an error heartbeat (the
#    running one already fired above) so the collector doesn't leave this VM
#    stuck at "running". errtrace (-E) makes the trap fire inside the init
#    functions; it does NOT fire in `if !`/`||` contexts, so guarded failures
#    inside those functions keep their existing meaning.
set -E
trap 'trap - ERR; post_agent_heartbeat error || true; exit 1' ERR
case "$HDB_DB" in
	pg) init_postgres ;;
	mysql) init_mysql ;;
	maria) init_maria ;;
	mssql) init_mssql ;;
esac
trap - ERR
set +E

# 2) HammerDB is pre-installed in the image at HDB_HOME.
cd "$HDB_HOME"

# 3) Build the schema once per configuration, then run the timed benchmark.
#    hammerdbcli can exit 0 even when the build logged an error, so capture
#    the build output and require a completion line (and no error lines)
#    before trusting it. The sentinel records the schema configuration so a
#    reboot skips the build only when it still matches; a changed
#    HDB_WAREHOUSES (or HDB_DB) rebuilds instead of running a stale schema.
#    The completion/error patterns are HammerDB-version-specific — validate
#    them against your release.
build_sig="db=$HDB_DB warehouses=$HDB_WAREHOUSES"
if [[ -f "$BUILD_MARKER" && "$(cat "$BUILD_MARKER")" == "$build_sig" ]]; then
	echo "Schema already built for [$build_sig]; skipping build"
else
	if [[ -f "$BUILD_MARKER" ]]; then
		echo "Schema config changed ($(cat "$BUILD_MARKER") -> $build_sig); rebuilding"
	fi
	# Drop any existing tpcc before (re)building so a changed config OR a
	# retry after a failed/partial first build (no marker yet) starts clean
	# instead of running buildschema against a half-built schema.
	# Clear the marker before dropping: if the rebuild fails after the DROP, no
	# stale marker survives to skip the (now-missing) schema on the next run.
	rm -f "$BUILD_MARKER"
	drop_tpcc_schema
	# Capture the pipeline status without tripping errexit (set -o pipefail): a
	# crashed hammerdbcli must fall through to the guard below so the error
	# heartbeat still fires, instead of aborting the script mid-pipe.
	build_rc=0
	# SQL Server's bulk load writes its temp files under TMP.
	TMP="$HDB_RESULTS_DIR" TEMP="$HDB_RESULTS_DIR" \
		./hammerdbcli auto "$HDB_BUILD_TCL" 2>&1 | tee "$HDB_BUILD_LOG" || build_rc=$?
	# Trust the build only when hammerdbcli exited cleanly AND the log shows a
	# completion marker (6.0+ prints "Schema complete" and/or "ALL VIRTUAL USERS
	# COMPLETE") and no real error line. A broad 'error|failed' match
	# false-positives on benign text; keep the error patterns specific. These
	# markers are HammerDB-version-specific -- validate them against your release.
	if (( build_rc != 0 )) \
		|| ! grep -qiE 'schema complete|all virtual users complete' "$HDB_BUILD_LOG" \
		|| grep -qiE 'error in virtual user|fatal error|could not|failed to|finished failed' "$HDB_BUILD_LOG"; then
		echo "HammerDB build did not complete cleanly; not running benchmark" >&2
		# Report a terminal error so the collector doesn't leave this VM stuck at
		# "running" (post_agent_heartbeat running fired earlier). The benchmark
		# never runs here, so there is no result payload to post.
		post_agent_heartbeat error || true
		exit 1
	fi
	mkdir -p "$(dirname "$BUILD_MARKER")"
	printf '%s\n' "$build_sig" > "$BUILD_MARKER"
fi

# Run the timed benchmark. Point HammerDB's TMP at HDB_RESULTS_DIR so jobs DB
# and logs land there. Clear stale hdb_*.json from prior runs first.
rm -f "$HDB_RESULTS_DIR"/hdb_*.json
# The profiler appends to its log, so drop earlier runs' timings.
rm -f "$HDB_RESULTS_DIR"/hdbxtprofile*.log
# Start gate (--env VSTORM_SYNC_START=1): the schema is built, so wait for the
# rest of the batch before the timed run.
if [[ "${VSTORM_SYNC_START:-0}" == "1" ]]; then
    if bash "${VSTORM_START_GATE_SCRIPT:-/opt/vstorm-start-gate.sh}" hammerdb; then
        VSTORM_GATE_STATUS=released
    else
        VSTORM_GATE_STATUS=unsynchronized
    fi
    export VSTORM_GATE_STATUS
fi
post_agent_heartbeat running job || true
started_at=$(date -u +%s)
run_rc=0
TMP="$HDB_RESULTS_DIR" TEMP="$HDB_RESULTS_DIR" \
    ./hammerdbcli auto "$HDB_RUN_TCL" > "$HDB_RESULT_TXT" 2>&1 || run_rc=$?
stopped_at=$(date -u +%s)
cat "$HDB_RESULT_TXT"

# hammerdbcli can exit 0 even when a virtual user aborts mid-run; HammerDB prints
# "FINISHED FAILED" per failed vuser. Treat that as a failed run so report_result
# records it as an error, but never downgrade an already-nonzero exit code.
if (( run_rc == 0 )) && grep -qiE 'finished failed' "$HDB_RESULT_TXT"; then
    run_rc=1
fi

nopm=$(sed -n 's/.*System achieved \([0-9]\+\) NOPM.*/\1/p' "$HDB_RESULT_TXT" | tail -1)
tpm=$(sed -n 's/.*NOPM from \([0-9]\+\) .*TPM.*/\1/p' "$HDB_RESULT_TXT" | tail -1)
result_line=$(grep -E 'TEST RESULT : System achieved' "$HDB_RESULT_TXT" | tail -1 || true)
# Prefer the explicit marker from run.tcl; fall back to the vurun banner.
# hammerdbcli can prefix the marker line with a carriage return.
jobid=$(sed -n 's/^\r*VSTORM_JOBID \([0-9A-Fa-f]\+\)\r*$/\1/p' "$HDB_RESULT_TXT" | tail -1)
if [[ -z "$jobid" ]]; then
    jobid=$(sed -n 's/.*Benchmark Run jobid=\([0-9A-Fa-f]\+\).*/\1/p' "$HDB_RESULT_TXT" | tail -1)
fi

# Build hammerdb_report JSON in the shell. HammerDB 6.1.x cannot: `jobs save` is
# broken, and `[jobs $id result]` prints JSON to stdout but returns empty to Tcl
# (produced invalid {"result": } stubs and status hammerdb_json_error).
hdb_json=""
if [[ -n "$jobid" ]] && command -v python3 &>/dev/null; then
    hdb_json="${HDB_RESULTS_DIR}/hdb_${jobid}.json"
    if ! HDB_JOBID="$jobid" HDB_NOPM="${nopm:-}" HDB_TPM="${tpm:-}" \
        HDB_RESULT_LINE="$result_line" HDB_DB_VAL="$HDB_DB" \
        HDB_VU_VAL="$HDB_VU" HDB_WAREHOUSES_VAL="$HDB_WAREHOUSES" \
        HDB_RAMPUP_VAL="$HDB_RAMPUP" HDB_DURATION_VAL="$HDB_DURATION" \
        HDB_PROFILE_DIR="$HDB_RESULTS_DIR" \
        python3 - "$hdb_json" <<'PY'
import glob, json, os, re, sys
out = sys.argv[1]
def parse_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None

def parse_latency(directory):
    """All-virtual-user timings per transaction from the time profile log."""
    latency = {}
    for path in glob.glob(os.path.join(glob.escape(directory), "hdbxtprofile*.log")):
        with open(path, encoding="utf-8", errors="replace") as f:
            # Per-VU sections come first; only the SUMMARY section is wanted.
            _, found, summary = f.read().rpartition(">>>>> SUMMARY OF")
        if not found:
            continue
        for block in summary.split(">>>>> PROC:")[1:]:
            name, _, body = block.partition("\n")
            stats = {}
            for key, val, unit in re.findall(r"([A-Z0-9]+): ([0-9.]+)(ms|%)?", body):
                if key == "CALLS":
                    stats["calls"] = int(val)
                elif key == "RATIO":
                    stats["ratio_pct"] = float(val)
                elif unit == "ms":
                    stats[key.lower() + "_ms"] = float(val)
            latency[name.strip()] = stats
    return latency or None

latency = parse_latency(os.environ["HDB_PROFILE_DIR"])
payload = {
    "jobid": os.environ.get("HDB_JOBID") or "",
    "nopm": parse_int(os.environ.get("HDB_NOPM")),
    "tpm": parse_int(os.environ.get("HDB_TPM")),
    "result_line": (os.environ.get("HDB_RESULT_LINE") or "").strip() or None,
    "latency": latency,
    "workload": {
        "HDB_DB": os.environ.get("HDB_DB_VAL") or None,
        "HDB_VU": os.environ.get("HDB_VU_VAL") or None,
        "HDB_WAREHOUSES": os.environ.get("HDB_WAREHOUSES_VAL") or None,
        "HDB_RAMPUP": os.environ.get("HDB_RAMPUP_VAL") or None,
        "HDB_DURATION": os.environ.get("HDB_DURATION_VAL") or None,
    },
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(payload, f)
    f.write("\n")
PY
    then
        echo "WARN: failed to write HammerDB report JSON $hdb_json" >&2
        hdb_json=""
    else
        echo "Saved job report JSON to $hdb_json"
    fi
fi

if [[ "$HDB_TIMEPROFILE" == "true" ]] && { [[ -z "$hdb_json" ]] || ! grep -q '"latency": {' "$hdb_json"; }; then
    echo "WARN: no latency data found in the HammerDB time profile" >&2
fi

echo "HammerDB run finished (rc=$run_rc, NOPM=${nopm:-?}, TPM=${tpm:-?}, json=${hdb_json:-none})."
report_result "$run_rc" "$started_at" "$stopped_at" "${hdb_json:-}" "${nopm:-}" "${tpm:-}" || true

exit "$run_rc"
