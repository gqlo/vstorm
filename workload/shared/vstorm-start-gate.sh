#!/bin/bash
# Start gate: report this VM as ready to the collector, then wait until every VM
# of the batch is ready so the measured workload starts at the same time.
# Usage: vstorm-start-gate.sh <workload_kind>
# Exit 0: released. Exit 1: not synchronized (no collector or timed out); the
# caller runs the workload anyway and marks its result.
# Env: RESULT_SERVER_URL, RESULT_SERVER_TOKEN, VSTORM_BATCH_ID, VSTORM_VM_NAME,
#   VSTORM_SYNC_START_TIMEOUT (seconds, default 3600), VSTORM_SYNC_START_POLL (default 10).
set -euo pipefail

kind="${1:-unknown}"
timeout_s="${VSTORM_SYNC_START_TIMEOUT:-3600}"
poll_s="${VSTORM_SYNC_START_POLL:-10}"

if [[ -z "${RESULT_SERVER_URL:-}" || -z "${VSTORM_BATCH_ID:-}" ]]; then
    echo "WARN: start gate needs RESULT_SERVER_URL and VSTORM_BATCH_ID; not waiting" >&2
    exit 1
fi

gate_url="${RESULT_SERVER_URL%/results}/gate"
vm_name="${VSTORM_VM_NAME:-$(hostname -s 2>/dev/null || hostname || echo unknown)}"
auth_args=()
[[ -n "${RESULT_SERVER_TOKEN:-}" ]] && auth_args+=(-H "Authorization: Bearer ${RESULT_SERVER_TOKEN}")

ready_json=$(python3 -c '
import json, sys
batch_id, vm_name, kind = sys.argv[1:4]
print(json.dumps({
    "schema_version": 1, "record_type": "heartbeat", "source": "guest",
    "workload_kind": kind, "status": "ready", "agent_state": "ready",
    "batch_id": batch_id, "vm_name": vm_name,
}))' "$VSTORM_BATCH_ID" "$vm_name" "$kind")

reported=0
deadline=$((SECONDS + timeout_s))
while (( SECONDS < deadline )); do
    if (( ! reported )); then
        if curl -fsS --max-time 30 -X POST -H "Content-Type: application/json" \
            "${auth_args[@]}" --data-binary "$ready_json" -o /dev/null "$RESULT_SERVER_URL"; then
            reported=1
            echo "Start gate: reported ready"
        fi
    fi
    if (( reported )); then
        reply=$(curl -fsS --max-time 30 -G "${auth_args[@]}" \
            --data-urlencode "batch_id=${VSTORM_BATCH_ID}" "$gate_url") || reply=""
        # "<released 0|1> <wait_s> <ready> <total>"
        state=$(python3 -c '
import json, sys
try:
    r = json.loads(sys.argv[1])
    print(int(bool(r["released"])), int(r["wait_s"] or 0), r["ready"], r["total"] or "?")
except (ValueError, KeyError, TypeError):
    print("0 0 ? ?")' "$reply")
        read -r released wait_s ready total <<< "$state"
        if [[ "$released" == "1" ]]; then
            echo "Start gate: released, starting in ${wait_s}s"
            sleep "$wait_s"
            exit 0
        fi
        echo "Start gate: ${ready}/${total} VMs ready"
    fi
    sleep "$poll_s"
done

echo "WARN: start gate timed out after ${timeout_s}s; starting unsynchronized" >&2
exit 1
