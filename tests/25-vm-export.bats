#!/usr/bin/env bats
# Test cluster-tools/vm/vm-export: stop-if-running gating and the
# virtctl vmexport download/delete commands it builds -- via mock oc and
# virtctl on PATH, so no real cluster is ever touched.

SCRIPT="cluster-tools/vm/vm-export"

setup_file() {
    # Mock oc: reports MOCK_VM_STATUS for the printableStatus lookup and
    # succeeds any `oc wait`.
    # Mock virtctl: records every invocation's args (space-joined) to
    # $MOCK_EXPORT_LOG, one line per call.
    _EXPORT_MOCK_BIN=$(mktemp -d)
    export _EXPORT_MOCK_BIN
    cat > "$_EXPORT_MOCK_BIN/oc" << 'MOCKEOF'
#!/bin/bash
case "$1" in
    get) echo "${MOCK_VM_STATUS:-Stopped}" ;;
    wait) exit 0 ;;
    *) exit 0 ;;
esac
MOCKEOF
    cat > "$_EXPORT_MOCK_BIN/virtctl" << 'MOCKEOF'
#!/bin/bash
printf '%s\n' "$*" >> "${MOCK_EXPORT_LOG:-/dev/null}"
exit "${MOCK_EXPORT_EXIT:-0}"
MOCKEOF
    chmod +x "$_EXPORT_MOCK_BIN/oc" "$_EXPORT_MOCK_BIN/virtctl"
    export PATH="$_EXPORT_MOCK_BIN:$PATH"
}

teardown_file() {
    [[ -n "${_EXPORT_MOCK_BIN:-}" ]] && rm -rf "$_EXPORT_MOCK_BIN"
}

setup() {
    EXPORT_WORK=$(mktemp -d)
    export MOCK_EXPORT_LOG="$EXPORT_WORK/export.log"
    : > "$MOCK_EXPORT_LOG"
    unset MOCK_VM_STATUS MOCK_EXPORT_EXIT
}

teardown() {
    [[ -n "${EXPORT_WORK:-}" ]] && rm -rf "$EXPORT_WORK"
}

# ===================================================================
# EXPORT: usage and argument validation
# ===================================================================

@test "EXPORT: missing arguments print usage and fail" {
    run bash "$SCRIPT"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Usage:"* ]]
    run bash "$SCRIPT" my-vm
    [ "$status" -eq 1 ]
    [[ "$output" == *"Usage:"* ]]
    [[ ! -s "$MOCK_EXPORT_LOG" ]]
}

@test "EXPORT: --help prints usage and succeeds" {
    run bash "$SCRIPT" --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage:"* ]]
    [[ "$output" == *"qcow2"* ]]
    [[ ! -s "$MOCK_EXPORT_LOG" ]]
}

@test "EXPORT: a missing virtctl fails before any mock runs" {
    run env PATH="" /bin/bash "$SCRIPT" my-vm myns
    [ "$status" -eq 1 ]
    [[ "$output" == *"virtctl command is not installed"* ]]
}

# ===================================================================
# EXPORT: stop gating
# ===================================================================

@test "EXPORT: a stopped VM skips the stop command" {
    MOCK_VM_STATUS="Stopped" run bash "$SCRIPT" my-vm myns
    [ "$status" -eq 0 ]
    [[ "$output" == *"skipping stop command"* ]]
    [[ "$(cat "$MOCK_EXPORT_LOG")" != *"stop my-vm"* ]]
}

@test "EXPORT: a running VM is stopped before the export download" {
    MOCK_VM_STATUS="Running" run bash "$SCRIPT" my-vm myns
    [ "$status" -eq 0 ]
    [[ "$(head -1 "$MOCK_EXPORT_LOG")" == "stop my-vm -n myns" ]]
}

# ===================================================================
# EXPORT: vmexport download/delete command
# ===================================================================

@test "EXPORT: downloads the root disk volume (named after the VM) and cleans up the export CR" {
    run bash "$SCRIPT" my-vm myns
    [ "$status" -eq 0 ]
    local expected_file="my-vm-$(date +%F).qcow2"
    [[ "$(cat "$MOCK_EXPORT_LOG")" == *"vmexport download my-vm-export --vm=my-vm --volume=my-vm --output=$expected_file -n myns --port-forward --insecure"* ]]
    [[ "$(cat "$MOCK_EXPORT_LOG")" == *"vmexport delete my-vm-export -n myns"* ]]
    [[ "$output" == *"Successfully exported to $expected_file"* ]]
}

@test "EXPORT: a failed download aborts before cleanup" {
    MOCK_EXPORT_EXIT=1 run bash "$SCRIPT" my-vm myns
    [ "$status" -ne 0 ]
    [[ "$(cat "$MOCK_EXPORT_LOG")" != *"vmexport delete"* ]]
}
