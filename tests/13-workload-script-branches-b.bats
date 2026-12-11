#!/usr/bin/env bats
# stress-ng workload script: both-active branches (together / separate).
# Split out of 13-workload-script.bats so the sleep-bound runtime tests run in
# parallel across files (see tests/run-bats.sh).

load 'helpers'

setup_file() {
    setup_stress_ng_mock
}

teardown_file() {
    teardown_stress_ng_mock
}

@test "WL: branch both together - STRESS_TOGETHER=true" {
    local script_path
    script_path=$(_extract_stress_script)
    export CPU_ACTIVE_PROBABILITY=100 MEM_ACTIVE_PROBABILITY=100 STRESS_TOGETHER=true DURATION_MIN=1 DURATION_MAX=1
    run timeout 5 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    [[ "$output" == *"ACTIVE (together)"* ]]
    [[ "$output" == *"Running stress test"* ]]
}

@test "WL: branch both separate - STRESS_TOGETHER=false" {
    local script_path
    script_path=$(_extract_stress_script)
    export CPU_ACTIVE_PROBABILITY=100 MEM_ACTIVE_PROBABILITY=100 STRESS_TOGETHER=false DURATION_MIN=1 DURATION_MAX=1
    run timeout 5 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    [[ "$output" == *"ACTIVE (separate)"* ]]
    [[ "$output" == *"CPU "*"s, Memory "*"s"* ]]
}
