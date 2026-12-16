# Cloud-init and HammerDB workload

Run a [HammerDB](https://www.hammerdb.com/docs6.1/ch01s14.html#d0e755) TPROC-C
(OLTP) database benchmark inside VMs at boot (HammerDB 6.0+). The image provides
HammerDB and the database; cloud-init delivers the run scripts and `HDB_*`
settings, then a one-shot service initializes the database, builds the schema
and runs the benchmark.

- Database memory and CPU settings: [HammerDB tuning](hammerdb-tuning.md).
- VM options (`--cores`, `--memory`, etc.): [README](../README.md#options).

## Contents

- [Quick start](#quick-start)
- [Example: several VM groups in one batch](#example-several-vm-groups-in-one-batch)
- [Example: synchronized run](#example-synchronized-run)
- [Image requirements](#image-requirements)
- [Dedicated database disk](#dedicated-database-disk)
- [Run phases](#run-phases)
- [Settings](#settings)
- [SQL Server](#sql-server)
- [Results and monitoring](#results-and-monitoring)
- [Changing the scripts](#changing-the-scripts)

## Quick start

```bash
# PostgreSQL with the default, small schema
vstorm --batch-id=hdb-default --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --cores=4 --memory=8Gi --vms=5

# Bigger schema, more virtual users, longer run
vstorm --batch-id=hdb-scale --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_WAREHOUSES=50 --env HDB_VU=16 --env HDB_DURATION=30 \
  --cores=8 --memory=16Gi --vms=5
```

Add `-n` to preview without creating anything.

Use a new `--batch-id` for each new run, here and in the single-run examples
below. Rerunning a command with the same ID skips the VMs that already exist, so
new settings do not reach them.

## Example: several VM groups in one batch

This starts three VMs from an image with HammerDB, each with 4 virtual users and
20 warehouses (a 1:5 ratio of `HDB_VU` to `HDB_WAREHOUSES`):

```bash
vstorm --batch-id=mem-tiering-proj --basename=tlb-2 \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_VU=4 --env HDB_WAREHOUSES=20 \
  --data-disk-size=50Gi --cores=4 --memory=8Gi --vms=3
```

> **Important: pass `--batch-id` to keep all VMs in one batch.** Without it, every
> `vstorm` run generates a new batch ID, so the VMs are split into separate
> batches on the cluster and in the dashboard.

To add another group to the batch, run `vstorm` again with the **same**
`--batch-id` and a **new** `--basename` (for example `ksm`). Reusing a basename
does not create more VMs: the ones that already exist are skipped and keep their
old settings. `vstorm --delete=mem-tiering-proj` removes every group in the batch.

## Example: synchronized run

Schema builds finish at different times, so by default each VM starts its
benchmark at a different moment. With `--env VSTORM_SYNC_START=1`, each VM
builds its schema, reports ready to the collector, and waits. Once all VMs are
ready, they start the timed run together.

```bash
vstorm --batch-id=hdb-sync --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --env VSTORM_SYNC_START=1 \
  --env HDB_WAREHOUSES=20 --env HDB_VU=4 \
  --env HDB_RAMPUP=2 --env HDB_DURATION=10 \
  --data-disk-size=50Gi --cores=8 --memory=16Gi --vms=10
```

Results go to the default collector, so no `RESULT_SERVER_URL` is needed. Open
the batch's run page there to follow the run. The **Synchronized
start** panel shows how many VMs are ready, then a countdown, then the first
start time and the spread between VMs. From a terminal:

```bash
curl "http://n42-h01-b02-mx750c.rdu3.labs.perfscale.redhat.com:8080/v1/gate?batch_id=<batch-id>"
```

- The VMs start the run together, so each begins its `HDB_RAMPUP` at the same
  time, and the measured `HDB_DURATION` window follows.
- A VM that has waited `VSTORM_SYNC_START_TIMEOUT` seconds (default 3600) runs
  on its own, and its result says `start_gate: "unsynchronized"`. Raise the
  timeout if schema build times may differ by more than an hour.
- **Start now** on the run page releases the waiting VMs early. VMs still
  building start as soon as they finish, out of step with the rest.
- Create all the VMs with one `vstorm` command and a new batch ID. When several
  commands share a batch ID, the gate can release before the later groups are
  registered.
- The collector must run a version with the `/v1/gate` endpoint and be
  reachable from the guests. See
  [synchronized start](workload-result-sync-and-dashboard.md#synchronized-start-start-gate).

## Image requirements

Bake HammerDB (under `/opt/HammerDB`), the database server and its client
library into a custom QCOW or DataSource, and point vstorm at it with `--dv-url`
or `--datasource`. Do not add the run scripts or `HDB_*` settings: vstorm injects
those at run time. The scripts target RHEL-family guests. The minimal
`openshift-virtualization-os-images` DataSources have neither a database nor
HammerDB, so they fail.

| `HDB_DB` | Server | Client library / driver |
|----------|--------|-------------------------|
| `pg` (default) | `postgresql-server` | `postgresql-libs` (`libpq.so.5`) |
| `mysql` | MySQL (`mysqld`) | `libmysqlclient.so.24` (MySQL **8.4** client; 8.0's `.so.21` is not enough) |
| `maria` | `mariadb-server` | `libmariadb.so.3` |
| `mssql` | `mssql-server` | `msodbcsql18`, `mssql-tools18`, `unixODBC-devel`; see [SQL Server](#sql-server) |

Size the root disk for the OS plus about 100 MB per warehouse (`--storage-size`),
or use a data disk.

## Dedicated database disk

For storage benchmarks, put the database on its own disk, on the storage class
you want to measure:

```bash
vstorm --batch-id=hdb-data-disk --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --data-disk-size=50Gi --storage-class=<class-under-test> \
  --cores=8 --memory=16Gi --vms=5
```

No device name is needed. The workload formats the disk (`xfs` by default) only
when it has no filesystem, so a reboot keeps the database, and it stops if a
different device is already mounted there. The database starts after the mount.

## Run phases

1. **Schema build:** loads `HDB_WAREHOUSES` warehouses. A reboot skips it if the
   schema was already built with the same settings.
2. **Rampup** (`HDB_RAMPUP` minutes): warm-up, not counted.
3. **Measured run** (`HDB_DURATION` minutes): counted toward NOPM (New Order
   transactions per minute) and TPM (all database transactions per minute).

If identical runs vary a lot, try a longer rampup or duration.

## Settings

Set with `--env KEY=VAL` (repeat as needed). Database tuning variables
(`HDB_PG_*`, `HDB_MSSQL_*`) are in [HammerDB tuning](hammerdb-tuning.md).

| Parameter | Description |
|-----------|-------------|
| `HDB_DB` | `pg` (default), `mysql`, `maria`, `mssql` |
| `HDB_WAREHOUSES` | Schema size in warehouses (default `4`) |
| `HDB_VU` | Virtual users (default `4`) |
| `HDB_RAMPUP` | Rampup minutes (default `2`) |
| `HDB_DURATION` | Measured minutes (default `5`) |
| `HDB_TIMEPROFILE` | Per-transaction latency: `true` (default) or `false` |
| `HDB_DATA_DISK` | Database block device; set automatically by `--data-disk-size` |
| `HDB_DATA_FSTYPE` | Data disk filesystem (default `xfs`) |
| `HDB_DATA_MOUNT` | Data disk mount point (default depends on the engine; fixed at `/var/opt/mssql` for SQL Server) |
| `RESULT_SERVER_URL` | Collector URL, to override the default |

The database passwords are lab values and the profile enables root SSH with a
default password, so change them outside a lab. The root password is in the
cloud-init profile, and SQL Server takes `HDB_MSSQL_SA_PASSWORD`. For
PostgreSQL, MySQL and MariaDB, edit `hammerdb_workload.sh`, `build.tcl` and
`run.tcl` together, because the passwords must match.

## SQL Server

To install the packages in a RHEL 9 image:

```bash
curl -fsSL https://packages.microsoft.com/config/rhel/9/mssql-server-2025.repo \
  -o /etc/yum.repos.d/mssql-server-2025.repo
curl -fsSL https://packages.microsoft.com/config/rhel/9/prod.repo \
  -o /etc/yum.repos.d/mssql-release.repo
dnf install -y mssql-server
ACCEPT_EULA=Y dnf install -y mssql-tools18 unixODBC-devel
```

Do not run `mssql-conf setup` in the image: the workload runs it at first boot.
If the image is already configured and you use no data disk, set
`HDB_MSSQL_SA_PASSWORD` to the image's `sa` password.

| Env var | Meaning | Default |
|---------|---------|---------|
| `HDB_MSSQL_ACCEPT_EULA` | `Y` accepts Microsoft's [license terms](https://aka.ms/useterms); unset or empty means `Y`, and any other value stops the run | `Y` |
| `HDB_MSSQL_SA_PASSWORD` | `sa` password; at least 8 characters from 3 of 4 character classes. The default is public and for test environments only | `Vstorm-Hdb-1` |
| `HDB_MSSQL_PID` | Edition. SQL Server 2022 images need `Developer` | `EnterpriseDeveloper` |
| `HDB_MSSQL_MEMORY_MB` | Server memory limit in MB (at least 2048) | 60% of the VM's RAM |

```bash
vstorm --batch-id=hdb-mssql --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --env HDB_DB=mssql \
  --data-disk-size=50Gi --cores=4 --memory=8Gi --vms=1
```

For memory, parallelism and `tempdb` settings, see
[SQL Server tuning](hammerdb-tuning.md#sql-server).

With a data disk, the whole of `/var/opt/mssql` (system databases, `tempdb`,
`tpcc` and logs) is on that disk. Developer editions are for non-production use,
and Microsoft's license terms may restrict publishing benchmark results.

## Results and monitoring

Each run POSTs its NOPM, TPM and settings to the
[result collector](workload-result-sync-and-dashboard.md). With
`HDB_TIMEPROFILE=true` the result also has per-transaction latency percentiles,
and the dashboard shows New Order p95/p99. Profiling adds some overhead, so
compare runs only when they use the same setting. NOPM and TPM are stored but
not yet charted.

From the host (set `STRESS_WORKLOAD_PASSWORD` to the VM root password):

```bash
cluster-tools/vm/log-vm -u hammerdb-workload.service <vm-name> <namespace> [lines]
```

Inside the VM:

```bash
journalctl -u hammerdb-workload.service -f
cat /root/hammerdb-result.txt    # NOPM / TPM once the run completes
ls /root/hammerdb-results/       # JSON reports and the posted payload
```

## Changing the scripts

The scripts and unit live in [`workload/hammerdb/`](../workload/hammerdb/).
vstorm splices them into the cloud-init Secret through the `{HAMMERDB_*}`
placeholders in the profile.

- End Tcl scripts with `exit`, not HammerDB's `quit`, which makes
  `hammerdbcli` exit 1 in headless runs.
- HammerDB can log a failed build and still exit 0, so the workload also checks
  the build log. Those patterns depend on the HammerDB version.
