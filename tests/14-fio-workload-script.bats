#!/usr/bin/env bats
# Test the fio workload script (syntax, one-shot run, branch coverage).
# The standalone workload/fio/fio_workload.sh is the source of truth; vstorm splices
# it into the cloud-init YAML at runtime via {FIO_WORKLOAD_SCRIPT}.

load 'helpers'

YAML="workload/fio/cloudinit-fio-workload.yaml"
SCRIPT="workload/fio/fio_workload.sh"
SERVICE="workload/fio/fio-workload.service"

setup_file() {
    # The splice test runs `vstorm -n`, which queries oc during access-mode
    # detection -- mock it so tests never touch a real cluster.
    setup_oc_mock
    _WL_MOCK_FIO_BIN=$(mktemp -d)
    _WL_FIO_ARGS_FILE=$(mktemp)
    export _WL_FIO_ARGS_FILE
    cat > "$_WL_MOCK_FIO_BIN/fio" << MOCKEOF
#!/bin/bash
{
    printf '%s\n' "\$@"
    printf '\n---\n'
} >> "$_WL_FIO_ARGS_FILE"
out=""
args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do
    case "\${args[i]}" in
        --output=*) out="\${args[i]#--output=}" ;;
        --output)
            if (( i + 1 < \${#args[@]} )); then out="\${args[i+1]}"; fi
            ;;
    esac
done
if [[ -n "\$out" ]]; then
    mkdir -p "\$(dirname "\$out")"
    printf '%s\n' '{"jobs":[{"jobname":"mock","read":{"iops":1,"bw_bytes":1,"lat_ns":{"mean":1}},"write":{"iops":1,"bw_bytes":1,"lat_ns":{"mean":1}}}]}' > "\$out"
fi
exit 0
MOCKEOF
    chmod +x "$_WL_MOCK_FIO_BIN/fio"
    export PATH="$_WL_MOCK_FIO_BIN:$PATH"

    _WL_FIO_DIR=$(mktemp -d)
    export FIO_DIRECTORY="$_WL_FIO_DIR"
    export RESULT_TIMESTAMP_FILE="$_WL_FIO_DIR/timestamp.txt"
    # Isolate from any real /root/vstorm-system-info.txt so os_release/kernel_version
    # assertions don't depend on stale host state.
    export RESULT_SYSTEM_INFO_FILE="$_WL_FIO_DIR/vstorm-system-info.txt"
    # These tests deliberately run fio in a temp dir on the host (no data disk),
    # so opt into the root-filesystem path. Tests that exercise the refuse path
    # unset this explicitly.
    export FIO_ALLOW_ROOT_DISK=1
}

teardown_file() {
    [[ -n "${_WL_MOCK_FIO_BIN:-}" ]] && rm -rf "$_WL_MOCK_FIO_BIN"
    [[ -n "${_WL_FIO_DIR:-}" ]] && rm -rf "$_WL_FIO_DIR"
    [[ -n "${_WL_FIO_ARGS_FILE:-}" ]] && rm -f "$_WL_FIO_ARGS_FILE"
}

_extract_fio_script() {
    local out
    out=$(mktemp)
    cp "$SCRIPT" "$out"
    echo "$out"
}

_fio_args_reset() {
    : > "$_WL_FIO_ARGS_FILE"
}

_fio_args() {
    cat "$_WL_FIO_ARGS_FILE"
}

_fio_prepare() {
    unset RESULT_SERVER_URL
    _fio_args_reset
}

@test "FIO: standalone script is the source of truth and profile uses the placeholder" {
    [[ -f "$SCRIPT" ]]
    [[ -s "$SCRIPT" ]]
    grep -q '#!/bin/bash' "$SCRIPT"
    grep -q 'WORKLOAD_TYPE' "$SCRIPT"
    grep -q 'one-shot' "$SCRIPT"
    grep -q 'FIO_TIME_BASED' "$SCRIPT"
    # Profile carries placeholders (script + service), not embedded copies.
    grep -qE '^[[:space:]]*\{FIO_WORKLOAD_SCRIPT\}[[:space:]]*$' "$YAML"
    grep -qE '^[[:space:]]*\{FIO_WORKLOAD_SERVICE\}[[:space:]]*$' "$YAML"
    # `run` + status: a bare `! grep` is exempt from bats' errexit and would not
    # fail the test if the script body were re-embedded in the profile.
    run grep -q 'WORKLOAD_TYPE' "$YAML"
    [ "$status" -ne 0 ]
}

# vstorm splices the standalone script + unit into the Secret byte-for-byte.
@test "FIO: vstorm splices script and service into cloud-init userdata byte-for-byte" {
    assert_spliced_matches "$YAML" "path: /opt/fio_workload.sh" "$SCRIPT"
    assert_spliced_matches "$YAML" "path: /etc/systemd/system/fio-workload.service" "$SERVICE"
}

@test "FIO: extracted script has valid bash syntax" {
    local script_path
    script_path=$(_extract_fio_script)
    run bash -n "$script_path"
    rm -f "$script_path"
    [ "$status" -eq 0 ]
}

@test "FIO: extracted script runs and prints startup with WORKLOAD_TYPE" {
    local script_path
    script_path=$(_extract_fio_script)
    export FIO_RUNTIME=1
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"Starting fio workload"* ]]
    [[ "$output" == *"one-shot"* ]]
    [[ "$output" == *"WORKLOAD_TYPE"* ]]
    [[ "$output" == *"One-shot workload finished"* ]]
}

@test "FIO: branch ACTIVE default randrw" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS WORKLOAD_TYPE FIO_RW FIO_TIME_BASED FIO_SIZE
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"WORKLOAD_TYPE=randrw"* ]]
    [[ "$output" == *"ACTIVE - Running fio"* ]]
    [[ "$output" == *"until size="* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randrw"* ]]
    [[ "$args" == *"--size=1G"* ]]
    [[ "$args" == *"--name=job1"* ]]
    [[ "$args" != *"--time_based"* ]]
    [[ "$args" != *"--runtime="* ]]
}

@test "FIO: branch ACTIVE with WORKLOAD_TYPE=randread" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randread FIO_SIZE=512M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"WORKLOAD_TYPE=randread"* ]]
    [[ "$output" == *"ACTIVE - Running fio (randread"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randread"* ]]
    [[ "$args" == *"--size=512M"* ]]
}

@test "FIO: branch ACTIVE with WORKLOAD_TYPE=randrw" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randrw FIO_SIZE=256M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"WORKLOAD_TYPE=randrw"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randrw"* ]]
    [[ "$args" == *"--size=256M"* ]]
}

@test "FIO: branch ACTIVE with WORKLOAD_TYPE=seqwrite" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=seqwrite FIO_SIZE=128M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"WORKLOAD_TYPE=seqwrite"* ]]
    [[ "$output" == *"ACTIVE - Running fio (write"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=write"* ]]
    [[ "$args" == *"--size=128M"* ]]
}

@test "FIO: branch ACTIVE with WORKLOAD_TYPE=seqread" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=seqread FIO_SIZE=64M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"WORKLOAD_TYPE=seqread"* ]]
    [[ "$output" == *"ACTIVE - Running fio (read"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=read"* ]]
    [[ "$args" == *"--size=64M"* ]]
}

@test "FIO: branch CUSTOM-OPTS when FIO_CUSTOM_OPTS is set" {
    local script_path args
    script_path=$(_extract_fio_script)
    export FIO_CUSTOM_OPTS="--name=custom --rw=randread --bs=4k --size=1M"
    unset FIO_TIME_BASED
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"CUSTOM-OPTS"* ]]
    [[ "$output" == *"Running fio (no runtime limit)"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randread"* ]]
    [[ "$args" == *"--size=1M"* ]]
    [[ "$args" != *"--time_based"* ]]
}

@test "FIO: CUSTOM-OPTS with FIO_TIME_BASED=1 appends runtime" {
    local script_path args
    script_path=$(_extract_fio_script)
    export FIO_CUSTOM_OPTS="--name=custom --rw=randread --bs=4k --size=1M"
    export FIO_TIME_BASED=1 FIO_RUNTIME=1
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"CUSTOM-OPTS"* ]]
    [[ "$output" == *"Running fio for"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--time_based"* ]]
    [[ "$args" == *"--runtime=1"* ]]
}

@test "FIO: ACTIVE with FIO_TIME_BASED=1 adds time_based runtime" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_RW
    export WORKLOAD_TYPE=randwrite FIO_TIME_BASED=1 FIO_RUNTIME=7 FIO_SIZE=32M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"ACTIVE - Running fio (randwrite"* ]]
    [[ "$output" == *"for 7s"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randwrite"* ]]
    [[ "$args" == *"--time_based"* ]]
    [[ "$args" == *"--runtime=7"* ]]
}

@test "FIO: CUSTOM-OPTS startup banner when FIO_CUSTOM_OPTS is set" {
    local script_path
    script_path=$(_extract_fio_script)
    export FIO_CUSTOM_OPTS="--name=custom --rw=randread"
    export FIO_RUNTIME=1
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"FIO_CUSTOM_OPTS is set"* ]]
    [[ "$output" == *"CUSTOM-OPTS"* ]]
}

@test "FIO: CUSTOM-OPTS unset uses normal ACTIVE branch" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randwrite FIO_SIZE=16M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"ACTIVE - Running fio"* ]]
    [[ "$output" != *"CUSTOM-OPTS - Running fio"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randwrite"* ]]
    [[ "$args" == *"--size=16M"* ]]
}

@test "FIO: uses fixed job1 name" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED RESULT_SERVER_URL FIO_RW
    export WORKLOAD_TYPE=randrw FIO_SIZE=16M
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$output" == *"Job name: job1"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--name=job1"* ]]
}

@test "FIO: timestamp file created on first start (standalone fallback)" {
    local script_path lines
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS RESULT_SERVER_URL
    export FIO_SIZE=16M
    rm -f "$RESULT_TIMESTAMP_FILE"
    run bash "$script_path" 2>/dev/null
    [[ "$status" -eq 0 ]]
    rm -f "$script_path"
    [[ -f "$RESULT_TIMESTAMP_FILE" ]]
    lines=$(grep -cE '^[0-9]+,' "$RESULT_TIMESTAMP_FILE" || true)
    [[ "$lines" -ge 1 ]]
}

@test "FIO: skips non-numeric timestamp header when reading boot unix" {
    local script_path boot_line
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS RESULT_SERVER_URL
    export FIO_SIZE=16M
    printf '%s\n' 'unix-timestamp, YYYY-MM-DDTHH:MM:SSZ' > "$RESULT_TIMESTAMP_FILE"
    run bash "$script_path" 2>/dev/null
    [[ "$status" -eq 0 ]]
    rm -f "$script_path"
    # Header alone: fio uses service start; does not fail
    [[ "$status" -eq 0 ]]
}

@test "FIO: boot timestamp unit is present and ordered before fio" {
    # Boot unit is referenced (placeholder path + runcmd enable) in the profile;
    # fio's unit orders itself after it (now in the standalone unit file).
    grep -q 'path: /opt/vstorm-boot-timestamp.sh' "$YAML"
    grep -q 'vstorm-boot-timestamp.service' "$YAML"
    grep -q 'After=.*vstorm-boot-timestamp.service' "$SERVICE"
}

@test "FIO: systemd unit is oneshot Restart=no" {
    grep -q 'Type=oneshot' "$SERVICE"
    grep -q 'Restart=no' "$SERVICE"
    # `run` + status: a bare `! grep` is exempt from bats' errexit and would not
    # fail the test if the unit were changed to Restart=always.
    run grep -q 'Restart=always' "$SERVICE"
    [ "$status" -ne 0 ]
}

@test "FIO: unreachable RESULT_SERVER_URL spools payload and still finishes" {
    local script_path pending payload
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randrw FIO_SIZE=16M
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="fiounreachable"
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    _fio_args_reset
    run bash "$script_path"
    rm -f "$script_path"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *"One-shot workload finished"* ]]
    [[ "$output" == *"POST failed"* ]] || [[ "$output" == *"Collector unreachable"* ]]
    pending="$FIO_DIRECTORY/results/pending/job1-payload.json"
    payload="$FIO_DIRECTORY/results/job1-payload.json"
    [[ -f "$pending" ]]
    [[ -f "$payload" ]]
    grep -q '"record_type": "result"' "$pending"
    grep -q '"batch_id": "fiounreachable"' "$pending"
    grep -qF "\"kernel_version\": \"$(uname -r)\"" "$pending"
    grep -qE '"os_release": "[^"]+"' "$pending"
    # post_error notify may also be spooled when the collector stays down
    [[ -f "$FIO_DIRECTORY/results/job1-post-error.json" ]] || \
        [[ -f "$FIO_DIRECTORY/results/pending/job1-post-error.json" ]]
}

# Verifies `bash "$script_path"` prefers RESULT_SYSTEM_INFO_FILE over re-deriving
# OS/kernel info itself.
@test "FIO: reads OS release and kernel version from an existing system info file" {
    local script_path payload
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randrw FIO_SIZE=16M
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="fiosysinfo"
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    export RESULT_SYSTEM_INFO_FILE="$FIO_DIRECTORY/vstorm-system-info-fiosysinfo.txt"
    # Pre-seed as vstorm-boot-timestamp.service would at boot, with values that
    # cannot match the real host, proving the script reads the file instead of
    # re-deriving via /etc/os-release / uname -r.
    printf 'OS_RELEASE=Fake Linux 9 (Test)\nKERNEL_VERSION=9.9.9-fake\n' > "$RESULT_SYSTEM_INFO_FILE"
    _fio_args_reset
    run bash "$script_path"
    rm -f "$script_path"
    [[ "$status" -eq 0 ]]
    payload="$FIO_DIRECTORY/results/job1-payload.json"
    [[ -f "$payload" ]]
    grep -qF '"os_release": "Fake Linux 9 (Test)"' "$payload"
    grep -qF '"kernel_version": "9.9.9-fake"' "$payload"
}

@test "FIO: refuses to run without a data disk and reports setup_error" {
    local script_path dir mockbin capture args
    script_path=$(_extract_fio_script)
    dir=$(mktemp -d)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    unset FIO_ALLOW_ROOT_DISK                 # no opt-in: must refuse
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_DIRECTORY="$dir"
    export FIO_DATA_DEVICE="/nonexistent/datadisk"   # absent -> no data disk
    export RESULT_SERVER_URL="http://collector.example/v1/results"
    export VSTORM_BATCH_ID="fionodisk" VSTORM_VM_NAME="vmnd"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    _fio_args_reset
    mockbin=$(mktemp -d)
    capture="$dir/captured.json"
    cat > "$mockbin/curl" <<CURL
#!/bin/bash
f=""
args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do
    case "\${args[i]}" in
        --data-binary) f="\${args[i+1]#@}" ;;
        --data-binary=*) f="\${args[i]#--data-binary=}"; f="\${f#@}" ;;
    esac
done
[[ -n "\$f" && -f "\$f" ]] && cat "\$f" > "$capture"
printf '200'
exit 0
CURL
    chmod +x "$mockbin/curl"
    PATH="$mockbin:$PATH" run bash "$script_path"
    rm -f "$script_path"
    rm -rf "$mockbin"
    # Refused: non-zero exit, clear guidance, and NO fio run.
    [[ "$status" -ne 0 ]]
    [[ "$output" == *"no data disk"* ]]
    [[ "$output" == *"--data-disk-size"* ]]
    [[ "$output" == *"FIO_ALLOW_ROOT_DISK=1"* ]]
    args=$(_fio_args)
    [[ "$args" != *"--rw="* ]]
    # Error reported to the collector.
    [[ -f "$capture" ]]
    grep -q '"record_type": "error"' "$capture"
    grep -q '"status": "setup_error"' "$capture"
    grep -q '"batch_id": "fionodisk"' "$capture"
    rm -rf "$dir"
}

@test "FIO: FIO_ALLOW_ROOT_DISK=1 runs fio on the root filesystem" {
    local script_path args
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_ALLOW_ROOT_DISK=1
    export FIO_DATA_DEVICE="/nonexistent/datadisk"
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *"no data disk"* ]]
    [[ "$output" == *"root filesystem"* ]]
    args=$(_fio_args)
    [[ "$args" == *"--rw=randrw"* ]]
    [[ "$args" == *"--size=8M"* ]]
    [[ "$output" == *"One-shot workload finished"* ]]
}

@test "FIO: defaults the data device to VSTORM_DATA_DISK (stable by-id path)" {
    # When vstorm injects VSTORM_DATA_DISK and the user sets no FIO_DATA_DEVICE,
    # the script must resolve to that stable by-id symlink, not /dev/vdb.
    local script_path dir
    script_path=$(_extract_fio_script)
    dir=$(mktemp -d)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW FIO_DATA_DEVICE
    unset FIO_ALLOW_ROOT_DISK                 # no opt-in: must refuse
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_DIRECTORY="$dir"
    # Absent path (host has no such disk) -> script refuses and echoes the device
    # it resolved, proving it picked VSTORM_DATA_DISK over the /dev/vdb fallback.
    export VSTORM_DATA_DISK="/dev/disk/by-id/virtio-vstormdata"
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    rm -rf "$dir"
    unset VSTORM_DATA_DISK
    [[ "$status" -ne 0 ]]
    [[ "$output" == *"no data disk at /dev/disk/by-id/virtio-vstormdata"* ]]
}

@test "FIO: explicit FIO_DATA_DEVICE overrides VSTORM_DATA_DISK" {
    # An explicit FIO_DATA_DEVICE must win over the injected by-id default.
    local script_path dir
    script_path=$(_extract_fio_script)
    dir=$(mktemp -d)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    unset FIO_ALLOW_ROOT_DISK
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_DIRECTORY="$dir"
    export VSTORM_DATA_DISK="/dev/disk/by-id/virtio-vstormdata"
    export FIO_DATA_DEVICE="/nonexistent/explicit-device"
    _fio_prepare
    run bash "$script_path" 2>/dev/null
    rm -f "$script_path"
    rm -rf "$dir"
    unset VSTORM_DATA_DISK FIO_DATA_DEVICE
    [[ "$status" -ne 0 ]]
    [[ "$output" == *"no data disk at /nonexistent/explicit-device"* ]]
    [[ "$output" != *"virtio-vstormdata"* ]]
}

@test "FIO: treats the cloud-init config drive (iso9660/cidata) as no data disk" {
    local script_path dev mockbin
    # Need a real block device so `[[ -b ]]` is true. We never read/write it:
    # the mocked blkid makes the script classify it as the config drive.
    dev=""
    for d in /dev/loop0 /dev/loop1 /dev/loop2 /dev/ram0 /dev/sr0 /dev/zram0; do
        [[ -b "$d" ]] && { dev="$d"; break; }
    done
    [[ -n "$dev" ]] || skip "no block device available to simulate a config drive"
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW FIO_ALLOW_ROOT_DISK
    unset RESULT_SERVER_URL
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_DATA_DEVICE="$dev"
    _fio_args_reset
    mockbin=$(mktemp -d)
    cat > "$mockbin/blkid" <<'BLKID'
#!/bin/bash
case "$*" in
    *"-s TYPE"*)  echo "iso9660" ;;
    *"-s LABEL"*) echo "cidata" ;;
    *)            echo 'TYPE="iso9660" LABEL="cidata"' ;;
esac
exit 0
BLKID
    chmod +x "$mockbin/blkid"
    PATH="$mockbin:$PATH" run bash "$script_path"
    rm -f "$script_path"
    rm -rf "$mockbin"
    # Classified as the config drive and refused (no opt-in); fio did not run.
    [[ "$status" -ne 0 ]]
    [[ "$output" == *"cloud-init config drive"* ]]
    [[ "$(_fio_args)" != *"--rw="* ]]
}

@test "FIO: setup failure reports a setup_error record to the collector" {
    local script_path dir mockbin capture
    script_path=$(_extract_fio_script)
    dir=$(mktemp -d)
    # Force the results-dir creation (mkdir -p "$FIO_DIRECTORY/results") to fail
    # by planting a regular file where the directory should be.
    : > "$dir/results"
    export FIO_DIRECTORY="$dir"
    export RESULT_SERVER_URL="http://collector.example/v1/results"
    export VSTORM_BATCH_ID="fiosetup" VSTORM_VM_NAME="vm9"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    _fio_args_reset
    # Mock curl to capture the POSTed payload and return HTTP 200.
    mockbin=$(mktemp -d)
    capture="$dir/captured.json"
    cat > "$mockbin/curl" <<CURL
#!/bin/bash
f=""
args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do
    case "\${args[i]}" in
        --data-binary) f="\${args[i+1]#@}" ;;
        --data-binary=*) f="\${args[i]#--data-binary=}"; f="\${f#@}" ;;
    esac
done
[[ -n "\$f" && -f "\$f" ]] && cat "\$f" > "$capture"
printf '200'
exit 0
CURL
    chmod +x "$mockbin/curl"
    PATH="$mockbin:$PATH" run bash "$script_path"
    rm -f "$script_path"
    rm -rf "$mockbin"
    # Setup failed, so the script exits non-zero (the service fails), but it
    # reported the error to the collector first.
    [[ "$status" -ne 0 ]]
    [[ "$output" == *"setup failed"* ]]
    [[ "$output" == *"Setup error reported to collector"* ]]
    [[ -f "$capture" ]]
    grep -q '"record_type": "error"' "$capture"
    grep -q '"status": "setup_error"' "$capture"
    grep -q '"batch_id": "fiosetup"' "$capture"
    grep -q '"vm_name": "vm9"' "$capture"
    rm -rf "$dir"
}

@test "FIO: nonzero fio exit reports fio_error, not setup_error" {
    # Regression: the setup ERR trap fires even under `set +e`, so it must be
    # cleared before the fio block. Otherwise a nonzero fio exit hits the trap
    # and posts setup_error before report_result can post the fio failure.
    local script_path dir mockbin capture
    script_path=$(_extract_fio_script)
    dir=$(mktemp -d)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_ALLOW_ROOT_DISK=1
    export FIO_DATA_DEVICE="/nonexistent/datadisk"
    export FIO_DIRECTORY="$dir"
    export RESULT_SERVER_URL="http://collector.example/v1/results"
    export VSTORM_BATCH_ID="fiorc" VSTORM_VM_NAME="vmrc"
    export RESULT_RETRY=1 RESULT_TIMEOUT=1
    _fio_args_reset
    mockbin=$(mktemp -d)
    capture="$dir/captured.json"
    # fio writes its JSON output but exits nonzero (simulated I/O failure).
    cat > "$mockbin/fio" <<'FIO'
#!/bin/bash
out=""
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
    case "${args[i]}" in
        --output=*) out="${args[i]#--output=}" ;;
        --output) (( i + 1 < ${#args[@]} )) && out="${args[i+1]}" ;;
    esac
done
if [[ -n "$out" ]]; then
    mkdir -p "$(dirname "$out")"
    printf '%s\n' '{"jobs":[{"jobname":"mock","read":{"iops":0,"bw_bytes":0,"lat_ns":{"mean":0}},"write":{"iops":0,"bw_bytes":0,"lat_ns":{"mean":0}}}]}' > "$out"
fi
exit 1
FIO
    chmod +x "$mockbin/fio"
    cat > "$mockbin/curl" <<CURL
#!/bin/bash
f=""
args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do
    case "\${args[i]}" in
        --data-binary) f="\${args[i+1]#@}" ;;
        --data-binary=*) f="\${args[i]#--data-binary=}"; f="\${f#@}" ;;
    esac
done
[[ -n "\$f" && -f "\$f" ]] && cat "\$f" > "$capture"
printf '200'
exit 0
CURL
    chmod +x "$mockbin/curl"
    PATH="$mockbin:$PATH" run bash "$script_path"
    rm -f "$script_path"
    rm -rf "$mockbin"
    # Script exits with fio's code and reports the fio failure (not setup_error).
    [[ "$status" -eq 1 ]]
    [[ "$output" == *"fio exited with status 1"* ]]
    [[ -f "$capture" ]]
    grep -q '"record_type": "result"' "$capture"
    grep -q '"status": "fio_error"' "$capture"
    ! grep -q '"status": "setup_error"' "$capture"
    grep -q '"batch_id": "fiorc"' "$capture"
    rm -rf "$dir"
}

@test "FIO: setup-error report retries are bounded and exhaustion is logged" {
    local script_path dir mockbin countfile
    script_path=$(_extract_fio_script)
    dir=$(mktemp -d)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    unset FIO_ALLOW_ROOT_DISK                 # refuse path → report_fatal
    export WORKLOAD_TYPE=randrw FIO_SIZE=8M FIO_DIRECTORY="$dir"
    export FIO_DATA_DEVICE="/nonexistent/datadisk"
    export RESULT_SERVER_URL="http://collector.example/v1/results"
    export VSTORM_BATCH_ID="fioretry" VSTORM_VM_NAME="vmr"
    export RESULT_RETRY=2 RESULT_TIMEOUT=1
    _fio_args_reset
    mockbin=$(mktemp -d)
    countfile="$dir/curl-calls"
    : > "$countfile"
    # Collector always rejects (HTTP 500), so report_fatal exhausts its retries.
    cat > "$mockbin/curl" <<CURL
#!/bin/bash
echo x >> "$countfile"
printf '500'
exit 0
CURL
    chmod +x "$mockbin/curl"
    PATH="$mockbin:$PATH" run bash "$script_path"
    rm -f "$script_path"
    rm -rf "$mockbin"
    # Refused (die_setup exits non-zero) and the failed report is logged.
    [[ "$status" -ne 0 ]]
    [[ "$output" == *"no data disk"* ]]
    [[ "$output" == *"failed to report setup error"* ]]
    # curl was attempted exactly RESULT_RETRY times, no more.
    [[ "$(wc -l < "$countfile")" -eq 2 ]]
    rm -rf "$dir"
}

@test "FIO: unreachable RESULT_SERVER_URL does not prevent local fio success" {
    local script_path
    script_path=$(_extract_fio_script)
    unset FIO_CUSTOM_OPTS FIO_TIME_BASED FIO_RW
    export WORKLOAD_TYPE=randread FIO_SIZE=16M
    export RESULT_SERVER_URL="http://127.0.0.1:1/v1/results"
    export VSTORM_BATCH_ID="fiolocalok"
    export RESULT_RETRY=1
    export RESULT_TIMEOUT=1
    _fio_args_reset
    run bash "$script_path"
    rm -f "$script_path"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *"fio completed successfully"* ]]
    [[ -f "$FIO_DIRECTORY/results/job1.json" ]]
}
