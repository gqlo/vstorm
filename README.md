# Vstorm

Mass-provision hundreds of VMs on OpenShift Virtualization with built-in workloads and cloud-init injection. Run workloads at scale without writing YAML, then monitor results in real time via the dashboard.

## Core features

**Cloud-init workload injection** — pick a built-in profile with `--cloudinit=FILE`, tune it with repeatable `--env KEY=VALUE`, and every VM runs it at boot. Built-in workloads:

- **stress-ng** — CPU and memory stress testing (balanced, CPU-heavy, or memory-heavy profiles)
- **fio** — storage I/O benchmarking (random read/write, configurable patterns and sizes)
- **dirty memory** — steady anonymous dirty-page workload for live migration stress testing (configure rate with `--env DIRTY_RATE_FRACTION`)
- **HammerDB** — real-world OLTP database load (PostgreSQL or SQL Server TPROC-C); use `--env VSTORM_SYNC_START=1` to [start all workload runs synchronously](docs/workload-result-sync-and-dashboard.md#synchronized-start-start-gate)
- See the [Workload](#workload) catalog for full details and examples.

**Self-built minimal guests** (high-density VM testing) — a stripped x86_64-only kernel and small rootfs (~80 MB per guest), so you can pack many VMs onto finite CPU and RAM and stress scheduling, networking, and storage. Host the disk where the cluster can import it (for example `--dv-url` or your DataSource). Example layout and image live under [`custom-build-images/`](custom-build-images/).

**Dashboard UI** (via [`workload-hub`](workload-hub/)) — browser dashboard for browsing workload results, VM timelines, and batch metrics. VMs POST results to the collector at boot and after workloads finish; view them live in the dashboard without manual log collection.

## Contents

- [Prerequisites](#prerequisites)
- [Quick start](#quick-start)
- [Workload](#workload)
- [Options](#options)
- [Development](#development)

## Prerequisites

- `oc` CLI logged into an OpenShift cluster
- OpenShift Virtualization operator installed (`openshift-cnv` namespace)
- A storage class that supports block or filesystem volumes (`ReadWriteMany` or `ReadWriteOnce` -- auto-detected; use `--volume-mode=Filesystem` for NFS/NAS)
- **With snapshots (default for OCS):** OpenShift Data Foundation with Ceph RBD storage class and a matching VolumeSnapshotClass
- **Without snapshots:** any compatible storage class -- pass `--storage-class=CLASS` and snapshots are auto-disabled
- **Without any storage class:** use `--containerdisk` -- only `oc` and OpenShift Virtualization are required; no PVC or storage configuration needed

## Quick start

### Clone and setup

```bash
git clone https://github.com/gqlo/vstorm.git
cd vstorm
echo "export PATH=\"$(pwd):\$PATH\"" >> ~/.bashrc
echo "source $(pwd)/tab-completion/vstorm.bash" >> ~/.bashrc
source ~/.bashrc
```

The first `echo` adds the vstorm directory to your `PATH` so you can run `vstorm` from anywhere. The second appends the tab completion script. Bash tab completion for options is available (e.g. `vstorm --de` + Tab completes to `--delete` or `--delete-all`). Start a new shell or run `source ~/.bashrc` to activate.

### Examples

```bash
# 1. Container disk (no PVC; boot from container image)
vstorm --containerdisk --vms=5 --namespaces=1

# 2. Default OCS storage (RHEL9 UEFI QCOW2 from URL, snapshot mode on)
vstorm --cores=4 --memory=8Gi --vms=10 --namespaces=2

# 3. Your own DV source (disk image URL)
vstorm --dv-url=http://myhost:8000/rhel9-disk.qcow2 --vms=10 --namespaces=2

# 4. Minimal guest (BIOS, tight memory/disk) from a small qcow2 URL, sshd pre-installed
vstorm --memory=80Mi --cores=1 \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/vm-80mb.qcow2 \
  --firmware=bios \
  --storage-size=100Mi \
  --vms=1

# 5. No OCS: use a different storage class (snapshots auto-disabled)
vstorm --storage-class=my-nfs-sc --vms=10 --namespaces=2

# 5b. NFS / filesystem PVC (required for NAS storage classes that do not support Block)
vstorm --storage-class=trident-nfs-svm --volume-mode=Filesystem --vms=10 --namespaces=2

# 6. Dry-run: preview generated YAML without applying
vstorm -n --vms=10 --namespaces=2
```

## Workload

Workloads are injected into guests at boot via cloud-init (stored in a
per-namespace Secret, so there is no size limit). Pick a profile with
`--cloudinit=FILE` and tune it with repeatable `--env KEY=VALUE`. When
`--cloudinit` is omitted, the default profile (SSH + boot-timestamp heartbeat,
no workload) is auto-injected.

### Workload catalog

| Profile (`workload/`) | Purpose | Key `--env` knobs | Docs |
|---|---|---|---|
| `shared/cloudinit-default.yaml` | SSH access + boot-timestamp heartbeat only; **no** workload (auto-injected when `--cloudinit` is omitted) | `RESULT_SERVER_URL` | — |
| `stress-ng/cloudinit-stress-ng-workload.yaml` | CPU / memory stress via stress-ng | `WORKLOAD_TYPE` (`cpu-heavy`\|`balanced`\|`memory-heavy`), `STRESS_TOGETHER`, `CPU_ACTIVE_PROBABILITY`, `MEM_ACTIVE_PROBABILITY`, `*_PERCENT_MIN/MAX`, `DURATION_MIN/MAX` | [stress-ng](docs/cloud-init-stress-ng-workload.md) |
| `fio/cloudinit-fio-workload.yaml` | Storage I/O via fio (randrw default) | `WORKLOAD_TYPE`, `FIO_SIZE`, `FIO_RW`, `FIO_BS`, `FIO_IODEPTH`, `FIO_NUMJOBS`, `FIO_RUNTIME` | [fio](docs/cloud-init-fio-workload.md) |
| `dirty-mem/cloudinit-dirty-mem-pages.yaml` | Steady anonymous dirty memory (compiles `dirty-mem-pages.c` on first boot) | `DIRTY_RATE_FRACTION` (0.1–0.9 \| byte count \| size e.g. `2G`; default 0.5) | [dirty-mem-pages.c](workload/dirty-mem/dirty-mem-pages.c) |
| `hammerdb/cloudinit-hammerdb-workload.yaml` | OLTP database load via HammerDB TPROC-C | `HDB_DB` (`pg`\|`mssql`), `HDB_WAREHOUSES`, `HDB_VU`, `HDB_RAMPUP`, `HDB_DURATION`, `HDB_TIMEPROFILE` | [HammerDB](docs/cloud-init-hammerdb-workload.md) |

### stress-ng (CPU / memory)

Memory-heavy by default; switch profile with `--env WORKLOAD_TYPE=cpu-heavy|balanced|memory-heavy`.

```bash
# cpu-heavy via env override
vstorm --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml --env WORKLOAD_TYPE=cpu-heavy --vms=5
```

Full presets, min/max, and tunables in [docs/cloud-init-stress-ng-workload.md](docs/cloud-init-stress-ng-workload.md).

### fio (synthetic I/O load)

Random read/write by default; size and pattern via `--env`. Pair with `--data-disk-size`
to exercise a dedicated data disk (`vdb`), which the profile formats and mounts on `/root/data`.

```bash
vstorm --cloudinit=workload/fio/cloudinit-fio-workload.yaml --env FIO_SIZE=2G --data-disk-size=50Gi --vms=5
```

Presets and `--env` tunables in [docs/cloud-init-fio-workload.md](docs/cloud-init-fio-workload.md).
To start all workload runs synchronously, add `--env VSTORM_SYNC_START=1` (also works for HammerDB); see
[synchronized start](docs/workload-result-sync-and-dashboard.md#synchronized-start-start-gate).

### Dirty memory

Compiles [`workload/dirty-mem/dirty-mem-pages.c`](workload/dirty-mem/dirty-mem-pages.c) on first boot and dirties
anonymous pages at a steady rate. `DIRTY_RATE_FRACTION` accepts a fraction of RAM (0.1–0.9), a
byte count (e.g. `1073741824`), or a size (e.g. `512M`, `2G`); capped at 90% of RAM; default 0.5.

```bash
vstorm --cores=4 --memory=8Gi \
  --cloudinit=workload/dirty-mem/cloudinit-dirty-mem-pages.yaml \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-cloud-init.qcow \
  --env DIRTY_RATE_FRACTION=0.4 --vms=1
```

### HammerDB (database OLTP)

Needs an image with HammerDB and the database already installed. This example
uses 4 virtual users and 20 warehouses (1:5) per VM:

```bash
vstorm --batch-id=mem-tiering-proj --basename=tlb-2 \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_VU=4 --env HDB_WAREHOUSES=20 \
  --data-disk-size=50Gi --cores=4 --memory=8Gi --vms=3
```

**Pass `--batch-id` to keep all VMs in one batch**; without it, every run creates
a new batch. To add a group, reuse the ID with a new `--basename`. See
[several VM groups in one batch](docs/cloud-init-hammerdb-workload.md#example-several-vm-groups-in-one-batch).

## Options

Run `./vstorm -h` from the repo directory to see all options and their defaults (positional arguments `number_of_vms` and `number_of_namespaces` are supported as shortcuts for `--vms` and `--namespaces`).

For UserDefinedNetwork (UDN) and VM Service options, see [`docs/udn-and-services.md`](docs/udn-and-services.md).

### Custom cloud-init

Use `--cloudinit=FILE` to inject any cloud-init user-data file. Built-in workloads live under
`workload/` — see the [Workload](#workload) section above for the catalog and per-workload examples.

### Storage considerations

vstorm auto-detects most storage settings from the cluster. Here are the common pitfalls:

| Symptom | Cause | Fix |
|---|---|---|
| DV stuck in `PendingPopulation` | Access mode mismatch (e.g. RWX on RWO-only storage) | Use `--access-mode=ReadWriteOnce`, or let auto-detection handle it |
| PVC / DV rejected or stuck on NFS | Storage class only supports Filesystem, but default is Block | Pass `--volume-mode=Filesystem` |
| PVC stuck `Pending` ("waiting for first consumer") | WaitForFirstConsumer storage with an intermediate base PVC | Handled automatically -- snapshots disabled; DataSource path skips base PVC; URL-import base DV gets `cdi.kubevirt.io/storage.bind.immediate.requested`. See [docs/wffc-base-dv-deadlock.md](docs/wffc-base-dv-deadlock.md) |
| `CloneValidationFailed: target size smaller than source` | Default 32Gi is smaller than your golden image | Use `--storage-size=50Gi` (or larger) |
| VolumeSnapshot never becomes ready | No matching VolumeSnapshotClass for your storage | Pass `--snapshot-class=CLASS`, or omit it to auto-disable snapshots |
| VMs can't live-migrate | PVCs use ReadWriteOnce (local storage) | Expected -- use shared storage (Ceph/NFS) with RWX for live migration |

## Development

For CI and testing details, see [`docs/ci-workflow.md`](docs/ci-workflow.md). For git hooks (pre-commit and pre-push), see [`docs/git-hooks.md`](docs/git-hooks.md).
