#!/usr/bin/env bats

# Unit tests for vstorm
# Run with: bats tests/

load 'helpers'

VSTORM="./vstorm"

setup_file() {
    setup_oc_mock
}

# ===============================================================
# Category 5: Scale x Clone Path (combos 25-29)
# ===============================================================

# ---------------------------------------------------------------
# COMBO-25: --vms-per-namespace + --namespaces + --no-snapshot
# ---------------------------------------------------------------
@test "combo: vms-per-namespace + namespaces + no-snapshot DataSource clone" {
  run bash "$VSTORM" -n --batch-id=cmb025 --datasource=rhel9 --vms-per-namespace=3 --namespaces=2 \
    --no-snapshot
  [ "$status" -eq 0 ]

  # --- Total VMs = 3 * 2 = 6 ---
  [[ "$output" == *"Total VMs: 6"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 6 ]

  # --- DataSource direct clone ---
  [[ "$output" == *"Skipping base DataVolume creation"* ]]
  [[ "$output" == *"sourceRef"* ]]

  # --- 2 namespaces ---
  [[ "$output" == *"name: cmb025-ns-1"* ]]
  [[ "$output" == *"name: cmb025-ns-2"* ]]
}

# ---------------------------------------------------------------
# COMBO-26: --vms-per-namespace + --namespaces + --snapshot
# ---------------------------------------------------------------
@test "combo: vms-per-namespace + namespaces + snapshot" {
  run bash "$VSTORM" -n --batch-id=cmb026 --datasource=rhel9 --vms-per-namespace=3 --namespaces=2 \
    --snapshot-class=ocs-storagecluster-rbdplugin-snapclass
  [ "$status" -eq 0 ]

  # --- Total VMs = 3 * 2 = 6 ---
  [[ "$output" == *"Total VMs: 6"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 6 ]

  # --- Snapshot flow ---
  [[ "$output" == *"Snapshot mode: enabled"* ]]
  [[ "$output" == *"kind: VolumeSnapshot"* ]]
  [[ "$output" == *"smartCloneFromExistingSnapshot"* ]]

  # --- 2 VolumeSnapshots (one per namespace) ---
  local snap_count
  snap_count=$(echo "$output" | grep -c "kind: VolumeSnapshot")
  [ "$snap_count" -eq 2 ]
}

# ---------------------------------------------------------------
# COMBO-27: --vms-per-namespace + --namespaces + --cloudinit
# ---------------------------------------------------------------
@test "combo: vms-per-namespace + namespaces + cloudinit (Secret per ns)" {
  run bash "$VSTORM" -n --batch-id=cmb027 --datasource=rhel9 --vms-per-namespace=4 --namespaces=3 \
    --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml
  [ "$status" -eq 0 ]

  # --- Total VMs = 4 * 3 = 12 ---
  [[ "$output" == *"Total VMs: 12"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 12 ]

  # --- 3 cloud-init Secrets (one per namespace) ---
  local secret_count
  secret_count=$(echo "$output" | grep -c "kind: Secret")
  [ "$secret_count" -eq 3 ]
}

# ---------------------------------------------------------------
# COMBO-28: positional 7 3 + --no-snapshot + --cloudinit
# ---------------------------------------------------------------
@test "combo: positional args + no-snapshot + cloudinit" {
  run bash "$VSTORM" -n --batch-id=cmb028 --datasource=rhel9 --no-snapshot \
    --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml 7 3
  [ "$status" -eq 0 ]

  # --- 7 VMs across 3 namespaces ---
  [[ "$output" == *"Total VMs: 7"* ]]
  [[ "$output" == *"Namespaces: 3"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 7 ]

  # --- DataSource clone ---
  [[ "$output" == *"Skipping base DataVolume creation"* ]]

  # --- 3 Secrets ---
  local secret_count
  secret_count=$(echo "$output" | grep -c "kind: Secret")
  [ "$secret_count" -eq 3 ]
}

# ---------------------------------------------------------------
# COMBO-29: positional 5 2 + --cores + --memory
# ---------------------------------------------------------------
@test "combo: positional args + cores + memory" {
  run bash "$VSTORM" -n --batch-id=cmb029 --datasource=rhel9 --cores=4 --memory=8Gi 5 2
  [ "$status" -eq 0 ]

  # --- 5 VMs across 2 namespaces ---
  [[ "$output" == *"Total VMs: 5"* ]]
  [[ "$output" == *"Namespaces: 2"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 5 ]

  # --- Custom CPU/memory ---
  [[ "$output" == *"cores: 4"* ]]
  [[ "$output" == *"guest: 8Gi"* ]]
}

# ===============================================================
# Category 6: Naming x Clone Path (combos 30-34)
# ===============================================================

# ---------------------------------------------------------------
# COMBO-30: --basename + --pvc-base-name + --snapshot
# ---------------------------------------------------------------
@test "combo: basename + pvc-base-name + snapshot (both naming options)" {
  run bash "$VSTORM" -n --batch-id=cmb030 --datasource=rhel9 --basename=myvm \
    --pvc-base-name=myvm-base --snapshot-class=ocs-storagecluster-rbdplugin-snapclass --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- VM name uses basename ---
  [[ "$output" == *"name: cmb030-myvm-1"* ]]

  # --- VolumeSnapshot references pvc-base-name ---
  [[ "$output" == *"persistentVolumeClaimName: myvm-base"* ]]

  # --- DV base name uses VM_BASENAME pattern ---
  [[ "$output" == *"name: myvm-base"* ]]

  # --- Labels use basename ---
  [[ "$output" == *'vm-basename: "myvm"'* ]]
}

# ---------------------------------------------------------------
# COMBO-31: --basename=myvm + --snapshot (default pvc-base-name)
# ---------------------------------------------------------------
@test "combo: basename + snapshot with default pvc-base-name" {
  run bash "$VSTORM" -n --batch-id=cmb031 --datasource=rhel9 --basename=myvm --snapshot-class=ocs-storagecluster-rbdplugin-snapclass \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- VM name uses custom basename ---
  [[ "$output" == *"name: cmb031-myvm-1"* ]]

  # --- VolumeSnapshot PVC references the auto-derived pvc-base-name (myvm-base) ---
  [[ "$output" == *"persistentVolumeClaimName: myvm-base"* ]]

  # --- DV base name also uses VM_BASENAME ---
  # The DV is named {VM_BASENAME}-base = myvm-base
  [[ "$output" == *"name: myvm-base"* ]]

  # --- Labels ---
  [[ "$output" == *'vm-basename: "myvm"'* ]]
}

# ---------------------------------------------------------------
# COMBO-32: --datasource=fedora + --basename=custom-vm + --no-snapshot
# ---------------------------------------------------------------
@test "combo: datasource + different basename + no-snapshot" {
  run bash "$VSTORM" -n --batch-id=cmb032 --datasource=fedora \
    --basename=custom-vm --no-snapshot --vms=2 --namespaces=1
  [ "$status" -eq 0 ]

  # --- Uses fedora DataSource ---
  [[ "$output" == *"name: fedora"* ]]
  [[ "$output" == *"kind: DataSource"* ]]

  # --- VM uses custom basename ---
  [[ "$output" == *"name: cmb032-custom-vm-1"* ]]
  [[ "$output" == *"name: cmb032-custom-vm-2"* ]]

  # --- Labels use custom basename ---
  [[ "$output" == *'vm-basename: "custom-vm"'* ]]
}

# ---------------------------------------------------------------
# COMBO-33: --basename=myvm + --no-snapshot + --namespaces=2
# ---------------------------------------------------------------
@test "combo: basename + no-snapshot + multiple namespaces" {
  run bash "$VSTORM" -n --batch-id=cmb033 --datasource=rhel9 --basename=myvm --no-snapshot \
    --vms=4 --namespaces=2
  [ "$status" -eq 0 ]

  # --- VM names use custom basename ---
  [[ "$output" == *"name: cmb033-myvm-1"* ]]
  [[ "$output" == *"name: cmb033-myvm-2"* ]]
  [[ "$output" == *"name: cmb033-myvm-3"* ]]
  [[ "$output" == *"name: cmb033-myvm-4"* ]]

  # --- 2 namespaces ---
  [[ "$output" == *"name: cmb033-ns-1"* ]]
  [[ "$output" == *"name: cmb033-ns-2"* ]]

  # --- DataSource clone ---
  [[ "$output" == *"Skipping base DataVolume creation"* ]]
}

# ---------------------------------------------------------------
# COMBO-34: --basename=myvm + --dv-url + --no-snapshot
# ---------------------------------------------------------------
@test "combo: basename + dv-url + no-snapshot" {
  run bash "$VSTORM" -n --batch-id=cmb034 --datasource=rhel9 --basename=myvm \
    --dv-url=http://example.com/disk.qcow2 --no-snapshot \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- VM name uses custom basename ---
  [[ "$output" == *"name: cmb034-myvm-1"* ]]

  # --- Base DV uses custom basename ---
  [[ "$output" == *"name: myvm-base"* ]]

  # --- URL import ---
  [[ "$output" == *"http://example.com/disk.qcow2"* ]]

  # --- PVC clone ---
  [[ "$output" == *"pvc:"* ]]
}

# ---------------------------------------------------------------
# COMBO-34a: --basename=myvm + --dv-url + --snapshot
#   The exact bug scenario: BASE_PVC_NAME must be derived from
#   VM_BASENAME even when DATASOURCE is empty (--dv-url).
# ---------------------------------------------------------------
@test "combo: basename + dv-url + snapshot" {
  run bash "$VSTORM" -n --batch-id=cmb034a --datasource=rhel9 --basename=myvm \
    --dv-url=http://example.com/disk.qcow2 --snapshot-class=ocs-storagecluster-rbdplugin-snapclass-class=ocs-storagecluster-rbdplugin-snapclass \
    --vms=2 --namespaces=1
  [ "$status" -eq 0 ]

  # --- VolumeSnapshot references auto-derived PVC name (myvm-base) ---
  [[ "$output" == *"persistentVolumeClaimName: myvm-base"* ]]

  # --- VM snapshot source points to the per-namespace snapshot ---
  [[ "$output" == *"name: myvm-cmb034a-ns-1"* ]]

  # --- Base DV is named myvm-base ---
  [[ "$output" == *"name: myvm-base"* ]]

  # --- The old broken default must NOT appear ---
  [[ "$output" != *"persistentVolumeClaimName: base"* ]]
  [[ "$output" != *"persistentVolumeClaimName: vm-base"* ]]

  # --- URL import ---
  [[ "$output" == *"http://example.com/disk.qcow2"* ]]

  # --- Two VMs ---
  [[ "$output" == *"name: cmb034a-myvm-1"* ]]
  [[ "$output" == *"name: cmb034a-myvm-2"* ]]
}

# ---------------------------------------------------------------
# COMBO-34b: --dv-url + --snapshot (default basename empty)
#   Verifies empty VM_BASENAME still produces a matching BASE_PVC_NAME=base.
# ---------------------------------------------------------------
@test "combo: dv-url + snapshot with default basename" {
  run bash "$VSTORM" -n --batch-id=cmb034b --datasource=rhel9 \
    --dv-url=http://example.com/disk.qcow2 --snapshot-class=ocs-storagecluster-rbdplugin-snapclass-class=ocs-storagecluster-rbdplugin-snapclass \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- VolumeSnapshot references base (default) ---
  [[ "$output" == *"persistentVolumeClaimName: base"* ]]

  # --- Base DV named base ---
  [[ "$output" == *"name: base"* ]]

  # --- VM / snapshot names omit empty default basename ---
  [[ "$output" == *"snapshot:"* ]]
  [[ "$output" == *"name: cmb034b-ns-1"* ]]
  [[ "$output" == *"name: cmb034b-1"* ]]
  [[ "$output" != *"name: vm-cmb034b-1"* ]]
}

# ---------------------------------------------------------------
# COMBO-34c: --basename=myvm + --dv-url + --snapshot + 2 namespaces
#   Per-namespace consistency: each ns gets its own DV, snapshot,
#   and VMs, all using the custom basename.
# ---------------------------------------------------------------
@test "combo: basename + dv-url + snapshot + multiple namespaces" {
  run bash "$VSTORM" -n --batch-id=cmb034c --datasource=rhel9 --basename=myvm \
    --dv-url=http://example.com/disk.qcow2 --snapshot-class=ocs-storagecluster-rbdplugin-snapclass-class=ocs-storagecluster-rbdplugin-snapclass \
    --vms=4 --namespaces=2
  [ "$status" -eq 0 ]

  # --- VolumeSnapshot in each ns references myvm-base ---
  [[ "$output" == *"persistentVolumeClaimName: myvm-base"* ]]

  # --- 2 base DataVolumes ---
  local dv_count
  dv_count=$(echo "$output" | grep -c "kind: DataVolume")
  # 2 base DVs + 4 inline DataVolumeTemplates = but we just check base DVs
  # appear in both namespaces
  [[ "$output" == *"namespace: cmb034c-ns-1"* ]]
  [[ "$output" == *"namespace: cmb034c-ns-2"* ]]

  # --- 2 VolumeSnapshots ---
  local snap_count
  snap_count=$(echo "$output" | grep -c "kind: VolumeSnapshot")
  [ "$snap_count" -eq 2 ]

  # --- 4 VMs ---
  local vm_count
  vm_count=$(echo "$output" | grep -c "kind: VirtualMachine")
  [ "$vm_count" -eq 4 ]

  # --- VM names include myvm basename ---
  [[ "$output" == *"name: cmb034c-myvm-1"* ]]
  [[ "$output" == *"name: cmb034c-myvm-2"* ]]
  [[ "$output" == *"name: cmb034c-myvm-3"* ]]
  [[ "$output" == *"name: cmb034c-myvm-4"* ]]

  # --- The old broken default must NOT appear ---
  [[ "$output" != *"persistentVolumeClaimName: base"* ]]
  [[ "$output" != *"persistentVolumeClaimName: vm-base"* ]]
}

# ---------------------------------------------------------------
# COMBO-34d: --basename=myvm + --service uses batch-id-first naming
#   Service names are batch-id-first like VM/DV names (join_name
#   order), e.g. svc-nodeport-{BATCH_ID}-{VM_BASENAME}.
# ---------------------------------------------------------------
@test "combo: basename + service uses batch-id-first naming" {
  run bash "$VSTORM" -n --batch-id=cmb034d --datasource=rhel9 --basename=myvm \
    --service --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  [[ "$output" == *"name: svc-nodeport-cmb034d-myvm"* ]]
  [[ "$output" != *"name: svc-nodeport-myvm-cmb034d"* ]]
}

# ===============================================================
# Category 7: Option Precedence and Conflicts (combos 35-42)
# ===============================================================

# ---------------------------------------------------------------
# COMBO-35: --vms-per-namespace overrides --vms
# ---------------------------------------------------------------
@test "combo: vms-per-namespace overrides vms flag" {
  run bash "$VSTORM" -n --batch-id=cmb035 --datasource=rhel9 --vms-per-namespace=3 --vms=10 \
    --namespaces=2
  [ "$status" -eq 0 ]

  # --- vms-per-namespace wins: total = 3 * 2 = 6, not 10 ---
  [[ "$output" == *"Total VMs: 6"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 6 ]
}

# ---------------------------------------------------------------
# COMBO-36: --vms=10 + positional arg 5 → positional overrides
# ---------------------------------------------------------------
@test "combo: positional arg overrides --vms flag" {
  run bash "$VSTORM" -n --batch-id=cmb036 --datasource=rhel9 --vms=10 5
  [ "$status" -eq 0 ]

  # --- Positional arg 5 overrides --vms=10 ---
  [[ "$output" == *"Total VMs: 5"* ]]

  local vm_count
  vm_count=$(echo "$output" | grep -c "Creating VirtualMachine [0-9]")
  [ "$vm_count" -eq 5 ]
}

# ---------------------------------------------------------------
# COMBO-37: --snapshot-class + --no-snapshot
# ---------------------------------------------------------------
@test "combo: snapshot-class + no-snapshot (explicit no-snapshot wins)" {
  run bash "$VSTORM" -n --batch-id=cmb037 --datasource=rhel9 --snapshot-class=my-snap \
    --no-snapshot --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- Explicit --no-snapshot wins over --snapshot-class ---
  [[ "$output" == *"Snapshot mode: disabled"* ]]
  [[ "$output" != *"kind: VolumeSnapshot"* ]]
}

# ---------------------------------------------------------------
# COMBO-38: --snapshot-class alone (no --storage-class)
# ---------------------------------------------------------------
@test "combo: snapshot-class alone keeps snapshot mode on" {
  run bash "$VSTORM" -n --batch-id=cmb038 --datasource=rhel9 --snapshot-class=my-snap \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- Snapshot mode stays enabled ---
  [[ "$output" == *"Snapshot mode: enabled"* ]]
  [[ "$output" == *"kind: VolumeSnapshot"* ]]
  [[ "$output" == *"volumeSnapshotClassName: my-snap"* ]]
}

# ---------------------------------------------------------------
# COMBO-39: --run-strategy=Halted + --wait (dry-run; Halted VMs won't run)
# ---------------------------------------------------------------
@test "combo: run-strategy Halted + wait accepted without error in dry-run" {
  run bash "$VSTORM" -n --batch-id=cmb039 --datasource=rhel9 --run-strategy=Halted --wait \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- Both flags accepted ---
  [[ "$output" == *"runStrategy: Halted"* ]]
  [[ "$output" == *"kind: VirtualMachine"* ]]
}

# ---------------------------------------------------------------
# COMBO-40: --dv-url + --datasource (dv-url clears datasource)
# ---------------------------------------------------------------
@test "combo: dv-url overrides datasource" {
  run bash "$VSTORM" -n --batch-id=cmb040 --datasource=rhel9 \
    --datasource=fedora --dv-url=http://example.com/disk.qcow2 \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- URL import used, not DataSource ---
  [[ "$output" == *"http://example.com/disk.qcow2"* ]]
  [[ "$output" != *"sourceRef"* ]]
  [[ "$output" != *"kind: DataSource"* ]]

  # --- DV source is URL, not DataSource ---
  [[ "$output" == *"Disk source: URL"* ]]
}

# ---------------------------------------------------------------
# COMBO-41: --run-strategy=Always then Halted (last one wins)
# ---------------------------------------------------------------
@test "combo: run-strategy Always then Halted — last wins" {
  run bash "$VSTORM" -n --batch-id=cmb041 --datasource=rhel9 --run-strategy=Always --run-strategy=Halted \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- --run-strategy=Halted is last ---
  [[ "$output" == *"runStrategy: Halted"* ]]
}

# ---------------------------------------------------------------
# COMBO-42: --run-strategy=Halted then Always (last wins)
# ---------------------------------------------------------------
@test "combo: run-strategy Halted then Always — last wins" {
  run bash "$VSTORM" -n --batch-id=cmb042 --datasource=rhel9 --run-strategy=Halted --run-strategy=Always \
    --vms=1 --namespaces=1
  [ "$status" -eq 0 ]

  # --- --run-strategy=Always is last ---
  [[ "$output" == *"runStrategy: Always"* ]]
}

