#!/usr/bin/env bats
# fio workload script: collector failure / setup-error / fio-error reporting.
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
