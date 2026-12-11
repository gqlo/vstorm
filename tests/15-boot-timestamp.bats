#!/usr/bin/env bats
# Unit tests for workload/shared/vstorm-boot-timestamp.sh (guest oneshot).
#
# Exception to the usual `bash "$VSTORM" -n --batch-id=…` dry-run pattern:
# this suite exercises the standalone guest script directly (file I/O, curl POST
# payload, embed parity). Cloud-init YAML only embeds the script; dry-run cannot
# run it. Prefix remains boot-ts.

load 'helpers'

SCRIPT="workload/shared/vstorm-boot-timestamp.sh"
SERVICE="workload/shared/vstorm-boot-timestamp.service"

setup() {
    # Splice tests run `vstorm -n`, which still queries oc (storageprofile /
    # storageclass / vm) during access-mode detection -- mock it so tests never
    # touch a real cluster.
    setup_oc_mock
    _BT_DIR=$(mktemp -d)
    export RESULT_TIMESTAMP_FILE="$_BT_DIR/timestamp.txt"
    export RESULT_SYSTEM_INFO_FILE="$_BT_DIR/vstorm-system-info.txt"
    unset RESULT_SERVER_URL VSTORM_BATCH_ID RESULT_SERVER_TOKEN VSTORM_VM_NAME
    unset RESULT_RETRY RESULT_TIMEOUT
}

teardown() {
    [[ -n "${_BT_MOCK_BIN:-}" ]] && rm -rf "$_BT_MOCK_BIN"
    [[ -n "${_BT_DIR:-}" ]] && rm -rf "$_BT_DIR"
    if [[ -n "${_BT_PATH_SAVE:-}" ]]; then
        export PATH="$_BT_PATH_SAVE"
        unset _BT_PATH_SAVE
    fi
}

_install_mock_curl() {
    local mode=$1  # ok | fail
    _BT_MOCK_BIN=$(mktemp -d)
    _BT_PATH_SAVE="$PATH"
    export PATH="$_BT_MOCK_BIN:$PATH"
    cat > "$_BT_MOCK_BIN/curl" <<EOF
#!/bin/bash
# mode=$mode
body=""
out_body="/dev/null"
while [[ \$# -gt 0 ]]; do
  case "\$1" in
    --data-binary)
      shift
      body="\${1#@}"
      ;;
    -o)
      shift
      out_body="\$1"
      ;;
    -w)
      shift
      ;;
    *)
      ;;
  esac
  shift || true
done
if [[ -n "\$body" && -f "\$body" ]]; then
  cp -f "\$body" "$_BT_DIR/last-payload.json"
fi
printf '' > "\$out_body"
if [[ "$mode" == "ok" ]]; then
  printf '200'
  exit 0
fi
printf '503'
exit 0
EOF
    chmod +x "$_BT_MOCK_BIN/curl"
}

# ---------------------------------------------------------------
# boot-ts: syntax / file behavior
# ---------------------------------------------------------------
@test "boot-ts: script has valid bash syntax" {
    bash -n "$SCRIPT"
}

@test "boot-ts: creates timestamp file with numeric unix" {
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    [[ -f "$RESULT_TIMESTAMP_FILE" ]]
    grep -qE '^[0-9]+,' "$RESULT_TIMESTAMP_FILE"
}

@test "boot-ts: appends on second run and keeps first boot unix" {
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    first=$(grep -E '^[0-9]+,' "$RESULT_TIMESTAMP_FILE" | head -1 | cut -d, -f1 | tr -d ' ')
    sleep 1
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    lines=$(grep -cE '^[0-9]+,' "$RESULT_TIMESTAMP_FILE" || true)
    [[ "$lines" -ge 2 ]]
    again=$(grep -E '^[0-9]+,' "$RESULT_TIMESTAMP_FILE" | head -1 | cut -d, -f1 | tr -d ' ')
    [[ "$first" == "$again" ]]
}

# Verifies `bash "$SCRIPT"` writes OS_RELEASE/KERNEL_VERSION to RESULT_SYSTEM_INFO_FILE.
@test "boot-ts: writes OS release and kernel version to the system info file" {
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    [[ -f "$RESULT_SYSTEM_INFO_FILE" ]]
    grep -qE '^OS_RELEASE=' "$RESULT_SYSTEM_INFO_FILE"
    grep -qE '^KERNEL_VERSION=' "$RESULT_SYSTEM_INFO_FILE"
    grep -qF "KERNEL_VERSION=$(uname -r)" "$RESULT_SYSTEM_INFO_FILE"
    [[ "$output" == *"os_release="* ]]
    [[ "$output" == *"kernel_version="* ]]
}

# Verifies `bash "$SCRIPT"` tolerates a RESULT_SYSTEM_INFO_FILE whose parent dir can't be created.
@test "boot-ts: an unwritable system info path warns but does not abort the script" {
    # Block the parent dir with a regular file (not a directory), so
    # mkdir -p genuinely fails regardless of root/non-root -- exercising the
    # best-effort guard rather than errexit aborting the whole unit before
    # the timestamp file / heartbeat.
    local blocker
    blocker=$(mktemp)
    export RESULT_SYSTEM_INFO_FILE="$blocker/vstorm-system-info.txt"
    run bash "$SCRIPT"
    rm -f "$blocker"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *"WARN: failed to write"* ]]
    # The independently-important boot timestamp file must still be written.
    [[ -f "$RESULT_TIMESTAMP_FILE" ]]
    grep -qE '^[0-9]+,' "$RESULT_TIMESTAMP_FILE"
}

@test "boot-ts: skips non-numeric header when resolving boot" {
    printf '%s\n' 'unix-timestamp, YYYY-MM-DDTHH:MM:SSZ' > "$RESULT_TIMESTAMP_FILE"
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    boot_unix=$(grep -E '^[0-9]+,' "$RESULT_TIMESTAMP_FILE" | head -1 | cut -d, -f1 | tr -d ' ')
    [[ -n "$boot_unix" ]]
    [[ "$output" == *"boot_unix=$boot_unix"* ]]
}

# ---------------------------------------------------------------
# boot-ts: collector POST (mocked curl)
# ---------------------------------------------------------------
@test "boot-ts: POST payload includes heartbeat fields on 2xx" {
    _install_mock_curl ok
    export RESULT_SERVER_URL="http://collector.test/v1/results"
    export VSTORM_BATCH_ID="btpost01"
    export VSTORM_VM_NAME="vm-btpost01-1"
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *"Boot heartbeat posted"* ]]
    [[ -f "$_BT_DIR/last-payload.json" ]]
    python3 - "$_BT_DIR/last-payload.json" <<'PY'
import json, sys
p = json.load(open(sys.argv[1], encoding="utf-8"))
assert p.get("record_type") == "heartbeat"
assert p.get("workload_kind") == "boot"
assert p.get("batch_id") == "btpost01"
assert p.get("vm_name") == "vm-btpost01-1"
assert p.get("boot_timestamp")
assert p.get("agent_state") == "booted"
assert isinstance(p.get("cpu_count"), int)
assert isinstance(p.get("mem_total_kb"), int)
assert p.get("os_release")
assert p.get("kernel_version")
PY
}

@test "boot-ts: non-2xx POST keeps timestamp file and exits 0" {
    _install_mock_curl fail
    export RESULT_SERVER_URL="http://collector.test/v1/results"
    export VSTORM_BATCH_ID="btfail01"
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    [[ -f "$RESULT_TIMESTAMP_FILE" ]]
    grep -qE '^[0-9]+,' "$RESULT_TIMESTAMP_FILE"
    before=$(wc -c < "$RESULT_TIMESTAMP_FILE")
    [[ "$before" -gt 0 ]]
    [[ "$output" == *"Boot heartbeat POST failed"* ]]
    [[ "$output" != *"Boot heartbeat posted"* ]]
}

@test "boot-ts: unreachable RESULT_SERVER_URL still writes file and exits 0" {
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="btunreachable"
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    [[ -f "$RESULT_TIMESTAMP_FILE" ]]
    grep -qE '^[0-9]+,' "$RESULT_TIMESTAMP_FILE"
    [[ "$output" == *"Boot heartbeat POST failed"* ]]
}

@test "boot-ts: RESULT_SERVER_URL without VSTORM_BATCH_ID skips POST" {
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    unset VSTORM_BATCH_ID
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    run bash "$SCRIPT"
    [[ "$status" -eq 0 ]]
    [[ -f "$RESULT_TIMESTAMP_FILE" ]]
    [[ "$output" == *"VSTORM_BATCH_ID unset"* ]]
    [[ "$output" != *"Boot heartbeat posted"* ]]
}

# ---------------------------------------------------------------
# boot-ts: placeholder + runtime splice from standalone source of truth
# ---------------------------------------------------------------
@test "boot-ts: all workload cloud-inits carry the boot script/service placeholders, not embedded copies" {
    local y
    for y in workload/fio/cloudinit-fio-workload.yaml \
             workload/stress-ng/cloudinit-stress-ng-workload.yaml \
             workload/dirty-mem/cloudinit-dirty-mem-pages.yaml \
             workload/hammerdb/cloudinit-hammerdb-workload.yaml \
             workload/shared/cloudinit-default.yaml; do
        grep -q 'path: /opt/vstorm-boot-timestamp.sh' "$y"
        grep -q 'path: /etc/systemd/system/vstorm-boot-timestamp.service' "$y"
        # Placeholders present (each alone on its line); bodies no longer embedded.
        grep -qE '^[[:space:]]*\{VSTORM_BOOT_SCRIPT\}[[:space:]]*$' "$y"
        grep -qE '^[[:space:]]*\{VSTORM_BOOT_SERVICE\}[[:space:]]*$' "$y"
        # Distinctive lines now live only in the standalone script/unit files.
        # Use `run` + status: a bare `! grep` is exempt from bats' errexit and
        # would not fail the test if the forbidden pattern were present.
        run grep -q 'Boot heartbeat posted' "$y"
        [ "$status" -ne 0 ]
        run grep -q 'ExecStart=/opt/vstorm-boot-timestamp.sh' "$y"
        [ "$status" -ne 0 ]
    done
}

# Byte-for-byte via the shared decode+extract+cmp helper (assert_spliced_matches),
# same as tests 13/14/22. A passing cmp proves the placeholder was replaced with
# the standalone file's exact bytes; placeholder presence in the profile is
# covered by the "carry the ... placeholders, not embedded copies" test above.
@test "boot-ts: vstorm splices the standalone script into cloud-init userdata byte-for-byte" {
    assert_spliced_matches workload/shared/cloudinit-default.yaml \
        "path: /opt/vstorm-boot-timestamp.sh" "$SCRIPT"
}

@test "boot-ts: vstorm splices the standalone systemd unit into cloud-init userdata byte-for-byte" {
    assert_spliced_matches workload/shared/cloudinit-default.yaml \
        "path: /etc/systemd/system/vstorm-boot-timestamp.service" "$SERVICE"
}
