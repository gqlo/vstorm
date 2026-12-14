#!/usr/bin/env bats
# stress-ng workload script: IDLE / CPU-only / MEM-only branches.
# Split out of 13-workload-script.bats so the sleep-bound runtime tests run in
# parallel across files (see tests/run-bats.sh).

load 'helpers'

setup_file() {
    setup_stress_ng_mock
}

teardown_file() {
    teardown_stress_ng_mock
}

@test "WL: branch IDLE - neither CPU nor memory active" {
    local script_path
    script_path=$(_extract_stress_script)
    export CPU_ACTIVE_PROBABILITY=0 MEM_ACTIVE_PROBABILITY=0 DURATION_MIN=1 DURATION_MAX=1
    run timeout 4 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    [[ "$output" == *"IDLE - Sleeping"* ]]
}

@test "WL: branch CPU only - CPU active, memory not" {
    local script_path
    script_path=$(_extract_stress_script)
    export CPU_ACTIVE_PROBABILITY=100 MEM_ACTIVE_PROBABILITY=0 DURATION_MIN=1 DURATION_MAX=1
    run timeout 5 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    [[ "$output" == *"CPU only"* ]]
    [[ "$output" == *"Running CPU stress"* ]]
}

@test "WL: branch MEM only - memory active, CPU not" {
    local script_path
    script_path=$(_extract_stress_script)
    export CPU_ACTIVE_PROBABILITY=0 MEM_ACTIVE_PROBABILITY=100 DURATION_MIN=1 DURATION_MAX=1
    run timeout 5 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    [[ "$output" == *"MEM only"* ]]
    [[ "$output" == *"Running memory stress"* ]]
}
