#!/usr/bin/env bats
# Test the stress-ng workload script (source of truth, splice, syntax, startup output).
# The standalone workload/stress-ng/stress_ng_random_vm.sh is the source of truth; vstorm
# splices it into the cloud-init YAML at runtime via {STRESS_NG_WORKLOAD_SCRIPT}.

load 'helpers'

YAML="workload/stress-ng/cloudinit-stress-ng-workload.yaml"
SCRIPT="workload/stress-ng/stress_ng_random_vm.sh"

setup_file() {
    # The splice test runs `vstorm -n`, which queries oc during access-mode
    # detection -- mock it so tests never touch a real cluster.
    setup_oc_mock
    setup_stress_ng_mock
}

teardown_file() {
    teardown_stress_ng_mock
}

# ---------------------------------------------------------------
# WL-1: standalone script exists and the profile references it via placeholder
# ---------------------------------------------------------------
@test "WL: standalone script is the source of truth and profile uses the placeholder" {
    [[ -f "$SCRIPT" ]]
    [[ -s "$SCRIPT" ]]
    grep -q '#!/bin/bash' "$SCRIPT"
    grep -q 'CPU_ACTIVE_PROBABILITY' "$SCRIPT"
    grep -q 'random_range' "$SCRIPT"
    # Profile carries placeholders (script + service), not embedded copies.
    grep -qE '^[[:space:]]*\{STRESS_NG_WORKLOAD_SCRIPT\}[[:space:]]*$' "$YAML"
    grep -qE '^[[:space:]]*\{STRESS_NG_WORKLOAD_SERVICE\}[[:space:]]*$' "$YAML"
    # `run` + status: a bare `! grep` is exempt from bats' errexit and would not
    # fail the test if the script body were re-embedded in the profile.
    run grep -q 'random_range' "$YAML"
    [ "$status" -ne 0 ]
}

# vstorm splices the standalone script + unit into the Secret byte-for-byte.
@test "WL: vstorm splices script and service into cloud-init userdata byte-for-byte" {
    assert_spliced_matches "$YAML" "path: /opt/stress_ng_random_vm.sh" "$SCRIPT"
    assert_spliced_matches "$YAML" "path: /etc/systemd/system/stress-workload.service" \
        "workload/stress-ng/stress-workload.service"
}

# ---------------------------------------------------------------
# WL-2: Extracted script has valid bash syntax
# ---------------------------------------------------------------
@test "WL: extracted script has valid bash syntax" {
    local script_path
    script_path=$(_extract_stress_script)
    run bash -n "$script_path"
    rm -f "$script_path"
    [ "$status" -eq 0 ]
}

# ---------------------------------------------------------------
# WL-3: Extracted script runs and prints startup line (CPU_ACTIVE_PROBABILITY)
# ---------------------------------------------------------------
@test "WL: extracted script runs and prints startup with CPU_ACTIVE_PROBABILITY" {
    local script_path
    script_path=$(_extract_stress_script)
    # Run with timeout; script runs forever so we only need first second of output
    run timeout 2 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    # Expect startup banner (may be truncated by timeout)
    [[ "$output" == *"Starting workload simulation"* ]]
    [[ "$output" == *"CPU_ACTIVE_PROBABILITY"* ]]
}

# ---------------------------------------------------------------
# Branch coverage lives in 13-workload-script-branches-{a,b}.bats and
# 13-workload-script-custom-opts.bats (split so the sleep-bound runs parallelise).
# CUSTOM-OPTS startup banner: when STRESS_NG_CUSTOM_OPTS is set
# ---------------------------------------------------------------
@test "WL: CUSTOM-OPTS startup banner when STRESS_NG_CUSTOM_OPTS is set" {
    local script_path
    script_path=$(_extract_stress_script)
    export STRESS_NG_CUSTOM_OPTS="--vm 1 --vm-bytes 10M"
    run timeout 2 bash "$script_path" 2>/dev/null || true
    rm -f "$script_path"
    [[ "$output" == *"STRESS_NG_CUSTOM_OPTS is set"* ]]
    [[ "$output" == *"CUSTOM-OPTS branch"* ]]
}
