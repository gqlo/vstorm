#!/usr/bin/env bats
# Test the HammerDB workload: splice wiring, JSON emission, and result-sync POST.
# The standalone workload/hammerdb/*.{sh,tcl,service} files are the source of
# truth; vstorm splices them into the cloud-init YAML via {HAMMERDB_*}.

load 'helpers'

YAML="workload/hammerdb/cloudinit-hammerdb-workload.yaml"
SCRIPT="workload/hammerdb/hammerdb_workload.sh"
SERVICE="workload/hammerdb/hammerdb-workload.service"
BUILD_TCL="workload/hammerdb/build.tcl"
RUN_TCL="workload/hammerdb/run.tcl"

setup_file() {
    # Splice tests run `vstorm -n`, which queries oc -- mock it.
    setup_oc_mock
    # Mock binaries the workload script calls. hammerdbcli is invoked as
    # `./hammerdbcli` after `cd "$HDB_HOME"`, so it lives in the same dir we
    # point HDB_HOME at; the DB tools are invoked by name from PATH.
    _HDB_MOCK_BIN=$(mktemp -d)
    export _HDB_MOCK_BIN
    cat > "$_HDB_MOCK_BIN/hammerdbcli" << 'MOCKEOF'
#!/bin/bash
# Usage: hammerdbcli auto <script>. Emulate a 6.0+ build/run: the build log must
# show "schema complete" with no error words; the run prints the NOPM/TPM result
# line plus the VSTORM_JOBID marker from run.tcl so the shell-side report
# builder in hammerdb_workload.sh produces hdb_<jobid>.json itself.
script="${2:-}"
case "$script" in
    *build*) echo "${HDB_MOCK_BUILD_OUT:-Vuser 1:Schema complete}"; exit "${HDB_MOCK_BUILD_EXIT:-0}" ;;
    *run*)
        echo "Vuser 1:TEST RESULT : System achieved 12345 NOPM from 67890 PostgreSQL TPM"
        # Real hammerdbcli output puts a carriage return before the marker.
        printf '\rVSTORM_JOBID ABC123DEF\n'
        if [[ "${HDB_TIMEPROFILE:-}" == "true" && -z "${HDB_MOCK_NO_PROFILE:-}" ]]; then
            {
                printf '>>>>> VIRTUAL USER 2 : ELAPSED TIME : 1000ms\n>>>>> PROC: NEWORD\n'
                printf 'CALLS: 1\tMIN: 99.000ms\tP99: 99.000ms\n'
                printf '>>>>> SUMMARY OF 1 ACTIVE VIRTUAL USERS : MEDIAN ELAPSED TIME : 1000ms\n'
                printf '>>>>> PROC: NEWORD\nCALLS: 40\tMIN: 1.000ms\tAVG: 2.500ms\tMAX: 9.000ms\tTOTAL: 100.000ms\n'
                printf 'P99: 8.000ms\tP95: 6.000ms\tP75: 3.000ms\tP50: 2.000ms\tP25: 1.500ms\tSD: 0.500ms\tRATIO: 40.000%%\n'
                printf '+-+-+-+\n'
            } >> "$TMP/hdbxtprofile.log"
        fi
        [[ -n "${HDB_MOCK_RUN_EXTRA:-}" ]] && echo "$HDB_MOCK_RUN_EXTRA"
        exit "${HDB_MOCK_RUN_EXIT:-0}"
        ;;
esac
exit 0
MOCKEOF
    for _b in psql chown; do
        printf '#!/bin/bash\nexit 0\n' > "$_HDB_MOCK_BIN/$_b"
    done
    # sudo answers the pg_settings snapshot query from HDB_MOCK_PG_SETTINGS
    # (name|setting|unit|source lines) so tests can assert the payload carries it.
    cat > "$_HDB_MOCK_BIN/sudo" << 'MOCKEOF'
#!/bin/bash
if [[ "$*" == *"FROM pg_settings"* && -n "${HDB_MOCK_PG_SETTINGS:-}" ]]; then
    printf '%s\n' "$HDB_MOCK_PG_SETTINGS"
fi
exit "${HDB_MOCK_SUDO_EXIT:-0}"
MOCKEOF
    # systemctl logs each invocation so tests can assert which unit was started.
    # HDB_MOCK_SYSTEMCTL_SILENT_LIST makes list-unit-files print nothing, so a
    # test can simulate a guest without the mariadb unit (detection is by
    # output, not exit code).
    cat > "$_HDB_MOCK_BIN/systemctl" << 'MOCKEOF'
#!/bin/bash
if [[ -n "${HDB_MOCK_SYSTEMCTL_SILENT_LIST:-}" && "$1" == "list-unit-files" ]]; then
    exit 0
fi
# is-active reports the unit as down unless a test says otherwise, so the
# default flow starts (not restarts) the server.
if [[ "$1" == "is-active" ]]; then
    exit "${HDB_MOCK_ACTIVE_EXIT:-3}"
fi
echo "MOCK systemctl $*"
exit "${HDB_MOCK_SYSTEMCTL_EXIT:-0}"
MOCKEOF
    # MySQL/MariaDB engine mocks: mysqld answers --version from a knob and logs
    # every other invocation; mysql echoes its args plus stdin SQL so tests can
    # assert the authentication statements; install-db tools log and exit.
    cat > "$_HDB_MOCK_BIN/mysqld" << 'MOCKEOF'
#!/bin/bash
if [[ "${1:-}" == "--version" ]]; then
    echo "${HDB_MOCK_MYSQLD_VERSION:-mysqld  Ver 8.0.36 for Linux}"
    exit 0
fi
echo "MOCK mysqld $*"
exit "${HDB_MOCK_MYSQLD_EXIT:-0}"
MOCKEOF
    cat > "$_HDB_MOCK_BIN/mysql" << 'MOCKEOF'
#!/bin/bash
echo "MOCK mysql $*"
# Like the real client, read SQL from stdin only without -e; otherwise the
# script's `mysql -e "SELECT 1"` probe blocks on whatever stdin bats inherited.
[[ " $* " == *" -e "* ]] || cat
exit "${HDB_MOCK_MYSQL_EXIT:-0}"
MOCKEOF
    printf '#!/bin/bash\necho "MOCK mysql_install_db $*"\nexit "${HDB_MOCK_INSTALLDB_EXIT:-0}"\n' \
        > "$_HDB_MOCK_BIN/mysql_install_db"
    printf '#!/bin/bash\necho "MOCK mariadb-install-db $*"\nexit "${HDB_MOCK_INSTALLDB_EXIT:-0}"\n' \
        > "$_HDB_MOCK_BIN/mariadb-install-db"
    # postgresql-setup echoes a marker so a test can assert that DB init did (or did
    # NOT) run -- e.g. a failed disk prep must abort before initdb.
    printf '#!/bin/bash\necho "MOCK postgresql-setup $*"\nexit 0\n' > "$_HDB_MOCK_BIN/postgresql-setup"
    # Data-disk mocks (only exercised when HDB_DATA_DISK is set). Each honours an
    # env knob so a test can simulate a bad device, a pre-formatted or already-mounted
    # disk, or a format/mount failure without needing a real block device or root.
    printf '#!/bin/bash\nexit "${HDB_MOCK_LSBLK_EXIT:-0}"\n' > "$_HDB_MOCK_BIN/lsblk"
    printf '#!/bin/bash\nexit "${HDB_MOCK_BLKID_EXIT:-1}"\n' > "$_HDB_MOCK_BIN/blkid"
    printf '#!/bin/bash\necho "MOCK mkfs.xfs $*"\nexit "${HDB_MOCK_MKFS_EXIT:-0}"\n' > "$_HDB_MOCK_BIN/mkfs.xfs"
    printf '#!/bin/bash\necho "MOCK mount $*"\nexit "${HDB_MOCK_MOUNT_EXIT:-0}"\n' > "$_HDB_MOCK_BIN/mount"
    printf '#!/bin/bash\nexit "${HDB_MOCK_MOUNTPOINT_EXIT:-1}"\n' > "$_HDB_MOCK_BIN/mountpoint"
    printf '#!/bin/bash\nprintf "%%s\\n" "${HDB_MOCK_FINDMNT_SRC:-}"\nexit 0\n' > "$_HDB_MOCK_BIN/findmnt"
    chmod +x "$_HDB_MOCK_BIN"/*
    export PATH="$_HDB_MOCK_BIN:$PATH"
}

teardown_file() {
    [[ -n "${_HDB_MOCK_BIN:-}" ]] && rm -rf "$_HDB_MOCK_BIN"
}

# Set up per-test temp paths and point the overridable script paths at them so the
# script runs end-to-end without touching /opt, /var/lib, or /root.
_hdb_prepare() {
    _HDB_WORK=$(mktemp -d)
    export HDB_HOME="$_HDB_MOCK_BIN"
    export PGDATA="$_HDB_WORK/pgdata"
    mkdir -p "$PGDATA"
    export HDB_MYSQL_CNF_DIR="$_HDB_WORK/my.cnf.d"
    export HDB_BUILD_TCL="$PWD/$BUILD_TCL"
    export HDB_RUN_TCL="$PWD/$RUN_TCL"
    export HDB_BUILD_MARKER="$_HDB_WORK/build.done"
    export HDB_BUILD_LOG="$_HDB_WORK/build.log"
    export HDB_RESULT_TXT="$_HDB_WORK/result.txt"
    export HDB_RESULTS_DIR="$_HDB_WORK/results"
    export RESULT_TIMESTAMP_FILE="$_HDB_WORK/timestamp.txt"
    # Isolate from any real /root/vstorm-system-info.txt so os_release/kernel_version
    # assertions don't depend on stale host state.
    export RESULT_SYSTEM_INFO_FILE="$_HDB_WORK/vstorm-system-info.txt"
    export HDB_RAMPUP=0 HDB_DURATION=0 HDB_WAREHOUSES=1 HDB_VU=1
    # Clean slate: a test opts into the data-disk path by exporting these itself.
    unset RESULT_SERVER_URL HDB_DATA_DISK VSTORM_DATA_DISK
    # These flow tests exercise the benchmark on the root disk; opt in explicitly
    # since the script now refuses the root disk by default. A test covering the
    # refusal unsets this itself.
    export HDB_ALLOW_ROOT_DISK=1
}

_hdb_cleanup() {
    [[ -n "${_HDB_WORK:-}" ]] && rm -rf "$_HDB_WORK"
}

# ===================================================================
# Splice: standalone files are the source of truth
# ===================================================================

@test "HDB: profile carries placeholders, not embedded script/tcl bodies" {
    [[ -s "$SCRIPT" && -s "$BUILD_TCL" && -s "$RUN_TCL" && -s "$SERVICE" ]]
    grep -qE '^[[:space:]]*\{HAMMERDB_BUILD_TCL\}[[:space:]]*$' "$YAML"
    grep -qE '^[[:space:]]*\{HAMMERDB_RUN_TCL\}[[:space:]]*$' "$YAML"
    grep -qE '^[[:space:]]*\{HAMMERDB_WORKLOAD_SCRIPT\}[[:space:]]*$' "$YAML"
    grep -qE '^[[:space:]]*\{HAMMERDB_WORKLOAD_SERVICE\}[[:space:]]*$' "$YAML"
    # Body not re-embedded in the profile.
    run grep -q 'report_result' "$YAML"
    [ "$status" -ne 0 ]
}

@test "HDB: vstorm splices scripts, tcl, and unit into userdata byte-for-byte" {
    assert_spliced_matches "$YAML" "path: /opt/hammerdb_workload.sh" "$SCRIPT"
    assert_spliced_matches "$YAML" "path: /opt/cloudinit-hammerdb/build.tcl" "$BUILD_TCL"
    assert_spliced_matches "$YAML" "path: /opt/cloudinit-hammerdb/run.tcl" "$RUN_TCL"
    assert_spliced_matches "$YAML" "path: /etc/systemd/system/hammerdb-workload.service" "$SERVICE"
}

# ===================================================================
# JSON emission: run.tcl captures jobid; the shell builds hdb_*.json (jobs save
# is broken on HammerDB 6.1.x).
# ===================================================================

@test "HDB: run.tcl captures jobid without deprecated jobs save/runtimer" {
    grep -q 'set jobid \[vurun\]' "$RUN_TCL"
    grep -q 'VSTORM_JOBID' "$RUN_TCL"
    # No deprecated / broken command invocation (comments mentioning them are
    # fine; anchor to command position at the start of a line).
    run grep -qE '^[[:space:]]*runtimer' "$RUN_TCL"
    [ "$status" -ne 0 ]
    run grep -qE '^[[:space:]]*jobs .* save' "$RUN_TCL"
    [ "$status" -ne 0 ]
}

@test "HDB: build.tcl drops deprecated waittocomplete" {
    grep -q 'buildschema' "$BUILD_TCL"
    run grep -qE '^[[:space:]]*waittocomplete' "$BUILD_TCL"
    [ "$status" -ne 0 ]
}

@test "HDB: tcl scripts exit with the Tcl builtin, not quit" {
    # quit's TclReadLine teardown fails ("can't rename ::_unknown: command
    # doesn't exist") in headless hammerdbcli auto runs, exiting 1 after a
    # successful build/run -- which the workload script's rc guard then treats
    # as a failure. Both scripts must end with the Tcl builtin `exit`.
    grep -qE '^[[:space:]]*exit([[:space:]]|$)' "$BUILD_TCL"
    grep -qE '^[[:space:]]*exit([[:space:]]|$)' "$RUN_TCL"
    run grep -qE '^[[:space:]]*quit([[:space:]]|$)' "$BUILD_TCL"
    [ "$status" -ne 0 ]
    run grep -qE '^[[:space:]]*quit([[:space:]]|$)' "$RUN_TCL"
    [ "$status" -ne 0 ]
}

@test "HDB: workload script has valid bash syntax" {
    run bash -n "$SCRIPT"
    [ "$status" -eq 0 ]
}

@test "HDB: systemd unit is oneshot ordered after boot-timestamp" {
    grep -q 'Type=oneshot' "$SERVICE"
    grep -q 'After=.*vstorm-boot-timestamp.service' "$SERVICE"
}

# ===================================================================
# End-to-end run under mocks
# ===================================================================

# ---------------------------------------------------------------
# HDB-LAT-1: static check of run.tcl
# ---------------------------------------------------------------
@test "HDB: run.tcl sets the time profiler before loadscript" {
    local profile load
    profile=$(grep -n '^diset tpcc .*_timeprofile' "$RUN_TCL" | cut -d: -f1)
    load=$(grep -n '^loadscript' "$RUN_TCL" | cut -d: -f1)
    [[ "$profile" =~ ^[0-9]+$ && "$load" =~ ^[0-9]+$ ]]
    (( profile < load ))
}

# ---------------------------------------------------------------
# HDB-LAT-2: bash hammerdb_workload.sh
# ---------------------------------------------------------------
@test "HDB: report carries the all-VU latency summary, ignoring stale logs" {
    _hdb_prepare
    mkdir -p "$HDB_RESULTS_DIR"
    printf '>>>>> SUMMARY OF 1\n>>>>> PROC: STALE\nP99: 1.000ms\n' \
        > "$HDB_RESULTS_DIR/hdbxtprofile_old.log"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    python3 - "$HDB_RESULTS_DIR/hdb_ABC123DEF.json" <<'PY'
import json, sys
latency = json.load(open(sys.argv[1]))["latency"]
assert list(latency) == ["NEWORD"], latency
n = latency["NEWORD"]
assert (n["calls"], n["min_ms"], n["p95_ms"], n["p99_ms"], n["ratio_pct"]) == (40, 1.0, 6.0, 8.0, 40.0), n
PY
    [[ "$output" != *"no latency data"* ]]
    _hdb_cleanup
}

# ---------------------------------------------------------------
# HDB-LAT-3: HDB_MOCK_NO_PROFILE=1 bash hammerdb_workload.sh
# ---------------------------------------------------------------
@test "HDB: missing time profile warns and leaves latency null" {
    _hdb_prepare
    export HDB_MOCK_NO_PROFILE=1
    run bash "$SCRIPT"
    unset HDB_MOCK_NO_PROFILE
    [ "$status" -eq 0 ]
    [[ "$output" == *"no latency data"* ]]
    grep -q '"latency": null' "$HDB_RESULTS_DIR/hdb_ABC123DEF.json"
    _hdb_cleanup
}

# ---------------------------------------------------------------
# HDB-LAT-4: HDB_TIMEPROFILE=false bash hammerdb_workload.sh
# ---------------------------------------------------------------
@test "HDB: HDB_TIMEPROFILE=false skips latency without a warning" {
    _hdb_prepare
    export HDB_TIMEPROFILE=false
    run bash "$SCRIPT"
    unset HDB_TIMEPROFILE
    [ "$status" -eq 0 ]
    [[ "$output" != *"no latency data"* ]]
    grep -q '"latency": null' "$HDB_RESULTS_DIR/hdb_ABC123DEF.json"
    _hdb_cleanup
}

@test "HDB: run parses NOPM/TPM, writes JSON report, finishes locally without POST" {
    _hdb_prepare
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"NOPM=12345"* ]]
    [[ "$output" == *"TPM=67890"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    # The shell-side report builder (run.tcl's VSTORM_JOBID marker) produced the
    # JSON report in the results dir; result text kept for humans.
    [[ -f "$HDB_RESULTS_DIR/hdb_ABC123DEF.json" ]]
    grep -q '"jobid": "ABC123DEF"' "$HDB_RESULTS_DIR/hdb_ABC123DEF.json"
    grep -q '"nopm": 12345' "$HDB_RESULTS_DIR/hdb_ABC123DEF.json"
    grep -q '"tpm": 67890' "$HDB_RESULTS_DIR/hdb_ABC123DEF.json"
    grep -q 'System achieved 12345 NOPM' "$HDB_RESULT_TXT"
    # No RESULT_SERVER_URL -> no canonical payload built.
    [[ ! -f "$HDB_RESULTS_DIR/tproc-c-payload.json" ]]
    _hdb_cleanup
}

@test "HDB: build guard accepts the 6.0+ completion marker without 'schema complete'" {
    _hdb_prepare
    export HDB_MOCK_BUILD_OUT="Vuser 1:ALL VIRTUAL USERS COMPLETE"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: build guard does not abort on benign 'error' text in the log" {
    _hdb_prepare
    export HDB_MOCK_BUILD_OUT=$'Vuser 1:Schema complete\nVuser 1:0 errors reported'
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: builds canonical result payload and spools when collector unreachable" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbtest"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"POST failed"* || "$output" == *"Collector unreachable"* ]]
    local payload="$HDB_RESULTS_DIR/tproc-c-payload.json"
    [[ -f "$payload" ]]
    grep -q '"record_type": "result"' "$payload"
    grep -q '"workload_kind": "hammerdb"' "$payload"
    grep -q '"batch_id": "hdbtest"' "$payload"
    grep -q '"nopm": 12345' "$payload"
    grep -q '"tpm": 67890' "$payload"
    grep -qF "\"kernel_version\": \"$(uname -r)\"" "$payload"
    grep -qE '"os_release": "[^"]+"' "$payload"
    # The generated hdb_*.json report is embedded as a non-null object.
    grep -q '"hammerdb_report": {' "$payload"
    grep -q '"jobid": "ABC123DEF"' "$payload"
    # Spooled under a unique per-run name, not the shared JOB_NAME path.
    [[ -n "$(ls "$HDB_RESULTS_DIR"/pending/*.json 2>/dev/null)" ]]
    [[ ! -f "$HDB_RESULTS_DIR/pending/tproc-c-payload.json" ]]
    _hdb_cleanup
}

# Verifies `bash "$SCRIPT"` prefers RESULT_SYSTEM_INFO_FILE over re-deriving
# OS/kernel info itself.
@test "HDB: reads OS release and kernel version from an existing system info file" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbsysinfo"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    export RESULT_SYSTEM_INFO_FILE="$_HDB_WORK/vstorm-system-info.txt"
    # Pre-seed as vstorm-boot-timestamp.service would at boot, with values that
    # cannot match the real host, proving the script reads the file instead of
    # re-deriving via /etc/os-release / uname -r.
    printf 'OS_RELEASE=Fake Linux 9 (Test)\nKERNEL_VERSION=9.9.9-fake\n' > "$RESULT_SYSTEM_INFO_FILE"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    local payload="$HDB_RESULTS_DIR/tproc-c-payload.json"
    [[ -f "$payload" ]]
    grep -qF '"os_release": "Fake Linux 9 (Test)"' "$payload"
    grep -qF '"kernel_version": "9.9.9-fake"' "$payload"
    _hdb_cleanup
}

@test "HDB: failed rebuild clears the stale marker so the next run rebuilds" {
    _hdb_prepare
    # Marker claims the 4-warehouse schema is already built.
    printf 'db=pg warehouses=4\n' > "$HDB_BUILD_MARKER"
    # Force a rebuild (config changed to 20) whose build log fails validation.
    export HDB_WAREHOUSES=20
    export HDB_MOCK_BUILD_OUT="Vuser 1:fatal error during build"
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"did not complete cleanly"* ]]
    # Marker removed before DROP, so reverting to warehouses=4 cannot skip the build.
    [[ ! -f "$HDB_BUILD_MARKER" ]]
    _hdb_cleanup
}

@test "HDB: build guard rejects FINISHED FAILED even with a completion marker" {
    _hdb_prepare
    # A vuser can abort yet still print the completion marker; FINISHED FAILED
    # must override the marker so a broken schema is not trusted.
    export HDB_MOCK_BUILD_OUT=$'Vuser 1:ALL VIRTUAL USERS COMPLETE\nVuser 1:FINISHED FAILED'
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"did not complete cleanly"* ]]
    _hdb_cleanup
}

@test "HDB: run treats FINISHED FAILED as a failure despite a zero exit" {
    _hdb_prepare
    # hammerdbcli exits 0 (mock) but a vuser reports FINISHED FAILED in the run
    # output, so the run must be recorded as a failure.
    export HDB_MOCK_RUN_EXTRA="Vuser 1:FINISHED FAILED"
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"HammerDB run finished (rc=1"* ]]
    _hdb_cleanup
}

@test "HDB: build failure reports a terminal error status to the collector" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbtest"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    export HDB_MOCK_BUILD_OUT="Vuser 1:fatal error during build"
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    # An error heartbeat is emitted (POST attempted) so the VM isn't stuck "running".
    [[ "$output" == *"Agent heartbeat (error)"* ]]
    _hdb_cleanup
}

@test "HDB: a crashed build (nonzero exit, clean-looking log) still reports an error" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbtest"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    # hammerdbcli exits nonzero but its log still shows the completion marker.
    # Under `set -o pipefail` the `| tee` pipeline would trip errexit and abort
    # before the guard; capturing the status must instead let the guard fire the
    # error heartbeat so the VM isn't stuck "running".
    export HDB_MOCK_BUILD_EXIT=3
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"did not complete cleanly"* ]]
    [[ "$output" == *"Agent heartbeat (error)"* ]]
    _hdb_cleanup
}

# ===================================================================
# Dedicated DB disk: HDB_DATA_DISK runs PGDATA on its own block volume
# ===================================================================

@test "HDB: no data disk with HDB_ALLOW_ROOT_DISK=1 -- datadir stays on the root filesystem" {
    _hdb_prepare                       # opts into the root disk (sets HDB_ALLOW_ROOT_DISK=1)
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    # Opt-in warning, and the disk-prep path is skipped entirely.
    [[ "$output" == *"HDB_ALLOW_ROOT_DISK=1"* && "$output" == *"root filesystem"* ]]
    [[ "$output" != *"dedicated DB disk"* ]]
    [[ "$output" != *"MOCK mkfs"* ]]
    [[ "$output" != *"MOCK mount"* ]]
    _hdb_cleanup
}

@test "HDB: refuses to run on the root disk without opt-in (mirrors fio)" {
    _hdb_prepare
    unset HDB_ALLOW_ROOT_DISK          # no data disk and no opt-in: must refuse
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"no data disk for"* ]]
    [[ "$output" == *"HDB_ALLOW_ROOT_DISK=1"* ]]
    # Refuses BEFORE initializing the database.
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    _hdb_cleanup
}

@test "HDB: blank data disk is formatted, mounted at PGDATA's parent, then the run proceeds" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export HDB_MOCK_BLKID_EXIT=1   # no existing filesystem -> format
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Using dedicated DB disk /dev/vdb for"* ]]
    [[ "$output" == *"Formatting data disk /dev/vdb as xfs"* ]]
    [[ "$output" == *"MOCK mkfs.xfs /dev/vdb"* ]]
    # Mounted at PGDATA's PARENT (not PGDATA itself): PGDATA is a subdirectory, so an
    # ext4 lost+found at the fs root can't make the data dir non-empty for initdb.
    [[ "$output" == *"MOCK mount /dev/vdb $_HDB_WORK"* ]]
    [[ "$output" != *"MOCK mount /dev/vdb $PGDATA"* ]]
    [[ -d "$PGDATA" ]]
    # The benchmark still runs end-to-end after the disk is prepared.
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: a pre-formatted data disk is mounted without reformat (reboot-safe)" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export HDB_MOCK_BLKID_EXIT=0   # existing filesystem -> do NOT format
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"already has a filesystem; mounting without reformat"* ]]
    [[ "$output" != *"MOCK mkfs"* ]]
    [[ "$output" == *"MOCK mount /dev/vdb $_HDB_WORK"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: an already-mounted disk from the configured device is not remounted" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export HDB_MOCK_MOUNTPOINT_EXIT=0    # mount point is already mounted
    export HDB_MOCK_FINDMNT_SRC=/dev/vdb # ...from the configured device
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"already mounted from /dev/vdb; leaving it mounted"* ]]
    [[ "$output" != *"MOCK mount"* ]]
    [[ "$output" != *"MOCK mkfs"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: a by-id HDB_DATA_DISK matches the canonical findmnt source on reboot" {
    # Reboot scenario in the recommended setup: HDB_DATA_DISK is a by-id symlink
    # (what vstorm injects), but findmnt reports the canonical kernel node. The guard
    # must resolve both and recognize them as the same disk -- not abort. Use a real
    # symlink so readlink -f actually canonicalizes it.
    _hdb_prepare
    printf '' > "$_HDB_WORK/vdb"                       # stand-in canonical device node
    ln -s "$_HDB_WORK/vdb" "$_HDB_WORK/by-id-vstormdata"
    export HDB_DATA_DISK="$_HDB_WORK/by-id-vstormdata" # by-id symlink
    export HDB_MOCK_MOUNTPOINT_EXIT=0                  # already mounted
    export HDB_MOCK_FINDMNT_SRC="$_HDB_WORK/vdb"       # ...reported as the canonical node
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"already mounted from $_HDB_WORK/by-id-vstormdata; leaving it mounted"* ]]
    [[ "$output" != *"aborting"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: an existing mount from a DIFFERENT device aborts before initdb" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export HDB_MOCK_MOUNTPOINT_EXIT=0    # mount point is already mounted
    export HDB_MOCK_FINDMNT_SRC=/dev/vdc # ...but from the WRONG device
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"mounted from '/dev/vdc', not /dev/vdb; aborting"* ]]
    # Must not format the configured disk or reach DB init when the mount is wrong.
    [[ "$output" != *"MOCK mkfs"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: a non-block HDB_DATA_DISK aborts before touching the database" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/nope
    export HDB_MOCK_LSBLK_EXIT=1   # not a usable block device
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"is not a usable block device"* ]]
    # Never proceeds to format or run.
    [[ "$output" != *"MOCK mkfs"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: a mkfs failure aborts before initdb (errexit is off inside the function)" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export HDB_MOCK_BLKID_EXIT=1   # blank -> will format
    export HDB_MOCK_MKFS_EXIT=1    # ...and the format fails
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    # Prep failure is propagated: error heartbeat fired, DB init never ran.
    [[ "$output" != *"MOCK mount"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: a mount failure aborts before initdb" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export HDB_MOCK_BLKID_EXIT=0   # pre-formatted -> skip mkfs, go straight to mount
    export HDB_MOCK_MOUNT_EXIT=1   # ...and the mount fails
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: HDB_DATA_DISK defaults to VSTORM_DATA_DISK (vstorm's injected by-id path)" {
    _hdb_prepare
    # No explicit HDB_DATA_DISK; vstorm injects VSTORM_DATA_DISK for --data-disk-size.
    export VSTORM_DATA_DISK=/dev/disk/by-id/virtio-vstormdata
    export HDB_MOCK_BLKID_EXIT=1   # blank -> format
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Using dedicated DB disk /dev/disk/by-id/virtio-vstormdata"* ]]
    [[ "$output" == *"MOCK mount /dev/disk/by-id/virtio-vstormdata $_HDB_WORK"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: explicit HDB_DATA_DISK overrides VSTORM_DATA_DISK" {
    _hdb_prepare
    export HDB_DATA_DISK=/dev/vdb
    export VSTORM_DATA_DISK=/dev/disk/by-id/virtio-vstormdata
    export HDB_MOCK_BLKID_EXIT=0   # pre-formatted
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Using dedicated DB disk /dev/vdb"* ]]
    [[ "$output" != *"virtio-vstormdata"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

# ===================================================================
# MySQL / MariaDB engine init (mocked mysqld / mysql / install-db)
# ===================================================================

@test "HDB: mysql init writes datadir cnf and native-password SQL (MySQL 8.0)" {
    _hdb_prepare
    export HDB_DB=mysql
    # Nondefault datadir with no data disk: the cnf must still be written so the
    # server runs against the requested directory.
    export MYSQL_DATADIR="$_HDB_WORK/mysql-data"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK mysqld --initialize-insecure --datadir=$MYSQL_DATADIR --user=mysql"* ]]
    [[ "$output" == *"MOCK systemctl enable --now mysqld"* ]]
    [[ -f "$HDB_MYSQL_CNF_DIR/vstorm-datadir.cnf" ]]
    grep -q '^\[mysqld\]$' "$HDB_MYSQL_CNF_DIR/vstorm-datadir.cnf"
    grep -q "^datadir=$MYSQL_DATADIR$" "$HDB_MYSQL_CNF_DIR/vstorm-datadir.cnf"
    # 8.0 has the plugin enabled by default: no auth cnf, WITH clause in the SQL.
    [[ ! -f "$HDB_MYSQL_CNF_DIR/vstorm-auth.cnf" ]]
    [[ "$output" == *"IDENTIFIED WITH mysql_native_password BY 'mysql'"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: mysql default datadir writes no datadir cnf" {
    _hdb_prepare
    export HDB_DB=mysql
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    # Package-default /var/lib/mysql needs no drop-in; the server config is untouched.
    [[ ! -f "$HDB_MYSQL_CNF_DIR/vstorm-datadir.cnf" ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: mysql 8.4 enables mysql_native_password via cnf before start" {
    _hdb_prepare
    export HDB_DB=mysql
    export HDB_MOCK_MYSQLD_VERSION="mysqld  Ver 8.4.5 for Linux"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    # 8.4 ships the plugin disabled by default: the cnf must enable it or the
    # ALTER USER fails with error 1524 and init aborts.
    [[ -f "$HDB_MYSQL_CNF_DIR/vstorm-auth.cnf" ]]
    grep -q '^\[mysqld\]$' "$HDB_MYSQL_CNF_DIR/vstorm-auth.cnf"
    grep -q '^mysql_native_password=ON$' "$HDB_MYSQL_CNF_DIR/vstorm-auth.cnf"
    [[ "$output" == *"IDENTIFIED WITH mysql_native_password BY 'mysql'"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: mysql 9.x drops the native-password clause (plugin removed)" {
    _hdb_prepare
    export HDB_DB=mysql
    export HDB_MOCK_MYSQLD_VERSION="mysqld  Ver 9.1.0 for Linux"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ ! -f "$HDB_MYSQL_CNF_DIR/vstorm-auth.cnf" ]]
    # No WITH clause anywhere: 9.x removed the plugin, so the default auth is used.
    [[ "$output" != *"mysql_native_password"* ]]
    [[ "$output" == *"IDENTIFIED"*"BY 'mysql'"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: mysql auth SQL failure aborts the run" {
    _hdb_prepare
    export HDB_DB=mysql
    export HDB_MOCK_MYSQL_EXIT=1
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"MOCK mysql -u root -pmysql"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: a failed DB init reports a terminal error status to the collector" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbtest"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    export HDB_DB=mysql
    export HDB_MOCK_MYSQL_EXIT=1
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    # The init failure posts an error heartbeat so the VM isn't stuck "running".
    [[ "$output" == *"Agent heartbeat (error)"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: maria init installs db, writes datadir cnf, starts mariadb unit" {
    _hdb_prepare
    export HDB_DB=maria
    export MARIADB_DATADIR="$_HDB_WORK/maria-data"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK mysql_install_db --datadir=$MARIADB_DATADIR --user=mysql"* ]]
    [[ "$output" == *"MOCK systemctl enable --now mariadb"* ]]
    [[ -f "$HDB_MYSQL_CNF_DIR/vstorm-datadir.cnf" ]]
    grep -q "^datadir=$MARIADB_DATADIR$" "$HDB_MYSQL_CNF_DIR/vstorm-datadir.cnf"
    # MariaDB: native password is the default -- no WITH clause in the SQL.
    [[ "$output" != *"IDENTIFIED WITH"* ]]
    [[ "$output" == *"IDENTIFIED"*"BY 'maria'"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: maria falls back to the mysqld unit when mariadb is absent" {
    _hdb_prepare
    export HDB_DB=maria
    export MARIADB_DATADIR="$_HDB_WORK/maria-data"
    # No mariadb unit on the guest (list-unit-files prints nothing): the
    # mysql-named unit must be started instead.
    export HDB_MOCK_SYSTEMCTL_SILENT_LIST=1
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK systemctl enable --now mysqld"* ]]
    [[ "$output" != *"MOCK systemctl enable --now mariadb"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: mariadb-install-db failure aborts the run" {
    _hdb_prepare
    export HDB_DB=maria
    export MARIADB_DATADIR="$_HDB_WORK/maria-data"
    export HDB_MOCK_INSTALLDB_EXIT=1
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"MOCK mysql_install_db"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

# ===================================================================
# PostgreSQL tuning: HDB_PG_SHARED_BUFFERS / _EFFECTIVE_CACHE_SIZE and the parallel-worker limits
# ===================================================================

@test "HDB: HDB_PG_SHARED_BUFFERS writes shared_buffers to postgresql.auto.conf before the start" {
    _hdb_prepare
    export HDB_PG_SHARED_BUFFERS=2GB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "shared_buffers = '2GB'" "$PGDATA/postgresql.auto.conf"
    ! grep -q effective_cache_size "$PGDATA/postgresql.auto.conf"
    [[ "$output" == *"PostgreSQL tuning settings in effect:"* ]]
    [[ "$output" == *"MOCK systemctl enable --now postgresql"* ]]
    [[ "$output" == *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: result payload records the HDB_PG_* tuning that was set and nulls the rest" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbpgtune" RESULT_RETRY=1 RESULT_TIMEOUT=1
    export HDB_PG_SHARED_BUFFERS=2GB HDB_PG_MAX_CONNECTIONS=200 HDB_PG_JIT=off
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    local payload="$HDB_RESULTS_DIR/tproc-c-payload.json"
    grep -q '"HDB_PG_SHARED_BUFFERS": "2GB"' "$payload"
    grep -q '"HDB_PG_MAX_CONNECTIONS": "200"' "$payload"
    grep -q '"HDB_PG_JIT": "off"' "$payload"
    # Settings left unset are still listed, as null (engine default).
    grep -q '"HDB_PG_WORK_MEM": null' "$payload"
    _hdb_cleanup
}

@test "HDB: result payload carries the live pg_settings (defaults included) as pg_effective" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbpgeff" RESULT_RETRY=1 RESULT_TIMEOUT=1
    export HDB_MOCK_PG_SETTINGS=$'shared_buffers|16384|8kB|configuration file\njit|on||default'
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    local payload="$HDB_RESULTS_DIR/tproc-c-payload.json"
    python3 - "$payload" << 'PY'
import json, sys
eff = json.load(open(sys.argv[1]))["pg_effective"]
assert eff["shared_buffers"] == {"value": "16384", "unit": "8kB", "source": "configuration file"}, eff
assert eff["jit"] == {"value": "on", "unit": None, "source": "default"}, eff
PY
    _hdb_cleanup
}

@test "HDB: pg_effective is omitted when the pg_settings query returns nothing" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbpgnoeff" RESULT_RETRY=1 RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    ! grep -q pg_effective "$HDB_RESULTS_DIR/tproc-c-payload.json"
    _hdb_cleanup
}

@test "HDB: result payload lists every HDB_PG_* tunable as null when no tuning is set" {
    _hdb_prepare
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="hdbpgnone" RESULT_RETRY=1 RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    local entry var
    for entry in $(sed -n 's/^\t\([a-z_]*:HDB_PG_[A-Z_]*:[a-z]*\)$/\1/p' "$SCRIPT"); do
        var="${entry#*:}"; var="${var%%:*}"
        grep -q "\"$var\": null" "$HDB_RESULTS_DIR/tproc-c-payload.json" || { echo "missing $var"; return 1; }
    done
    _hdb_cleanup
}

@test "HDB: no HDB_PG_* memory vars leaves postgresql.auto.conf untouched" {
    _hdb_prepare
    unset HDB_PG_SHARED_BUFFERS HDB_PG_EFFECTIVE_CACHE_SIZE
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ ! -e "$PGDATA/postgresql.auto.conf" ]]
    [[ "$output" != *"PostgreSQL tuning settings in effect"* ]]
    _hdb_cleanup
}

@test "HDB: rerun replaces stale vstorm values, drops unset keys, keeps unrelated settings" {
    _hdb_prepare
    printf "# managed\nrandom_page_cost = 1.1\nshared_buffers = '1kB'\neffective_cache_size = '1GB'\n" \
        > "$PGDATA/postgresql.auto.conf"
    export HDB_PG_SHARED_BUFFERS=1GB      # effective_cache_size no longer requested
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "random_page_cost = 1.1" "$PGDATA/postgresql.auto.conf"
    grep -qx "# managed" "$PGDATA/postgresql.auto.conf"
    grep -qx "shared_buffers = '1GB'" "$PGDATA/postgresql.auto.conf"
    [ "$(grep -c '^shared_buffers' "$PGDATA/postgresql.auto.conf")" -eq 1 ]
    ! grep -q effective_cache_size "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: shared_buffers upper bound is inclusive at 8589934587kB; one more aborts" {
    _hdb_prepare
    export HDB_PG_SHARED_BUFFERS=8589934587kB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    export HDB_PG_SHARED_BUFFERS=8589934588kB
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"invalid HDB_PG_SHARED_BUFFERS=8589934588kB"* ]]
    _hdb_cleanup
}

@test "HDB: postgresql.auto.conf is replaced via rename and leaves no temp file" {
    _hdb_prepare
    printf "random_page_cost = 1.1\n" > "$PGDATA/postgresql.auto.conf"
    ino_before=$(stat -c %i "$PGDATA/postgresql.auto.conf")
    export HDB_PG_SHARED_BUFFERS=1GB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(stat -c %i "$PGDATA/postgresql.auto.conf")" != "$ino_before" ]
    grep -qx "shared_buffers = '1GB'" "$PGDATA/postgresql.auto.conf"
    [ -z "$(ls "$PGDATA" | grep 'postgresql.auto.conf.')" ]
    _hdb_cleanup
}

@test "HDB: a changed setting restarts an already-running PostgreSQL" {
    _hdb_prepare
    export HDB_PG_SHARED_BUFFERS=1GB HDB_MOCK_ACTIVE_EXIT=0
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK systemctl restart postgresql"* ]]
    [[ "$output" != *"MOCK systemctl enable --now postgresql"* ]]
    _hdb_cleanup
}

@test "HDB: a retry after a failed restart still restarts, then clears the marker" {
    _hdb_prepare
    export HDB_PG_SHARED_BUFFERS=1GB HDB_MOCK_ACTIVE_EXIT=0 HDB_MOCK_SYSTEMCTL_EXIT=1
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [ -e "$PGDATA/vstorm-pg-restart-pending" ]
    # Rerun: file already holds the value, but the restart never happened.
    export HDB_MOCK_SYSTEMCTL_EXIT=0
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK systemctl restart postgresql"* ]]
    [ ! -e "$PGDATA/vstorm-pg-restart-pending" ]
    _hdb_cleanup
}

@test "HDB: an unchanged setting does not restart a running PostgreSQL" {
    _hdb_prepare
    printf "shared_buffers = '1GB'\n" > "$PGDATA/postgresql.auto.conf"
    export HDB_PG_SHARED_BUFFERS=1GB HDB_MOCK_ACTIVE_EXIT=0
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" != *"MOCK systemctl restart postgresql"* ]]
    [[ "$output" == *"MOCK systemctl enable --now postgresql"* ]]
    _hdb_cleanup
}

@test "HDB: malformed HDB_PG_SHARED_BUFFERS aborts before initdb" {
    _hdb_prepare
    export HDB_PG_SHARED_BUFFERS=2G
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"invalid HDB_PG_SHARED_BUFFERS=2G"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    [[ "$output" != *"HammerDB run finished"* ]]
    _hdb_cleanup
}

@test "HDB: HDB_PG_* settings are ignored with a warning for non-pg engines" {
    _hdb_prepare
    export HDB_DB=mysql MYSQL_DATADIR="$_HDB_WORK/mysql-data"
    export HDB_PG_SHARED_BUFFERS=1GB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"HDB_PG_* settings only apply to HDB_DB=pg"* ]]
    [[ ! -e "$PGDATA/postgresql.auto.conf" ]]
    _hdb_cleanup
}

@test "HDB: parallel-worker env vars write integer settings to postgresql.auto.conf" {
    _hdb_prepare
    export HDB_PG_MAX_WORKER_PROCESSES=16 HDB_PG_MAX_PARALLEL_WORKERS=12
    export HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER=4 HDB_PG_MAX_PARALLEL_MAINTENANCE_WORKERS=0
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "max_worker_processes = 16" "$PGDATA/postgresql.auto.conf"
    grep -qx "max_parallel_workers = 12" "$PGDATA/postgresql.auto.conf"
    grep -qx "max_parallel_workers_per_gather = 4" "$PGDATA/postgresql.auto.conf"
    # 0 is valid (it disables parallel maintenance) and must be written, not skipped.
    grep -qx "max_parallel_maintenance_workers = 0" "$PGDATA/postgresql.auto.conf"
    [[ "$output" != *"exceeds"* ]]
    [[ "$output" == *"PostgreSQL tuning settings in effect:"* ]]
    _hdb_cleanup
}

@test "HDB: a zero-padded integer is normalised, not read as octal" {
    _hdb_prepare
    export HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER=08
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "max_parallel_workers_per_gather = 8" "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: a non-integer parallel setting aborts before initdb" {
    _hdb_prepare
    local bad
    for bad in 2.5 -1 four 2GB; do
        export HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER="$bad"
        run bash "$SCRIPT"
        [ "$status" -ne 0 ] || { echo "accepted: $bad"; return 1; }
        [[ "$output" == *"invalid HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER=$bad"* ]]
        [[ "$output" != *"MOCK postgresql-setup"* ]]
    done
    _hdb_cleanup
}

@test "HDB: parallel limits above the worker pool warn but still run" {
    _hdb_prepare
    # max_parallel_workers above max_worker_processes, and per_gather above both.
    export HDB_PG_MAX_WORKER_PROCESSES=4 HDB_PG_MAX_PARALLEL_WORKERS=6
    export HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER=5
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"HDB_PG_MAX_PARALLEL_WORKERS=6 exceeds max_worker_processes=4"* ]]
    [[ "$output" == *"max_parallel_workers_per_gather=5 exceeds the available parallel worker pool"* ]]
    grep -qx "max_parallel_workers_per_gather = 5" "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: per_gather above the default pool of 8 warns even when the pool is not set" {
    _hdb_prepare
    export HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER=12
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"max_parallel_workers_per_gather=12 exceeds"* ]]
    _hdb_cleanup
}

@test "HDB: changing max_worker_processes restarts a running PostgreSQL (start-only setting)" {
    _hdb_prepare
    export HDB_PG_MAX_WORKER_PROCESSES=16 HDB_MOCK_ACTIVE_EXIT=0
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK systemctl restart postgresql"* ]]
    _hdb_cleanup
}

@test "HDB: memory and parallel settings coexist and a rerun removes only the dropped ones" {
    _hdb_prepare
    printf "random_page_cost = 1.1\nmax_parallel_workers = 3\nmax_worker_processes = 3\n" > "$PGDATA/postgresql.auto.conf"
    export HDB_PG_SHARED_BUFFERS=1GB HDB_PG_MAX_PARALLEL_WORKERS=6
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "random_page_cost = 1.1" "$PGDATA/postgresql.auto.conf"
    grep -qx "shared_buffers = '1GB'" "$PGDATA/postgresql.auto.conf"
    grep -qx "max_parallel_workers = 6" "$PGDATA/postgresql.auto.conf"
    ! grep -q max_worker_processes "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: work_mem and maintenance_work_mem are written as given" {
    _hdb_prepare
    export HDB_PG_WORK_MEM=64MB HDB_PG_MAINTENANCE_WORK_MEM=512MB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "work_mem = '64MB'" "$PGDATA/postgresql.auto.conf"
    grep -qx "maintenance_work_mem = '512MB'" "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: max_connections and autovacuum_max_workers are written as integers" {
    _hdb_prepare
    export HDB_PG_MAX_CONNECTIONS=200 HDB_PG_AUTOVACUUM_MAX_WORKERS=5
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "max_connections = 200" "$PGDATA/postgresql.auto.conf"
    grep -qx "autovacuum_max_workers = 5" "$PGDATA/postgresql.auto.conf"
    [[ "$output" != *"below HDB_VU"* ]]
    _hdb_cleanup
}

@test "HDB: max_connections of 0 aborts; one below HDB_VU warns but runs" {
    _hdb_prepare
    export HDB_PG_MAX_CONNECTIONS=0
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"must be at least 1"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    export HDB_PG_MAX_CONNECTIONS=4 HDB_VU=8
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"HDB_PG_MAX_CONNECTIONS=4 is below HDB_VU=8"* ]]
    grep -qx "max_connections = 4" "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: ten-digit kB sizes convert; huge TB sizes still abort" {
    _hdb_prepare
    export HDB_PG_EFFECTIVE_CACHE_SIZE=1073741824kB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "effective_cache_size = '1073741824kB'" "$PGDATA/postgresql.auto.conf"
    export HDB_PG_EFFECTIVE_CACHE_SIZE=9999999999TB
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"invalid HDB_PG_EFFECTIVE_CACHE_SIZE=9999999999TB"* ]]
    _hdb_cleanup
}

@test "HDB: combined backend allocation above PostgreSQL's limit aborts; zero workers is fine" {
    _hdb_prepare
    export HDB_PG_MAX_WORKER_PROCESSES=262143
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"exceeds PostgreSQL's limit of 262143"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    export HDB_PG_MAX_WORKER_PROCESSES=0
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "max_worker_processes = 0" "$PGDATA/postgresql.auto.conf"
    _hdb_cleanup
}

@test "HDB: the restart marker exists even if writing the config is interrupted" {
    _hdb_prepare
    : > "$PGDATA/postgresql.auto.conf"
    chmod 444 "$PGDATA/postgresql.auto.conf"
    export HDB_PG_SHARED_BUFFERS=1GB
    run bash "$SCRIPT"
    chmod 644 "$PGDATA/postgresql.auto.conf"
    [ "$status" -ne 0 ] || skip "write succeeded (running as root)"
    [ -e "$PGDATA/vstorm-pg-restart-pending" ]
    _hdb_cleanup
}

@test "HDB: max_connections of 1-3 aborts before initdb (reserved superuser slots)" {
    _hdb_prepare
    local n
    for n in 1 2 3; do
        export HDB_PG_MAX_CONNECTIONS=$n
        run bash "$SCRIPT"
        [ "$status" -ne 0 ]
        [[ "$output" == *"invalid HDB_PG_MAX_CONNECTIONS=$n"* ]]
        [[ "$output" != *"MOCK postgresql-setup"* ]]
    done
    _hdb_cleanup
}

@test "HDB: out-of-range counts and sizes abort; boundaries and 08 are accepted" {
    _hdb_prepare
    local bad
    for bad in 1025 99999999999999999999 18446744073709551624; do
        export HDB_PG_MAX_PARALLEL_WORKERS="$bad"
        run bash "$SCRIPT"
        [ "$status" -ne 0 ] || { echo "accepted workers: $bad"; return 1; }
        [[ "$output" == *"invalid HDB_PG_MAX_PARALLEL_WORKERS=$bad"* ]]
    done
    export HDB_PG_MAX_PARALLEL_WORKERS=08
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -qx "max_parallel_workers = 8" "$PGDATA/postgresql.auto.conf"
    unset HDB_PG_MAX_PARALLEL_WORKERS
    for bad in 63kB 99999999999TB 3TB; do
        export HDB_PG_WORK_MEM="$bad"
        run bash "$SCRIPT"
        [ "$status" -ne 0 ] || { echo "accepted work_mem: $bad"; return 1; }
        [[ "$output" == *"invalid HDB_PG_WORK_MEM=$bad"* ]]
        [[ "$output" != *"MOCK postgresql-setup"* ]]
    done
    export HDB_PG_WORK_MEM=64kB HDB_PG_MAINTENANCE_WORK_MEM=1MB HDB_PG_SHARED_BUFFERS=128kB
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    export HDB_PG_MAINTENANCE_WORK_MEM=1023kB
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    _hdb_cleanup
}

@test "HDB: HDB_PG_JIT accepts on/off/true/false in any case and rejects anything else" {
    _hdb_prepare
    local v want
    for v in on:on OFF:off True:on false:off; do
        export HDB_PG_JIT="${v%%:*}"
        want="${v##*:}"
        run bash "$SCRIPT"
        [ "$status" -eq 0 ]
        grep -qx "jit = '$want'" "$PGDATA/postgresql.auto.conf"
    done
    export HDB_PG_JIT=maybe
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"invalid HDB_PG_JIT=maybe (want on or off)"* ]]
    _hdb_cleanup
}

@test "HDB: every HDB_PG_* variable is registered in PG_TUNABLES and documented" {
    local entry
    for entry in shared_buffers:HDB_PG_SHARED_BUFFERS:mem \
        effective_cache_size:HDB_PG_EFFECTIVE_CACHE_SIZE:mem \
        work_mem:HDB_PG_WORK_MEM:mem \
        maintenance_work_mem:HDB_PG_MAINTENANCE_WORK_MEM:mem \
        max_connections:HDB_PG_MAX_CONNECTIONS:int \
        autovacuum_max_workers:HDB_PG_AUTOVACUUM_MAX_WORKERS:int \
        jit:HDB_PG_JIT:bool \
        max_worker_processes:HDB_PG_MAX_WORKER_PROCESSES:int \
        max_parallel_workers:HDB_PG_MAX_PARALLEL_WORKERS:int \
        max_parallel_workers_per_gather:HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER:int \
        max_parallel_maintenance_workers:HDB_PG_MAX_PARALLEL_MAINTENANCE_WORKERS:int; do
        grep -qxF "	$entry" "$SCRIPT" || { echo "missing $entry"; return 1; }
        # ...and in both user-facing tuning tables, so the docs cannot drift.
        local var="${entry#*:}"; var="${var%%:*}"
        grep -qF "\`$var\`" docs/hammerdb-tuning.md || { echo "undocumented in tuning doc: $var"; return 1; }
        grep -qF "\`$var\`" docs/cloud-init-hammerdb-workload.md || { echo "undocumented in workload doc: $var"; return 1; }
    done
}

@test "HDB: sizes need a whole number plus kB/MB/GB/TB; percentages and bare numbers abort" {
    _hdb_prepare
    local bad
    for bad in "" 2 2gb 2G 0GB 25% 1.5GB -1GB abc "2 GB"; do
        [[ -n "$bad" ]] || continue         # empty means unset, covered elsewhere
        export HDB_PG_WORK_MEM="$bad"
        run bash "$SCRIPT"
        [ "$status" -ne 0 ] || { echo "accepted: '$bad'"; return 1; }
        [[ "$output" == *"invalid HDB_PG_WORK_MEM=$bad"* ]]
        [[ "$output" != *"MOCK postgresql-setup"* ]]
    done
    for good in 64kB 64MB 1GB 1TB; do
        export HDB_PG_WORK_MEM="$good"
        run bash "$SCRIPT"
        [ "$status" -eq 0 ] || { echo "rejected: $good"; return 1; }
        grep -qx "work_mem = '$good'" "$PGDATA/postgresql.auto.conf"
    done
    _hdb_cleanup
}

@test "HDB: autovacuum_max_workers of 0 aborts before initdb (the server would not start)" {
    _hdb_prepare
    export HDB_PG_AUTOVACUUM_MAX_WORKERS=0
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"invalid HDB_PG_AUTOVACUUM_MAX_WORKERS=0 (must be at least 1)"* ]]
    [[ "$output" != *"MOCK postgresql-setup"* ]]
    _hdb_cleanup
}

# ===================================================================
# SQL Server (HDB_DB=mssql)
# ===================================================================

# Mock mssql-conf and sqlcmd in a per-test dir. sqlcmd logs its query;
# HDB_MOCK_SQLCMD_EXIT makes every login fail.
_hdb_prepare_mssql() {
    _hdb_prepare
    export HDB_DB=mssql
    export MSSQL_DIR="$_HDB_WORK/mssql"
    export HDB_MSSQL_TOOLS_DIR="$_HDB_WORK/tools"
    export HDB_MSSQL_CONF="$HDB_MSSQL_TOOLS_DIR/mssql-conf"
    export HDB_MEMINFO="$_HDB_WORK/meminfo"
    export HDB_MSSQL_WAIT=1
    printf 'MemTotal:       8388608 kB\n' > "$HDB_MEMINFO"
    mkdir -p "$HDB_MSSQL_TOOLS_DIR"
    printf '#!/bin/bash\necho "MOCK mssql-conf $* pid=${MSSQL_PID:-} eula=${ACCEPT_EULA:-}"\n' \
        > "$HDB_MSSQL_CONF"
    cat > "$HDB_MSSQL_TOOLS_DIR/sqlcmd" << 'MOCKEOF'
#!/bin/bash
# The settings query is the only one run with -h; answer it like sqlcmd would.
if [[ "$*" == *" -h -1 "* ]]; then
    printf 'max degree of parallelism|4\ntempdb data files|1\n'
    exit 0
fi
echo "MOCK sqlcmd $*"
exit "${HDB_MOCK_SQLCMD_EXIT:-0}"
MOCKEOF
    chmod +x "$HDB_MSSQL_TOOLS_DIR"/*
    unset HDB_MSSQL_ACCEPT_EULA HDB_MSSQL_SA_PASSWORD HDB_MSSQL_PID HDB_MSSQL_MEMORY_MB HDB_DATA_MOUNT
}

_hdb_cleanup_mssql() {
    unset HDB_DB HDB_MOCK_SQLCMD_EXIT "${!HDB_MSSQL_@}"
    _hdb_cleanup
}

# HDB-MSSQL-1: HDB_DB=mssql ./hammerdb_workload.sh
@test "HDB: mssql first boot configures the server, caps memory and runs" {
    _hdb_prepare_mssql
    # The payload is only built for a collector; this one is unreachable.
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results" RESULT_RETRY=1
    run bash "$SCRIPT"
    unset RESULT_SERVER_URL RESULT_RETRY
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK mssql-conf -n setup pid=EnterpriseDeveloper eula=Y"* ]]
    # 60% of 8 GiB.
    [[ "$output" == *"MOCK mssql-conf set memory.memorylimitmb 4915"* ]]
    [[ "$output" == *"MOCK systemctl restart mssql-server"* ]]
    [[ "$output" == *"DROP DATABASE tpcc"* ]]
    grep -q '"HDB_MSSQL_MEMORY_MB": "4915"' "$HDB_RESULTS_DIR/tproc-c-payload.json"
    run grep -q 'Vstorm-Hdb-1' "$HDB_RESULTS_DIR/tproc-c-payload.json"
    [ "$status" -ne 0 ]
    _hdb_cleanup_mssql
}

# HDB-MSSQL-2: HDB_DB=mssql HDB_MSSQL_MEMORY_MB=3000, server already configured
@test "HDB: mssql skips setup when master.mdf exists and honours the memory cap" {
    _hdb_prepare_mssql
    mkdir -p "$MSSQL_DIR/data" && touch "$MSSQL_DIR/data/master.mdf"
    export HDB_MSSQL_MEMORY_MB=3000
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" != *"mssql-conf -n setup"* ]]
    [[ "$output" == *"set memory.memorylimitmb 3000"* ]]
    _hdb_cleanup_mssql
}

# HDB-MSSQL-3: declined EULA, bad memory cap, server never ready
@test "HDB: mssql stops before the build on a bad setting or unreachable server" {
    local case_env
    for case_env in HDB_MSSQL_ACCEPT_EULA=N HDB_MSSQL_MEMORY_MB=1024 HDB_MOCK_SQLCMD_EXIT=1; do
        _hdb_prepare_mssql
        export "${case_env?}"
        run bash "$SCRIPT"
        [ "$status" -ne 0 ]
        [[ "$output" == *"ERROR:"* ]]
        # A server that never became ready must not be restarted.
        [[ "$output" != *"systemctl restart mssql-server"* ]]
        [ ! -f "$HDB_BUILD_LOG" ]
        _hdb_cleanup_mssql
    done
}

# HDB-MSSQL-4: HDB_DB=mssql HDB_DATA_DISK=/dev/vdb
@test "HDB: mssql mounts the data disk on its directory and does not enable the unit" {
    _hdb_prepare_mssql
    export HDB_DATA_DISK=/dev/vdb
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"MOCK systemctl stop mssql-server"* ]]
    [[ "$output" == *"MOCK mount /dev/vdb $MSSQL_DIR"* ]]
    [[ "$output" == *"MOCK systemctl disable mssql-server"* ]]
    [[ "$output" != *"systemctl enable mssql-server"* ]]
    export HDB_DATA_MOUNT="$_HDB_WORK/elsewhere"
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"unset HDB_DATA_MOUNT"* ]]
    unset HDB_DATA_MOUNT HDB_DATA_DISK
    _hdb_cleanup_mssql
}

# HDB-MSSQL-5: static check of the Tcl scripts
@test "HDB: tcl scripts map mssql to HammerDB's mssqls target" {
    local f
    for f in "$BUILD_TCL" "$RUN_TCL"; do
        grep -q 'set target mssqls' "$f"
        grep -q 'mssqls_pass $env(HDB_MSSQL_SA_PASSWORD)' "$f"
    done
    grep -q '{target}_timeprofile' "$RUN_TCL"
}

# HDB-MSSQL-6: HDB_MSSQL_MAXDOP=4 HDB_MSSQL_TEMPDB_FILES=4 ...
@test "HDB: mssql applies tuning settings and records them in the payload" {
    _hdb_prepare_mssql
    export HDB_MSSQL_MAXDOP=4 HDB_MSSQL_MAX_SERVER_MEMORY_MB=3000 HDB_MSSQL_TEMPDB_FILES=4
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results" RESULT_RETRY=1
    run bash "$SCRIPT"
    unset RESULT_SERVER_URL RESULT_RETRY
    [ "$status" -eq 0 ]
    [[ "$output" == *"EXEC sp_configure 'max degree of parallelism', 4; RECONFIGURE;"* ]]
    [[ "$output" == *"EXEC sp_configure 'max server memory (MB)', 3000; RECONFIGURE;"* ]]
    [[ "$output" != *"sp_configure 'max worker threads'"* ]]
    [[ "$output" == *"DECLARE @want int = 4,"* ]]
    local payload="$HDB_RESULTS_DIR/tproc-c-payload.json"
    grep -q '"HDB_MSSQL_MAXDOP": "4"' "$payload"
    grep -q '"HDB_MSSQL_COST_THRESHOLD": null' "$payload"
    grep -q '"mssql_effective": {"max degree of parallelism": "4", "tempdb data files": "1"}' "$payload"
    _hdb_cleanup_mssql
}

# HDB-MSSQL-7: out-of-range or inconsistent tuning values
@test "HDB: mssql rejects bad tuning values before configuring the server" {
    local case_env
    for case_env in HDB_MSSQL_MAXDOP=many HDB_MSSQL_MAX_SERVER_MEMORY_MB=64 \
        HDB_MSSQL_MAX_WORKER_THREADS=64 HDB_MSSQL_TEMPDB_FILES=0 \
        "HDB_MSSQL_COST_THRESHOLD=5; DROP DATABASE x"; do
        _hdb_prepare_mssql
        export "${case_env?}"
        run bash "$SCRIPT"
        [ "$status" -ne 0 ]
        [[ "$output" == *"ERROR: ${case_env%%=*}="* ]]
        [[ "$output" != *"mssql-conf -n setup"* ]]
        _hdb_cleanup_mssql
    done
    _hdb_prepare_mssql
    export HDB_MSSQL_MIN_SERVER_MEMORY_MB=3000 HDB_MSSQL_MAX_SERVER_MEMORY_MB=2000
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"is above HDB_MSSQL_MAX_SERVER_MEMORY_MB"* ]]
    _hdb_cleanup_mssql
}

# HDB-MSSQL-8: data disk already used by PostgreSQL
@test "HDB: mssql refuses a data disk that is mounted elsewhere or holds pg data" {
    _hdb_prepare_mssql
    export HDB_DATA_DISK=/dev/vdb HDB_MOCK_FINDMNT_SRC=/var/lib/pgsql
    run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"already mounted at /var/lib/pgsql"* ]]
    [[ "$output" != *"MOCK mount "* ]]
    unset HDB_MOCK_FINDMNT_SRC
    mkdir -p "$MSSQL_DIR/data" && touch "$MSSQL_DIR/data/PG_VERSION"
    printf '#!/bin/bash\necho "MOCK umount $*"\n' > "$HDB_MSSQL_TOOLS_DIR/umount"
    chmod +x "$HDB_MSSQL_TOOLS_DIR/umount"
    PATH="$HDB_MSSQL_TOOLS_DIR:$PATH" run bash "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"holds a PostgreSQL database"* ]]
    [[ "$output" == *"MOCK umount $MSSQL_DIR"* ]]
    [[ "$output" != *"mssql-conf -n setup"* ]]
    unset HDB_DATA_DISK
    _hdb_cleanup_mssql
}

# HDB-MSSQL-9: build marker left by an earlier server
@test "HDB: mssql rebuilds the schema after a fresh server setup" {
    _hdb_prepare_mssql
    printf 'db=mssql warehouses=1\n' > "$HDB_BUILD_MARKER"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" != *"skipping build"* ]]
    [ -f "$HDB_BUILD_LOG" ]
    _hdb_cleanup_mssql
}

# VSTORM_SYNC_START=1: the gate runs after the schema build, before the run.
@test "HDB: start gate waits between schema build and timed run" {
    _hdb_prepare
    echo 'echo "MOCK GATE $1"' > "$_HDB_WORK/gate.sh"
    VSTORM_SYNC_START=1 VSTORM_START_GATE_SCRIPT="$_HDB_WORK/gate.sh" run bash "$SCRIPT"
    _hdb_cleanup
    [ "$status" -eq 0 ]
    [[ "$output" == *"Schema complete"*"MOCK GATE hammerdb"*"NOPM"* ]]
}
