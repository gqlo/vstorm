# Cloud-init and HammerDB workload

> **Status: implemented.** The run scripts and unit under `workload/hammerdb/`,
> the `workload/hammerdb/cloudinit-hammerdb-workload.yaml` profile, the
> `{HAMMERDB_*}` splice wiring in `vstorm`, and the guest-side result-sync (JSON
> emission + collector POST) all ship. Targets **HammerDB 6.0+** (the modern
> `jobs` interface; `runtimer`/`waittocomplete` are deprecated and unused). The
> one piece still open is **first-class dashboard rendering of NOPM/TPM**: the
> collector stores the full result JSON, but does not yet chart HammerDB metrics
> the way it charts fio IOPS/bandwidth (see [Monitoring](#monitoring)).

Run a [HammerDB](https://www.hammerdb.com/docs6.1/ch01s14.html#d0e755) TPROC-C
(OLTP) database benchmark inside VMs at boot. This plan follows the same pattern
as the [fio](cloud-init-fio-workload.md) and
[stress-ng](cloud-init-stress-ng-workload.md) workloads: a script and systemd unit
delivered through cloud-init, tuned through `vstorm --env`.

Unlike fio/stress-ng, HammerDB needs **a database running in the guest** and the
**HammerDB CLI** (`hammerdbcli`). Both are **pre-installed in the image**; the
cloud-init profile then only initializes the DB, builds the schema once, and runs
the benchmark. The run scripts and `HDB_*` parameters are delivered through the
cloud-init Secret, so one image serves every run configuration.

For VM CPU/memory options (`--cores`, `--memory`, etc.), see the main
[README](../README.md#options).

## Quick start: example commands

| Goal | Command |
|------|---------|
| Default (PostgreSQL TPROC-C) | `vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml --cores=4 --memory=8Gi --vms=5` |
| Bigger schema + more virtual users | `vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml --env HDB_WAREHOUSES=20 --env HDB_VU=8 --cores=8 --memory=16Gi --vms=5` |
| Longer run | `vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml --env HDB_RAMPUP=5 --env HDB_DURATION=30 --vms=5` |
| Dry-run to preview | `vstorm -n --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml --vms=3` |

Defaults target a **small, self-contained** run (a few warehouses) so it
completes on modest VMs. Scale up with `--env` and larger `--cores`/`--memory`.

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
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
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

## Image requirements and recommendation

**Pre-install HammerDB and the database engine(s) in the image.** Build a **custom
QCOW / DataSource** with HammerDB unpacked under `/opt/HammerDB`, the server you
intend to benchmark, and that engine’s **client library** already on the dynamic
linker path. Keep the image **generic**: do *not* bake the run scripts or
benchmark parameters into it. cloud-init plus the Secret deliver the run logic and
the `HDB_*` parameters at boot, so one image can serve every schema size and
(supported) engine. This is faster, deterministic, and works on **air-gapped**
clusters with no outbound network — a first-boot HammerDB download is the slowest
and most failure-prone step, and this avoids it.

Pick `HDB_DB` to match what the image contains (`pg`, `mysql`, `maria`, or `mssql`).
Server packages alone are not enough — HammerDB’s drivers load the client `.so`
at schema build / run time:

| `HDB_DB` | Server (examples) | Client library / driver |
|----------|-------------------|-------------------------|
| `pg` (default) | `postgresql-server` | `postgresql-libs` / `libpq` (`libpq.so.5`) |
| `mysql` | MySQL server (`mysqld`) | HammerDB 6.1 needs **`libmysqlclient.so.24`** (MySQL **8.4** client). MySQL 8.0’s `.so.21` is not enough — bake 8.4 libs (or a 8.4 tarball lib dir + `/etc/ld.so.conf.d/`) |
| `maria` | `mariadb-server` | `libmariadb.so.3` (MariaDB client) |
| `mssql` | `mssql-server` | `msodbcsql18` (ODBC Driver 18), plus `mssql-tools18` for `sqlcmd`/`bcp` and `unixODBC-devel`. See [SQL Server](#sql-server-hdb_dbmssql) |

Missing client libs fail every virtual user (e.g. Postgres: `Failed to load Pgtcl` /
`libpq.so.5: cannot open shared object file`).

The guest still needs the DB **initialized and started** at boot; the orchestration
script does that per engine (Postgres `postgresql-setup`, MySQL
`mysqld --initialize-insecure`, MariaDB `mysql_install_db` /
`mariadb-install-db`). It targets **RHEL-family** guests; adapt package/unit
names for other distros.

**OCP OS images** (DataSources from `openshift-virtualization-os-images`, e.g.
`rhel9`) are **minimal**: no DB, no HammerDB. They will fail here. Prefer a custom
DataSource or `--dv-url` (HTTPS, pinned digest) you control, built from one of them
with HammerDB + the DB added. See the
[fio doc](cloud-init-fio-workload.md#image-requirements-and-recommendation)
for the full rationale.

Size the root disk for the database: `HDB_WAREHOUSES` × ~100 MB plus the OS. Raise
`--storage-size`, or run the database on a **dedicated data disk** (recommended for
storage benchmarking — see below).

## Dedicated DB disk (recommended for storage benchmarks)

By default the database lives on the root filesystem, so `NOPM`/`TPM` mix the OS's
own I/O with the database's. To isolate DB I/O — and to put `PGDATA` on the exact
storage class you want to measure — attach a blank data disk and point the database
at it:

```bash
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --data-disk-size=50Gi --storage-class=<class-under-test> \
  --cores=8 --memory=16Gi --vms=5
```

`--data-disk-size` attaches a blank **block** volume and stamps it with a stable
serial, so it appears in the guest at a deterministic
`/dev/disk/by-id/virtio-vstormdata` path (independent of `vda`/`vdb` kernel naming).
vstorm auto-injects that path as the guest env var `VSTORM_DATA_DISK`, and the
workload defaults `HDB_DATA_DISK` to it — so **you don't hardcode a device name**.
(Set `--env HDB_DATA_DISK=…` or `--env VSTORM_DATA_DISK=…` only to override.) At boot
the workload script:

- formats the disk (`HDB_DATA_FSTYPE`, default `xfs`) **only when it has no
  filesystem** — a reboot re-mounts the existing database instead of wiping it;
- mounts it at `HDB_DATA_MOUNT` (default: `PGDATA`'s parent, `/var/lib/pgsql`) and
  keeps `PGDATA` a **subdirectory** of that mount. Mounting the parent (not `PGDATA`
  itself) means a filesystem that seeds `lost+found` at its root (`ext4`) can't make
  the data directory non-empty and break `initdb`;
- if the mount point is already mounted, verifies it is backed by `HDB_DATA_DISK`
  (and aborts on a different device) rather than silently running on the wrong volume;
- fixes ownership/SELinux context before `initdb`.

`PGDATA` stays at its RHEL default (`/var/lib/pgsql/data`), so `postgresql.service`
needs no unit override. With a data disk, PostgreSQL is **started by the workload
after the mount** and is *not* enabled to auto-start, so a reboot always mounts the
disk before the database comes up. Size the data disk for the schema
(`HDB_WAREHOUSES` × ~100 MB). Omit `--data-disk-size` to keep the database on the
root disk (default, PostgreSQL enabled as usual).

## Run at boot

```bash
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml --vms=5 --namespaces=2
```

The image already has the DB + HammerDB. vstorm injects the build/run Tcl scripts
and the workload script into the cloud-init Secret, which cloud-init writes to
`/opt`, then enables `hammerdb-workload.service` (**one-shot**: init DB → build
schema → run benchmark → exit). Pass `HDB_*` once via `vstorm --env`.

**Result sync emits JSON and POSTs it.** `run.tcl` exports the benchmark as a
structured JSON report via the HammerDB 6.0+ `jobs` interface (`jobs format JSON`
then `jobs <jobid> save`), and `hammerdb_workload.sh` wraps NOPM/TPM plus the raw
report into vstorm's canonical payload (`workload_kind: "hammerdb"`) and POSTs it
to `RESULT_SERVER_URL` with retry + a pending spool — mirroring
[`report_result` in workload/fio/fio_workload.sh](../workload/fio/fio_workload.sh).
For `HDB_DB=pg`, the payload's `workload` object also lists every `HDB_PG_*` tuning
variable in the table below: the string given when set, `null` when unset (engine
default), so a result shows the settings it ran with. A top-level `pg_effective`
object adds what PostgreSQL actually used for those parameters, defaults included, read
from `pg_settings` after the server starts: `value`, `unit` and `source` (`default`,
`configuration file`, ...). It is omitted when the query returns nothing.
It also still writes `/root/hammerdb-result.txt` for humans. See
[workload result sync and dashboard](workload-result-sync-and-dashboard.md). Set
`RESULT_SERVER_URL` via `--env` (vstorm auto-injects `VSTORM_BATCH_ID`).

**Latency.** With `HDB_TIMEPROFILE=true`, the report's `latency` object holds
calls, min/avg/max, p25–p99, standard deviation and time ratio for each
transaction, taken from the all-virtual-user summary in HammerDB's time profile.
The dashboard shows New Order p95/p99 per VM. The results CSV has p50/p95/p99
for every transaction.
Profiling adds some overhead, so compare NOPM/TPM only between runs with the
same setting.

## Run phases: build, rampup, duration

Each VM goes through three steps in order:

1. **Schema build** (`build.tcl`): creates the TPROC-C tables and loads
   `HDB_WAREHOUSES` warehouses of data. A reboot skips this step if the schema
   was already built with the same settings.
2. **Rampup** (`HDB_RAMPUP` minutes): a warm-up. The virtual users run
   transactions, but they do not count toward NOPM/TPM. Its main purpose is to
   bring frequently used data from disk into the database's cache in RAM.
3. **Measured run** (`HDB_DURATION` minutes): the same load, now counted toward
   NOPM/TPM.

With the defaults, that is 2 minutes of rampup and 5 minutes of measurement, after
the build. NOPM is New Order transactions per minute; TPM counts all database
transactions per minute.

If results vary a lot between identical runs, try a longer rampup or duration,
for example `--env HDB_RAMPUP=5 --env HDB_DURATION=30`. Data that does not fit
in the cache is still read from disk during the measured run, and writes go to
disk throughout, so storage speed still affects the score.

## Tuning: env overrides

Override with `--env KEY=VAL` (repeat as needed):

| Parameter | Description |
|-----------|-------------|
| `HDB_DB` | Database: `pg` (default), `mysql`, `maria`, `mssql` |
| `HDB_WAREHOUSES` | TPROC-C schema size in warehouses (default `4`) |
| `HDB_VU` | Virtual users (benchmark clients; default `4`) |
| `HDB_RAMPUP` | Ramp-up minutes before measurement (default `2`) |
| `HDB_DURATION` | Measured run minutes (default `5`) |
| `HDB_TIMEPROFILE` | Per-transaction latency via HammerDB's time profiler: `true` (default) or `false` |
| `HDB_DATA_DISK` | Block device for the engine datadir; defaults to `VSTORM_DATA_DISK` (auto-injected for `--data-disk-size`); both unset = root disk |
| `HDB_DATA_FSTYPE` | Filesystem for the data disk (default `xfs`) |
| `HDB_DATA_MOUNT` | Mount point for the data disk (Postgres default: `PGDATA`'s parent; MySQL/MariaDB: `/var/lib/vstorm-dbdata`; SQL Server: `/var/opt/mssql`, not changeable with a data disk); datadir is a subdirectory of it |
| `RESULT_SERVER_URL` | Collector results URL for the post-run JSON POST |
| `VSTORM_BATCH_ID` / `VSTORM_VM_NAME` | Auto-injected by vstorm for result join |

Lab credentials (must match `build.tcl` / `run.tcl`): Postgres `postgres`/`postgres` +
`tpcc`/`tpcc`; MySQL `root`/`mysql` (native password for TCP without SSL: enabled
by default on MySQL ≤ 8.3, enabled via a generated `vstorm-auth.cnf` on 8.4+,
and dropped for the server default on 9.x where the plugin was removed); MariaDB
`root`/`maria`. MySQL/MariaDB Tcl scripts connect to
`127.0.0.1` (not `localhost`) so HammerDB uses TCP instead of a wrong Unix socket.

```bash
# Larger schema and more virtual users (PostgreSQL default)
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_WAREHOUSES=50 --env HDB_VU=16 \
  --cores=8 --memory=16Gi --vms=5

# MySQL smoke (image must include mysqld + libmysqlclient)
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_DB=mysql --env HDB_WAREHOUSES=4 --env HDB_VU=4 \
  --cores=4 --memory=8Gi --vms=1 --wait

# Collect results to the dashboard collector (JSON POST after the run)
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_WAREHOUSES=20 --env HDB_VU=8 \
  --env RESULT_SERVER_URL=http://<reachable-host>:8080/v1/results \
  --cores=8 --memory=16Gi --vms=5 --wait
```

### PostgreSQL tuning (`HDB_DB=pg`)

Optional. Leave a variable unset to keep PostgreSQL's own default. Values are
applied before the server starts (a running server is restarted if needed), and the
effective values are printed in the VM log.

| Env var | PostgreSQL setting | Default | Example | Unit |
|---------|--------------------|---------|---------|------|
| `HDB_PG_SHARED_BUFFERS` | `shared_buffers` (DB page cache, allocates RAM) | 128 MB | `2GB` | size |
| `HDB_PG_EFFECTIVE_CACHE_SIZE` | `effective_cache_size` (planner hint, allocates nothing) | 4 GB | `6GB` | size |
| `HDB_PG_WORK_MEM` | `work_mem` (per sort or hash operation) | 4 MB | `16MB` | size |
| `HDB_PG_MAINTENANCE_WORK_MEM` | `maintenance_work_mem` (VACUUM, CREATE INDEX) | 64 MB | `512MB` | size |
| `HDB_PG_MAX_WORKER_PROCESSES` | `max_worker_processes` (pool for all parallel workers) | 8 | `16` | count |
| `HDB_PG_MAX_PARALLEL_WORKERS` | `max_parallel_workers` (parallel workers system-wide) | 8 | `12` | count |
| `HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER` | `max_parallel_workers_per_gather` (workers per query, `0` = off) | 2 | `4` | count |
| `HDB_PG_MAX_PARALLEL_MAINTENANCE_WORKERS` | `max_parallel_maintenance_workers` (workers for index build, `0` = off) | 2 | `4` | count |
| `HDB_PG_AUTOVACUUM_MAX_WORKERS` | `autovacuum_max_workers` (concurrent autovacuum workers) | 3 | `5` | count |
| `HDB_PG_JIT` | `jit` (JIT compilation of queries) | version-dependent | `on`, `off` | on/off |
| `HDB_PG_MAX_CONNECTIONS` | `max_connections` (concurrent backends; keep at least `HDB_VU`) | 100 | `200` | count |

```bash
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_PG_SHARED_BUFFERS=4GB --env HDB_PG_EFFECTIVE_CACHE_SIZE=12GB \
  --env HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER=4 \
  --cores=8 --memory=16Gi --data-disk-size=50G --vms=1
```

- Sizes are a whole number plus `kB`, `MB`, `GB` or `TB` (case-sensitive), such as
  `512MB`. Percentages and bare numbers are rejected.
- Counts are whole numbers; `jit` takes `on` or `off`. A limit above the worker pool it draws from (a
  `max_parallel_workers` above `max_worker_processes`, for instance) prints a warning,
  because PostgreSQL silently caps it.
- A bad value stops the run before the database is created.
- Defaults, restart rules, and the official documentation links are in
  [PostgreSQL memory and CPU tuning](hammerdb-tuning.md).

### SQL Server (`HDB_DB=mssql`)

The image needs HammerDB, `mssql-server`, `mssql-tools18` and `unixODBC-devel`.
On RHEL 9:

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
| `HDB_MSSQL_ACCEPT_EULA` | Must be `Y`: accepts Microsoft's [license terms](https://aka.ms/useterms) | unset (run stops) |
| `HDB_MSSQL_SA_PASSWORD` | `sa` password; at least 8 characters from 3 of 4 character classes. The default is public and for test environments only | `Vstorm-Hdb-1` |
| `HDB_MSSQL_PID` | Edition. SQL Server 2022 images need `Developer` | `EnterpriseDeveloper` |
| `HDB_MSSQL_MEMORY_MB` | Server memory limit in MB (at least 2048) | 60% of the VM's RAM |

```bash
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --env HDB_DB=mssql --env HDB_MSSQL_ACCEPT_EULA=Y \
  --data-disk-size=50Gi --cores=4 --memory=8Gi --vms=1
```

For memory, parallelism and `tempdb` settings, see
[SQL Server tuning](hammerdb-tuning.md#sql-server).

With a data disk, the whole of `/var/opt/mssql` (system databases, `tempdb`,
`tpcc` and logs) is on that disk. Developer editions are for non-production use,
and Microsoft's license terms may restrict publishing benchmark results.

## The cloud-init profile

The profile is
[workload/hammerdb/cloudinit-hammerdb-workload.yaml](../workload/hammerdb/cloudinit-hammerdb-workload.yaml).
It mirrors the fio/stress-ng profiles: a slim `#cloud-config` that carries only the
`{VSTORM_GUEST_ENV}` env block and the `{HAMMERDB_*}` / `{VSTORM_BOOT_*}`
placeholders (each alone on its `content: |` line), which vstorm fills from the
standalone files at run time. `runcmd` enables `vstorm-boot-timestamp.service` then
`hammerdb-workload.service`.

### The injected scripts (`workload/hammerdb/`)

The placeholders above are the single source of truth for the run logic and the
unit; they live as files under `workload/hammerdb/` and vstorm substitutes each one
into the cloud-init Secret at run time (see
[How vstorm injects the scripts](#how-vstorm-injects-the-scripts)).
Because HammerDB and the database are **already in the image**, the orchestration
script only initializes the DB, builds the schema once, and runs the benchmark —
there is no package install or HammerDB download.

These files already exist in the repo — they are the single source of truth for
the run logic and the unit; vstorm fills the placeholders above from them. Read
them directly:

- [`workload/hammerdb/build.tcl`](../workload/hammerdb/build.tcl) — TPROC-C schema
  build (CLI / autopilot mode).
- [`workload/hammerdb/run.tcl`](../workload/hammerdb/run.tcl) — TPROC-C timed run.
- [`workload/hammerdb/hammerdb_workload.sh`](../workload/hammerdb/hammerdb_workload.sh)
  — defaults, DB init, schema build + timed run.
- [`workload/hammerdb/hammerdb-workload.service`](../workload/hammerdb/hammerdb-workload.service)
  — one-shot systemd unit.

Notes:

- `hammerdbcli auto <script>` runs a Tcl script non-interactively (autopilot /
  CLI mode) — the same build/run flow the
  [HammerDB CLI docs](https://www.hammerdb.com/docs6.1/ch01s14.html#d0e755)
  automate in a pipeline.
- `$env(HDB_*)` reads the values vstorm injected into
  `/etc/default/vstorm-guest-env` (exported by `hammerdb_workload.sh`).
- `diset` keys are **DB-specific** (`pg_*`, `mysql_*`, `maria_*`, `mssqls_*`).
  `build.tcl` / `run.tcl` branch on `$env(HDB_DB)`; `hammerdb_workload.sh`
  initializes, starts, and drops `tpcc` for that engine.
- **Job JSON.** `run.tcl` parses the hex job id and prints `VSTORM_JOBID …`.
  `hammerdb_workload.sh` then writes `hdb_<jobid>.json` from the run log
  (NOPM/TPM/result line). HammerDB 6.1.x’s `jobs save` is broken, and
  `[jobs id result]` returns empty to Tcl while only printing to stdout — so
  the report is built in the shell. The collector payload always carries
  `nopm`/`tpm`; `hammerdb_report` embeds that JSON when present.
- **End scripts with Tcl `exit`, not HammerDB `quit`.** In headless
  `hammerdbcli auto` runs, `quit` goes through `TclReadLine::doExit`, whose
  teardown fails with `can't rename ::_unknown` when the readline unknown-handler
  was never installed — `hammerdbcli` then exits 1 even after a successful
  schema build or benchmark. `build.tcl` / `run.tcl` use the Tcl builtin `exit`.
- **Build robustness.** `set -euo pipefail` only catches a non-zero `hammerdbcli`
  exit, but HammerDB can log a failed build/run while the process exits 0. The
  orchestration script therefore captures the build log, aborts before the timed
  run unless the log shows completion with no error lines, and writes a
  `/var/lib/vstorm-hammerdb-build.done` sentinel so a reboot skips an
  already-built schema instead of rebuilding it or running against a half-built
  one. The completion/error grep patterns are **HammerDB-version-specific** —
  validate them against your release before relying on them.
- **Credentials.** Like the sibling fio/stress-ng profiles, this skeleton sets a
  default root password and enables root password SSH for lab convenience, and
  uses fixed `postgres`/`tpcc` DB passwords. Replace these with your own
  credentials (or SSH keys) for any non-lab environment.

## Building the image

The image is the only custom artifact. Build a QCOW / DataSource with the database
and HammerDB installed and **nothing workload-specific** — use whatever image-build
tool you prefer (virt-manager, `guestfish`, Packer, a Containerfile, or a manual
install in a running VM you then snapshot). What to bake in:

| Path in image | Source |
|---------------|--------|
| `/opt/HammerDB` (→ `HammerDB-<ver>`) | HammerDB release, unpacked |
| Engine matching `HDB_DB` | `postgresql-server`, MySQL/`mysqld`, and/or `mariadb-server` — orchestration initializes on first boot |
| Client libs | `postgresql-libs`/`libpq`; `libmysqlclient`; MariaDB client |

Do **not** bake the run scripts, the systemd unit, or the `HDB_*` parameters into
the image: vstorm injects those into the cloud-init Secret at run time (next
section), so one image serves every run configuration. Point vstorm at the image
with `--dv-url` / `--datasource`.

## How vstorm injects the scripts

The run scripts stay the single source of truth under `workload/hammerdb/`, and
vstorm substitutes each one into the cloud-init **Secret** at run time — no custom
image step for them, and no new object type. vstorm splices workload files (e.g.
`{FIO_WORKLOAD_SCRIPT}`, `{VSTORM_BOOT_SCRIPT}`) via a placeholder→file map
(`_ci_file_splices` in `vstorm`) alongside `{VSTORM_GUEST_ENV}`; the HammerDB
entries are registered there.

**How it works.** vstorm splices the workload files and `{VSTORM_GUEST_ENV}` into
the userdata before base64-encoding it into the cloud-init Secret. Each HammerDB
placeholder sits alone on an indented line and maps to a file vstorm fills in at run
time, reusing the existing indent/substitution machinery:

| Placeholder | Filled from |
|-------------|-------------|
| `{HAMMERDB_BUILD_TCL}` | `workload/hammerdb/build.tcl` |
| `{HAMMERDB_RUN_TCL}` | `workload/hammerdb/run.tcl` |
| `{HAMMERDB_WORKLOAD_SCRIPT}` | `workload/hammerdb/hammerdb_workload.sh` |
| `{HAMMERDB_WORKLOAD_SERVICE}` | `workload/hammerdb/hammerdb-workload.service` |

```yaml
write_files:
  - path: /opt/cloudinit-hammerdb/build.tcl
    permissions: '0644'
    content: |
      {HAMMERDB_BUILD_TCL}
```

This keeps the inline script blobs out of the profile with the **smallest** change:
one delivery channel (the Secret), no extra disk, no guest mount, works on any image
and air-gapped. Capacity is not a concern — a Secret holds up to **1 MiB**, and the
largest current profile (`cloudinit-fio-workload.yaml`, with its workload script
spliced in) uses only ~3.7% of that; the HammerDB scripts are smaller.

**Why not a ConfigMap.** A ConfigMap would make a script a standalone cluster
object, but it is a poor fit here: KubeVirt surfaces a ConfigMap as a read-only
**iso9660 disk**, not a guest file, so each VM gains **an extra disk** and the guest
must `mount` it at a `by-id`/serial device path that is KubeVirt-version-dependent.
It also needs **new per-namespace plumbing** and carries the **same 1 MiB limit** as
the Secret, so it buys no capacity. Choose it only if the scripts must exist as
inspectable cluster objects in their own right.

## Monitoring

From the host, use **cluster-tools/vm/log-vm** (uses `virtctl ssh`; set
`STRESS_WORKLOAD_PASSWORD` to the VM root password from your cloud-init):

```bash
cluster-tools/vm/log-vm -u hammerdb-workload.service <vm-name> <namespace> [lines]
```

Inside a VM (via `virtctl console` or SSH):

```bash
systemctl status hammerdb-workload.service
journalctl -u hammerdb-workload.service -f
cat /root/hammerdb-result.txt              # NOPM / TPM once the run completes
ls /root/hammerdb-results/                 # hdb_<jobid>.json (from jobs result) + payloads
cat /root/hammerdb-results/tproc-c-payload.json   # canonical result POSTed to the collector
```

When `RESULT_SERVER_URL` is set, the collector stores the full JSON payload (with
`nopm`, `tpm`, and the raw `hammerdb_report`) for each run. Charting NOPM/TPM in the
dashboard the way fio IOPS/bandwidth is charted is a follow-up — the data is
captured, it is just not yet rendered as HammerDB-specific metrics.

---

## Design and internals

### End-to-end flow

1. User runs vstorm with `--cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml`
   against an image that already has the DB + HammerDB installed.
2. vstorm replaces `{VSTORM_GUEST_ENV}` with `--env` lines and the script
   placeholders (`{HAMMERDB_*}`) with the files from `workload/hammerdb/`,
   base64-encodes the userdata, and injects it into the cloud-init Secret template
   (one Secret per namespace; each VM references it via `cloudInitNoCloud.secretRef`).
3. On first boot the guest runs cloud-init (`write_files`, `runcmd`), which enables
   `hammerdb-workload.service`.
4. The service initializes PostgreSQL, builds the TPROC-C schema (`build.tcl`), then
   runs the timed benchmark (`run.tcl`) and exits.

### Cloud-init modules used

| Module | Purpose |
|--------|---------|
| **write_files** | Tcl build/run scripts, orchestration script, systemd unit, `/etc/default/vstorm-guest-env` (scripts injected from `workload/hammerdb/`). |
| **runcmd** | SSH config, `daemon-reload`, enable + start `hammerdb-workload.service`. |

### File layout

| Location | Role |
|----------|------|
| **workload/hammerdb/cloudinit-hammerdb-workload.yaml** | The cloud-init profile (slim: env + placeholders only). |
| **workload/hammerdb/{build.tcl,run.tcl,hammerdb_workload.sh,hammerdb-workload.service}** | The run scripts + unit vstorm injects into the Secret. |
| **templates/cloudinit-secret.yaml** | Secret template with `userdata: {CLOUDINIT_B64}`. |
| **vstorm** | Reads the profile, replaces `{VSTORM_GUEST_ENV}` + `{HAMMERDB_*}`, base64-encodes, substitutes into the template. |

### References

- [HammerDB CLI / pipeline automation](https://www.hammerdb.com/docs6.1/ch01s14.html#d0e755) — autopilot build/run commands
- [PostgreSQL memory and CPU tuning](hammerdb-tuning.md) — tuning table, rules, and sources
- [cloud-init and fio workload](cloud-init-fio-workload.md) — sibling storage workload (full result-sync boilerplate)
- [cloud-init and stress-ng workload](cloud-init-stress-ng-workload.md) — sibling CPU/memory workload
- [workload result sync and dashboard](workload-result-sync-and-dashboard.md) — result push + collector/dashboard
- [README.md](../README.md) — Custom cloud-init section
