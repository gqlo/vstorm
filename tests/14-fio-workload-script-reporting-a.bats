#!/usr/bin/env bats
# fio workload script: result spooling and system-info reporting.
# Split out of 14-fio-workload-script.bats so the slow collector-unreachable runs
# parallelise across files (see tests/run-bats.sh). Mock fio and helpers live in
# tests/helpers.bash.

load 'helpers'

SCRIPT="workload/fio/fio_workload.sh"

setup_file() {
    setup_fio_mock
}

teardown_file() {
    teardown_fio_mock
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
