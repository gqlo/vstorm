# Vstorm

- Scale up hundreds of VMs across multiple namespaces with one command on OpenShift Virtualization, without writing YAML.
- **Cloud-init workload injection** is the core feature: pick a built-in profile with `--cloudinit=FILE`, tune it with repeatable `--env KEY=VALUE`, and every VM runs it at boot.
  Built-ins include **dirty memory** (`--env DIRTY_RATE_FRACTION`) and **HammerDB** TPROC-C (PostgreSQL or SQL Server).
  For HammerDB, `--env VSTORM_SYNC_START=1` makes all VMs [start the run together](docs/workload-result-sync-and-dashboard.md#synchronized-start-start-gate). See the [Workload](#workload) catalog.
- **Self-built minimal guests** (high-density VM testing): a stripped x86_64-only kernel and small rootfs, often on the order of ~80 MB per guest, so you can pack many VMs onto finite CPU and RAM and stress scheduling, networking, and storage. Host the disk where the cluster can import it (for example `--dv-url` or your DataSource). Example layout and image live under [`custom-build-images/`](custom-build-images/).
- **`--profile`**: integrated cluster profiling captures Go runtime pprof data (CPU, heap, mutex, and more) from the KubeVirt control plane during batch runs.

---

- [Prerequisites](#prerequisites)
- [Quick start](#quick-start)
- [Tab completion](#clone-and-setup)
- [Workload](#workload)
- [Cloud-init](#cloud-init)
- [Cluster profiling](#cluster-profiling)
- [Options](#options)
- [How it works](#how-it-works)
- [Development](#development)

---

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

# 7. Delete all resources for a batch (prompts for confirmation)
vstorm --delete=a3f7b2

# 8. Delete all namespaces containing VMs on the cluster
vstorm --delete-all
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
# default (memory-heavy)
vstorm --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml --vms=10 --namespaces=2

# cpu-heavy via env override
vstorm --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml --env WORKLOAD_TYPE=cpu-heavy --vms=5
```

Full presets, min/max, and tunables in [docs/cloud-init-stress-ng-workload.md](docs/cloud-init-stress-ng-workload.md).

### fio (storage I/O)

Random read/write by default; size and pattern via `--env`. Pair with `--data-disk-size`
to exercise a dedicated data disk (`vdb`), which the profile formats and mounts on `/root/data`.

```bash
vstorm --cloudinit=workload/fio/cloudinit-fio-workload.yaml --env FIO_SIZE=2G --vms=5
```

Presets and `--env` tunables in [docs/cloud-init-fio-workload.md](docs/cloud-init-fio-workload.md).
To start all VMs together, add `--env VSTORM_SYNC_START=1` (also works for HammerDB); see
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

### Combined examples (UDN / Service)

```bash
# 1. Layer 2 primary UDN + NodePort (--udn-l2 default subnet 10.132.10.0/16; --service defaults: nodeport, port 22, targetPort 22, nodePort from 32222)
vstorm --udn-l2 --service --vms=10 --namespaces=2

# 1b. UDN with custom subnet CIDR
vstorm --udn-l2=10.200.0.0/16 --service --vms=10 --namespaces=2

# 2. UDN + container disk + NodePort (defaults: port 22, targetPort 22)
vstorm --udn-l2 --service --containerdisk --vms=6 --namespaces=3
# ssh -o PubkeyAuthentication=no root@<node-ip> -p <node-port>  (password: password)

# 3. UDN + ClusterIP (defaults: port 22, targetPort 22; access via pod network from a debug pod in the namespace)
vstorm --udn-l2 --service=clusterip --vms=20 --namespaces=4
# oc -n <batch-id>-ns-1 run -it --rm ssh-debug --image=quay.io/rh_ee_lguoqing/nettools-fedora:latest --restart=Never -- bash
# ssh -o PubkeyAuthentication=no root@svc-clusterip-<batch-id>.<batch-id>-ns-1.svc.cluster.local  (password: password)

# 4. UDN + NodePort: service port 8080, VM targetPort 8080 (nodeport:SERVICE_PORT)
vstorm --udn-l2 --service=nodeport:8080 --vms=10 --namespaces=2

# 5. UDN + NodePort: service port 22, VM targetPort 2222 (nodeport:SERVICE_PORT:TARGET_PORT)
vstorm --udn-l2 --service=nodeport:22:2222 --vms=10 --namespaces=2

# 6. VM Service without UDN (defaults: nodeport, port 22, targetPort 22)
vstorm --service --containerdisk --vms=6 --namespaces=3

# 7. Descheduler stress-ng workload with UDN + NodePort (l2bridge + DHCP networkData; basename labels the batch)
vstorm --memory=8Gi --cores=2 \
  --udn-l2 --service \
  --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml \
  --env STRESS_TOGETHER=0 \
  --env CPU_ACTIVE_PROBABILITY=30 \
  --env MEM_ACTIVE_PROBABILITY=80 \
  --wait --wait-ssh --basename=desched-t1 --vms=11 --namespaces=2
```

## Cloud-init

Cloud-init user-data is stored in a per-namespace Kubernetes Secret and referenced via `cloudInitNoCloud.secretRef`, so there is no size limit and nothing needs to be baked into the disk image.

### Default cloud-init

When `--cloudinit` is omitted, vstorm injects [`workload/shared/cloudinit-default.yaml`](workload/shared/cloudinit-default.yaml) in every create mode (URL, DataSource, container disk). It configures:

- **Root password**: `password`
- **PasswordAuthentication** / **PermitRootLogin**: enabled in sshd
- **Boot timestamp**: `vstorm-boot-timestamp.service` writes `/root/timestamp.txt` and POSTs a boot heartbeat to the default lab collector (`RESULT_SERVER_URL`) unless you override or clear it via `--env` (no workload job)

### Result collector URL

By default vstorm injects:

`RESULT_SERVER_URL=http://n42-h01-b02-mx750c.rdu3.labs.perfscale.redhat.com:8080/v1/results`

so host manifests and guest boot/result POSTs go to that collector. Override with `--env RESULT_SERVER_URL=http://other:8080/v1/results`, or disable with `--env RESULT_SERVER_URL=`.

```bash
# Any mode: default profile (SSH + boot timestamp only)
vstorm --vms=10 --namespaces=2
vstorm --containerdisk --vms=5 --namespaces=1
vstorm --dv-url=http://example.com/disk.qcow2 --vms=5
```

Override with `--cloudinit=FILE` for fio / stress-ng / dirty-mem or a custom profile.

### Custom cloud-init

Use `--cloudinit=FILE` to inject any cloud-init user-data file. Built-in workloads live under
`workload/` — see the [Workload](#workload) section above for the catalog and a per-workload
example (stress-ng, fio, dirty memory).

### Custom VM template

Use `--vm-template=FILE` to supply your own `VirtualMachine` YAML instead of the built-in template. All other templates (Namespace, DataVolume, VolumeSnapshot, cloud-init Secret) remain built-in.

This is the right escape hatch for KubeVirt-specific VM settings that have no dedicated flag: CPU topology (sockets/threads/NUMA/hugepages), node affinity, tolerations, additional network interfaces, GPU passthrough, `dedicatedCpuPlacement`, custom labels, etc.

```bash
# Custom VM with NUMA pinning and a URL-imported disk
vstorm --vm-template=my-vm.yaml --dv-url=http://storage.example.com/rhel9.qcow2 \
       --cores=4 --memory=8Gi --vms=5

# Custom VM with a containerDisk baked in -- DV and VolumeSnapshot are skipped automatically
vstorm --vm-template=my-containerdisk-vm.yaml --cores=4 --memory=8Gi --vms=5
```

Start from a copy of the relevant built-in in `templates/` and modify `spec.domain`. Keep the
`{VM_CPU_CORES}`, `{VM_MEMORY}`, and other `{PLACEHOLDER}` lines so that `--cores`, `--memory`,
and other flags still apply.

VM and related YAML templates ship in the `templates/` directory next to the `vstorm` script; each resource type is picked by **content** (`kind:` and structure), not by filename.

## Cluster profiling

vstorm can profile the KubeVirt control plane during VM creation using the
upstream
[cluster-profiler](https://github.com/kubevirt/kubevirt/blob/main/tools/cluster-profiler/cluster-profiler.go)
tool. The `--profile` flag wraps the normal VM creation flow with profiler
lifecycle management -- `start` begins CPU sampling, your VMs are created, then
`stop` + `dump` retrieves the CPU profile along with point-in-time snapshots of
all other Go pprof profile types (heap, allocs, goroutine, blocking, mutex,
threadcreate). Only CPU profiling requires the start/stop window; all other
profiles are captured as instantaneous snapshots at dump time.

```bash
# Profile all control-plane components during a 20-VM batch creation
vstorm --profile --vms=20 --namespaces=4

# Profile only virt-controller during a 50-VM stress workload run
vstorm --profile=virt-controller --cloudinit=workload/stress-ng/cloudinit-stress-ng-workload.yaml \
  --vms=50 --namespaces=10
```

Results are saved to `logs/profile-{BATCH_ID}/` with one subdirectory per pod,
each containing `cpu.pprof`, `heap.pprof`, `allocs.pprof`, `goroutine.pprof`,
`block.pprof`, `mutex.pprof`, and `threadcreate.pprof`. See
[docs/cluster-profiler.md](docs/cluster-profiler.md) for prerequisites,
feature gate management, and analysis instructions.

## Options

Run `./vstorm -h` from the repo directory to see all options and their defaults (positional arguments `number_of_vms` and `number_of_namespaces` are supported as shortcuts for `--vms` and `--namespaces`).

### UDN L2 networking

`--udn-l2[=CIDR]` enables Layer 2 primary UserDefinedNetwork (OVN) per namespace: namespaces are labeled for primary UDN, a `UserDefinedNetwork` CR is created, and VMs use `l2bridge` instead of default masquerade networking. Omit the CIDR to use the default subnet `10.132.10.0/16`; pass a CIDR (e.g. `--udn-l2=10.200.0.0/16`) to override.

### VM Service

`--service[=TYPE[:PORT[:TARGET_PORT]]]` creates a Kubernetes Service per namespace that load-balances TCP traffic across all VM pods with the batch basename (`kubevirt.io/domain` selector). Works with or without `--udn-l2`.

| Form | Meaning |
|---|---|
| `--service` | NodePort, service port 22, VM targetPort 22 |
| `--service=clusterip` | ClusterIP, port 22 |
| `--service=nodeport:8080` | NodePort, port and targetPort both 8080 |
| `--service=nodeport:22:2222` | NodePort, service port 22, VM targetPort 2222 |

NodePort values are auto-allocated from 32222 upward (one per namespace). OVN load-balances connections across running VM pods in each namespace.

### Other notes

`--volume-mode=Block|Filesystem` sets PVC `volumeMode` (default `Block`). Use `Filesystem` for NFS/NAS storage classes. Access mode is still auto-detected from the StorageProfile for the chosen volume mode unless you pass `--access-mode`.

`--data-disk-size=N` attaches a **blank** second disk (`vdb`) via a DataVolume (opt-in; e.g. `20G`). Omit the flag (or pass `0`) for no data disk. The fio cloud-init formats and mounts it on `/root/data` when present. Root/OS disk size remains `--storage-size`.

KubeVirt sets **no resource limits** by default — only requests. The guest VM cannot exceed `--memory` (enforced by QEMU), and CPU can burst beyond the request to use idle node capacity. Auto-limits only apply if the namespace has a ResourceQuota.

Use `--create-existing-vm` with `--batch-id` to re-apply VM YAML for an existing batch (e.g. after changing `--cores` or `--memory`); without it, VMs that already exist on the cluster are skipped.

## How it works

Each invocation auto-generates a **batch ID** as `vstorm-` plus 6 hex digits (e.g. `vstorm-a3f7b2`), so it always starts with letters. Override with `--batch-id=ID`. This ID is embedded in every resource name and applied as a Kubernetes label, making each run fully isolated.

The tool performs these steps in order:

1. **Create namespaces** -- `{batch}-ns-1`, `{batch}-ns-2`, ...
2. **Create UDN** *(optional, `--udn-l2`)* -- `UserDefinedNetwork` CR per namespace with the chosen subnet
3. **Create base disk** *(snapshot and URL modes only)* -- one DataVolume per namespace, cloned from a DataSource or imported from a URL; skipped in container disk mode
4. **Snapshot base disk** *(snapshot mode only)* -- creates a VolumeSnapshot per namespace for fast cloning; skipped in container disk mode
5. **Create VMs** -- each VM gets its own disk, cloned from the snapshot, DataSource, base PVC, or container image depending on mode
6. **Create VM Services** *(optional, `--service`)* -- NodePort or ClusterIP Service per namespace, load-balancing to VM pods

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

In every create mode, when `--cloudinit` is omitted, [`workload/shared/cloudinit-default.yaml`](workload/shared/cloudinit-default.yaml) is auto-injected (root password `password`, boot-timestamp heartbeat only; no fio/stress workload). Override with `--cloudinit=FILE`.

VMs are distributed evenly across namespaces, with any remainder allocated to the first namespaces.

## Development

### CI workflow

GitHub Actions runs four independent jobs on every push and pull request to `main` (defined in `.github/workflows/test.yaml`):

| Job | Tool | What it checks |
|---|---|---|
| `test` | `bats` | Runs all unit tests (`bats tests/`) |
| `test-python` | `unittest` | Python tests in `cluster-tools/*/tests/` + `workload-hub/tests/` (needs `pip install -r cluster-tools/prometheus/tests/requirements.txt`) |
| `lint-yaml` | `yamllint` | Lints plain YAML (`workload/`, `cluster-tools/prometheus/queries/`, `cluster-tools/prometheus/tests/fixtures/`, `.github/workflows/`) |
| `lint-markdown` | `markdownlint-cli2` | Lints all Markdown files (`**/*.md`) |

All four jobs run in parallel on `ubuntu-latest`. The same checks are also enforced locally by the pre-commit hook (Python tests when `cluster-tools/` or `workload-hub/` paths are staged).

### Pre-commit hook

A git pre-commit hook is included in `hooks/` that automatically runs tests and linters before each commit. To enable it:

```bash
git config core.hooksPath hooks
```

The hook runs only the checks relevant to the files you are committing:

| Staged files | Check |
|---|---|
| `vstorm`, `templates/*`, `cluster-tools/vm/*`, `workload/*`, `tests/*.bats` | `tests/run-bats.sh` |
| `workload-hub/*`, `cluster-tools/*` | `python3 -m unittest discover -s workload-hub/tests -v` + `-s cluster-tools/prometheus/tests -v` + `-s cluster-tools/live-migration/tests -v` |
| `workload/*/*.yaml`, `cluster-tools/prometheus/queries/*.yaml`, `cluster-tools/prometheus/tests/fixtures/*.yaml`, `.github/workflows/*.yaml` | `yamllint` on changed files |
| any staged `*.md` / `*.MD` (e.g. `docs/...`, `cluster-tools/...`) | `markdownlint-cli2` on changed files |

If any check fails, the commit is aborted. Fix the issues and commit again. In emergencies, use `git commit --no-verify` to skip the hook.

### Pre-push hook

A git pre-push hook in `hooks/` is a **blocking** gate (enabled by the same
`git config core.hooksPath hooks`) with two guards:

1. **Direct pushes to `main` are rejected** — open a pull request instead.
2. Each pushed commit (vs `origin/main`) is reviewed via the `claude` CLI in
   headless mode, and the push is **blocked** on an important finding:

| Review | Command | Scope |
|---|---|---|
| Correctness / quality | `/code-review` | each pushed commit |
| Security | `/security-review` | `HEAD` only |

`/code-review` emits findings from a subagent (captured from the streamed
events) in a fixed `file:line — severity — …` form that the hook classifies
directly; `/security-review` is free-form, so a cheap `haiku` model decides
whether it reported anything important. A result that cannot be classified
(empty output or a timeout) **fails closed** (push blocked). A missing `claude`
or `python3` CLI is a warning, not a block. Reviewed tips are marked clean under
`.git/ai-reviewed/` so an unchanged re-push skips re-review.

Environment overrides:

| Variable | Default | Effect |
|---|---|---|
| `VSTORM_SKIP_REVIEW=1` | — | Skip the AI reviews (the `main`-branch guard still applies) |
| `CLAUDE_REVIEW_LEVEL` | `low` | Review effort passed to `/code-review` |
| `CLAUDE_REVIEW_FLAGS` | `--permission-mode bypassPermissions` | Flags for the review `claude` session |
| `CLAUDE_REVIEW_TIMEOUT` | `600` | Per-review cap in seconds (`0` disables the cap) |

After inspecting a flagged finding you can override with
`VSTORM_SKIP_REVIEW=1 git push`.

### Project layout

```
vstorm              # main script
tab-completion/
  vstorm.bash       # Bash tab completion (source to enable)
docs/
  logging.md         # logging, manifests, and logs/ directory structure
  cloud-init-stress-ng-workload.md # cloud-init and stress-ng workload
  cloud-init-fio-workload.md       # cloud-init and fio storage I/O workload
  cloud-init-hammerdb-workload.md  # cloud-init and HammerDB workload
  testing.md         # how tests work, categories, and CI pipeline
cluster-tools/        # cluster observability / perf-analysis / ops (see cluster-tools/cluster-tools.md)
  prometheus/         # prom-query + prom_query_yaml.py + queries/ + tests/
  live-migration/     # migration stats + dirty-rate scripts + tests/
  descheduler/        # compute_euclidean_distance.py
  odf/                # ODF/Ceph PDB + memory watches
  grafana/            # provision-grafana-dashboards.sh
  node/               # node diagnostics (check-ocp-node-nic.sh)
  cluster-config/     # ocp-patch.sh (HCO live-migration + descheduler config)
  vm/                 # virtctl/oc VM-access wrappers (vm-ssh, vm-scp, log-vm, vm-export, install-virtctl)
  node-drain-reboot/  # self-contained node drain/reboot watcher (+ its own tests)
workload-hub/         # workload result collector + dashboard server (see workload-hub/docs/workload-hub.md)
  server.py           # HTTP ingest API + dashboard + per-VM policy control
  webui/              # browser dashboard assets (index.html, app.js, dashboard-lib.js, style.css)
  utils/              # launch scripts, systemd unit, env example, collect/seed helpers
  docs/ tests/        # component doc + Python/JS tests
workload/             # one folder per workload (scripts + cloud-init)
  fio/ stress-ng/ dirty-mem/ hammerdb/
  shared/             # baseline every VM gets (cloudinit-default.yaml, boot-timestamp agent)
hooks/
  pre-commit         # git pre-commit hook (runs tests and linters)
  pre-push           # git pre-push hook (blocks pushes to main + on important review findings)
templates/
  namespace.yaml     # namespace template
  udn-l2.yaml        # UserDefinedNetwork (Layer 2 primary UDN)
  vm-service.yaml    # Service template (NodePort/ClusterIP to VM pods)
  dv.yaml            # DataVolume template (import from URL)
  dv-datasource.yaml # DataVolume template (clone from DataSource)
  volumesnap.yaml    # VolumeSnapshot template
  vm-snap.yaml          # VirtualMachine template (clone from snapshot)
  vm-datasource.yaml    # VirtualMachine template (clone from DataSource, no-snapshot mode)
  vm-clone.yaml         # VirtualMachine template (clone from PVC, URL import mode)
  vm-containerdisk.yaml # VirtualMachine template (container disk, no storage class needed)
  vm-snap-udn.yaml      # VirtualMachine + l2bridge (snapshot mode, UDN)
  vm-datasource-udn.yaml
  vm-clone-udn.yaml
  vm-containerdisk-udn.yaml
  cloudinit-secret.yaml # cloud-init userdata Secret template
tests/
  *.bats            # unit tests (run with: tests/run-bats.sh)
logs/                # created at runtime -- logs and batch manifests
```
