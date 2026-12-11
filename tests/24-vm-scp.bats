#!/usr/bin/env bats
# Test cluster-tools/vm/vm-scp: option/argument handling, upload vs download
# dispatch (leading ':' = remote source), and the virtctl scp command it builds
# -- via a mock virtctl on PATH, so no real cluster is ever touched.

SCRIPT="cluster-tools/vm/vm-scp"

setup_file() {
    # Mock virtctl: record every invocation's args (space-joined) to
    # $MOCK_SCP_LOG, one line per call.
    _SCP_MOCK_BIN=$(mktemp -d)
    export _SCP_MOCK_BIN
    cat > "$_SCP_MOCK_BIN/virtctl" << 'MOCKEOF'
#!/bin/bash
printf '%s\n' "$*" >> "${MOCK_SCP_LOG:-/dev/null}"
exit "${MOCK_SCP_EXIT:-0}"
MOCKEOF
    chmod +x "$_SCP_MOCK_BIN/virtctl"
    export PATH="$_SCP_MOCK_BIN:$PATH"
}

teardown_file() {
    [[ -n "${_SCP_MOCK_BIN:-}" ]] && rm -rf "$_SCP_MOCK_BIN"
}

setup() {
    SCP_WORK=$(mktemp -d)
    export MOCK_SCP_LOG="$SCP_WORK/scp.log"
    : > "$MOCK_SCP_LOG"
}

teardown() {
    [[ -n "${SCP_WORK:-}" ]] && rm -rf "$SCP_WORK"
}

# ===================================================================
# SCP: usage and argument validation
# ===================================================================

@test "SCP: missing arguments print usage and fail" {
    run bash "$SCRIPT"
    [ "$status" -eq 1 ]
    [[ "$output" == *"Usage:"* ]]
    run bash "$SCRIPT" my-vm myns
    [ "$status" -eq 1 ]
    [[ "$output" == *"Usage:"* ]]
    [[ ! -s "$MOCK_SCP_LOG" ]]
}

@test "SCP: --help prints usage and succeeds" {
    run bash "$SCRIPT" --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage:"* ]]
    [[ "$output" == *"-r, --recursive"* ]]
    [[ "$output" == *"Download (VM → local)"* ]]
    [[ ! -s "$MOCK_SCP_LOG" ]]
}

@test "SCP: an unknown option fails" {
    run bash "$SCRIPT" -x my-vm myns ./file.txt
    [ "$status" -eq 1 ]
    [[ "$output" == *"unknown option: -x"* ]]
    [[ ! -s "$MOCK_SCP_LOG" ]]
}

@test "SCP: a missing virtctl fails with the install hint" {
    # Empty PATH (absolute bash): only shell builtins run before the check, so
    # the guard fires without any host virtctl influencing the result.
    run env PATH="" /bin/bash "$SCRIPT" my-vm myns ./file.txt
    [ "$status" -eq 1 ]
    [[ "$output" == *"virtctl command is not installed"* ]]
    [[ "$output" == *"install-virtctl"* ]]
}

# ===================================================================
# SCP: upload (local → VM)
# ===================================================================

@test "SCP: upload copies a local file to the VM as root by default" {
    printf 'hi\n' > "$SCP_WORK/file.txt"
    run bash "$SCRIPT" my-vm myns "$SCP_WORK/file.txt" /tmp/file.txt
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"scp --local-ssh-opts=-o PasswordAuthentication=yes --local-ssh-opts=-o PubkeyAuthentication=no -n myns"* ]]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"$SCP_WORK/file.txt root@vmi/my-vm:/tmp/file.txt"* ]]
}

@test "SCP: upload defaults remote path to . and honors a custom user" {
    printf 'hi\n' > "$SCP_WORK/file.txt"
    run bash "$SCRIPT" my-vm myns "$SCP_WORK/file.txt" /tmp/file.txt clouduser
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"clouduser@vmi/my-vm:/tmp/file.txt"* ]]
    printf 'hi\n' > "$SCP_WORK/other.txt"
    run bash "$SCRIPT" my-vm myns "$SCP_WORK/other.txt"
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"root@vmi/my-vm:."* ]]
}

@test "SCP: -r adds --recursive and requires a local directory" {
    mkdir -p "$SCP_WORK/dir"
    run bash "$SCRIPT" -r my-vm myns "$SCP_WORK/dir" /tmp/dir
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *" -n myns --recursive"* ]]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"$SCP_WORK/dir root@vmi/my-vm:/tmp/dir"* ]]
    # A file with -r is rejected before virtctl runs.
    printf 'hi\n' > "$SCP_WORK/file.txt"
    run bash "$SCRIPT" -r my-vm myns "$SCP_WORK/file.txt" /tmp/x
    [ "$status" -eq 1 ]
    [[ "$output" == *"recursive copy requires a directory"* ]]
    [[ "$(wc -l < "$MOCK_SCP_LOG")" -eq 1 ]]
}

@test "SCP: upload prefixes a dash-leading local filename with ./" {
    printf 'hi\n' > "$SCP_WORK/-file.txt"
    local abs_script
    abs_script=$(cd "$(dirname "$SCRIPT")" && pwd)/$(basename "$SCRIPT")
    run bash -c "cd '$SCP_WORK' && bash '$abs_script' my-vm myns -file.txt /tmp/file.txt"
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *" ./-file.txt root@vmi/my-vm:/tmp/file.txt"* ]]
}

@test "SCP: upload of a missing local path fails before virtctl runs" {
    run bash "$SCRIPT" my-vm myns "$SCP_WORK/nope.txt" /tmp/nope.txt
    [ "$status" -eq 1 ]
    [[ "$output" == *"local path does not exist"* ]]
    [[ ! -s "$MOCK_SCP_LOG" ]]
}

# ===================================================================
# SCP: download (VM → local)
# ===================================================================

@test "SCP: a leading ':' copies from the VM to the local path" {
    run bash "$SCRIPT" my-vm myns :/tmp/file.txt "$SCP_WORK/out.txt"
    [ "$status" -eq 0 ]
    # Remote source first, local destination second.
    [[ "$(cat "$MOCK_SCP_LOG")" == *"root@vmi/my-vm:/tmp/file.txt $SCP_WORK/out.txt"* ]]
}

@test "SCP: download defaults the local path to . and honors a custom user" {
    run bash "$SCRIPT" my-vm myns :/tmp/file.txt "$SCP_WORK/out.txt" clouduser
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"clouduser@vmi/my-vm:/tmp/file.txt $SCP_WORK/out.txt"* ]]
    run bash "$SCRIPT" my-vm myns :/tmp/file.txt
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"root@vmi/my-vm:/tmp/file.txt ."* ]]
}

@test "SCP: download prefixes a dash-leading local filename with ./" {
    local abs_script
    abs_script=$(cd "$(dirname "$SCRIPT")" && pwd)/$(basename "$SCRIPT")
    run bash -c "cd '$SCP_WORK' && bash '$abs_script' my-vm myns :/tmp/file.txt -out.txt"
    [ "$status" -eq 0 ]
    [[ "$(cat "$MOCK_SCP_LOG")" == *"root@vmi/my-vm:/tmp/file.txt ./-out.txt"* ]]
}

@test "SCP: a bare ':' remote path fails" {
    run bash "$SCRIPT" my-vm myns : "$SCP_WORK/out.txt"
    [ "$status" -eq 1 ]
    [[ "$output" == *"remote path required after ':'"* ]]
    [[ ! -s "$MOCK_SCP_LOG" ]]
}
