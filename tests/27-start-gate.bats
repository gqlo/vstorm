#!/usr/bin/env bats
# Start gate: workload/shared/vstorm-start-gate.sh and its cloud-init splice.

load 'helpers'

GATE="workload/shared/vstorm-start-gate.sh"

setup_file() {
    setup_oc_mock
}

setup() {
    MOCK_DIR=$(mktemp -d)
    export CURL_LOG="$MOCK_DIR/curl.log"
    # GET returns $GATE_REPLY; POST succeeds.
    cat > "$MOCK_DIR/curl" << 'MOCKEOF'
#!/bin/bash
printf '%s\n' "$*" >> "$CURL_LOG"
[[ " $* " == *" -G "* ]] && echo "$GATE_REPLY"
exit 0
MOCKEOF
    chmod +x "$MOCK_DIR/curl"
    export PATH="$MOCK_DIR:$PATH"
    export RESULT_SERVER_URL="http://hub:8080/v1/results" VSTORM_BATCH_ID=b1 VSTORM_VM_NAME=vm1
    export VSTORM_SYNC_START_POLL=1 VSTORM_SYNC_START_TIMEOUT=2
}

teardown() {
    rm -rf "$MOCK_DIR"
}

# ===================================================================
# Gate script
# ===================================================================

# GATE-1: bash vstorm-start-gate.sh fio (collector says released)
@test "GATE: reports ready, then exits 0 once released" {
    export GATE_REPLY='{"released": true, "wait_s": 0, "ready": 2, "total": 2}'
    run bash "$GATE" fio
    [ "$status" -eq 0 ]
    [[ "$output" == *"reported ready"* ]]
    [[ "$output" == *"released, starting in 0s"* ]]
    grep -q '"agent_state": "ready"' "$CURL_LOG"
    grep -q 'batch_id=b1 http://hub:8080/v1/gate' "$CURL_LOG"
}

# GATE-2: bash vstorm-start-gate.sh fio (never released)
@test "GATE: exits 1 after the timeout while the batch is not ready" {
    export GATE_REPLY='{"released": false, "wait_s": null, "ready": 1, "total": 2}'
    run bash "$GATE" fio
    [ "$status" -eq 1 ]
    [[ "$output" == *"1/2 VMs ready"* ]]
    [[ "$output" == *"timed out"* ]]
}

# GATE-3: RESULT_SERVER_URL= bash vstorm-start-gate.sh fio
@test "GATE: exits 1 immediately without a collector URL" {
    export RESULT_SERVER_URL=
    run bash "$GATE" fio
    [ "$status" -eq 1 ]
    [[ "$output" == *"not waiting"* ]]
    [[ ! -f "$CURL_LOG" ]]
}

# ===================================================================
# Cloud-init splice
# ===================================================================

# GATE-4: vstorm -n --cloudinit=<fio|hammerdb profile>
@test "GATE: vstorm splices the gate script into both workload profiles" {
    assert_spliced_matches workload/fio/cloudinit-fio-workload.yaml \
        "path: /opt/vstorm-start-gate.sh" "$GATE"
    assert_spliced_matches workload/hammerdb/cloudinit-hammerdb-workload.yaml \
        "path: /opt/vstorm-start-gate.sh" "$GATE"
}
