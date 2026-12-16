# HammerDB workload: database memory and CPU tuning

Settings you can pass to the [HammerDB workload](cloud-init-hammerdb-workload.md)
with `--env`. The sections below up to [SQL Server](#sql-server) apply to
`HDB_DB=pg`; leave a variable unset to keep PostgreSQL's default.
Defaults and behavior were checked against the PostgreSQL 19 documentation on
2026-12-15.

> **Note:** `HDB_DB` defaults to `pg`. To benchmark SQL Server, pass
> `--env HDB_DB=mssql`, which accepts Microsoft's
> [license terms](https://aka.ms/useterms) by default; without `HDB_DB=mssql`,
> the `HDB_MSSQL_*` settings are ignored with a warning.

## Tuning table

| Area | Env var | PostgreSQL setting | Default | Example |
|------|---------|--------------------|---------|---------|
| Memory | `HDB_PG_SHARED_BUFFERS` | [`shared_buffers`][sb]: DB page cache, allocates RAM | 128 MB | `2GB` |
| Memory | `HDB_PG_EFFECTIVE_CACHE_SIZE` | [`effective_cache_size`][ecs]: planner hint, allocates nothing | 4 GB | `6GB` |
| Memory | `HDB_PG_WORK_MEM` | [`work_mem`][wm]: per sort or hash operation, so total use scales with queries and connections | 4 MB | `16MB` |
| Memory | `HDB_PG_MAINTENANCE_WORK_MEM` | [`maintenance_work_mem`][mwm]: VACUUM, CREATE INDEX | 64 MB | `512MB` |
| CPU | `HDB_PG_MAX_WORKER_PROCESSES` | [`max_worker_processes`][mwp]: pool every parallel worker comes from | 8 | `16` |
| CPU | `HDB_PG_MAX_PARALLEL_WORKERS` | [`max_parallel_workers`][mpw]: parallel workers system-wide | 8 | `12` |
| CPU | `HDB_PG_MAX_PARALLEL_WORKERS_PER_GATHER` | [`max_parallel_workers_per_gather`][mpwg]: workers per query (`0` = off) | 2 | `4` |
| CPU | `HDB_PG_MAX_PARALLEL_MAINTENANCE_WORKERS` | [`max_parallel_maintenance_workers`][mpmw]: workers for index build (`0` = off) | 2 | `4` |
| CPU | `HDB_PG_AUTOVACUUM_MAX_WORKERS` | [`autovacuum_max_workers`][amw]: concurrent autovacuum workers | 3 | `5` |
| CPU | `HDB_PG_JIT` | [`jit`][jit]: JIT compilation of queries (costs CPU to compile) | version-dependent | `on`, `off` |
| Connections | `HDB_PG_MAX_CONNECTIONS` | [`max_connections`][mc]: concurrent backends, one process each | 100 | `200` |

```bash
vstorm --batch-id=mem-tiering-proj --basename=hammerdb-tuning \
  --storage-class=lvms-lvm-d37-h14-000-r660-ssd-storage \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --env HDB_VU=4 --env HDB_WAREHOUSES=20 \
  --env HDB_PG_SHARED_BUFFERS=2GB \
  --env HDB_PG_MAX_WORKER_PROCESSES=16 \
  --data-disk-size=50Gi --cores=4 --memory=8Gi --vms=2
```

## Rules

- **Sizes:** a whole number plus `kB`, `MB`, `GB` or `TB` (case-sensitive), such as
  `512MB` or `2GB`. Percentages and bare numbers are rejected, because PostgreSQL
  would read a bare number as 8 kB pages or kB depending on the setting.
- **Counts:** whole numbers within PostgreSQL's range; `0` is valid where PostgreSQL
  allows it (not for `autovacuum_max_workers`, which must be at least 1, or
  `max_connections`, which must be at least 4 because 3 slots are reserved for
  superusers). Sizes outside PostgreSQL's range (for example `work_mem` below 64kB)
  are rejected too.
- **On/off:** `on`, `off`, `true` or `false` (any case), written as `on` or `off`.
- **Limits:** the docs suggest [`shared_buffers`][sb] of about 25% of RAM on a dedicated
  server and say more than 40% is unlikely to help; vstorm does not check the value
  against the VM's RAM. `max_connections` below `HDB_VU` prints a warning, since
  virtual users would fail to connect. `autovacuum_max_workers` is itself capped by
  `autovacuum_worker_slots`. A parallel limit above the pool it draws from (for
  example `max_parallel_workers` above `max_worker_processes`) is capped silently by
  PostgreSQL, so vstorm prints a warning. Unset pools count as 8.
- **Backend limit:** `max_connections`, `autovacuum_max_workers`, `max_worker_processes`
  and the WAL senders together must stay within PostgreSQL's 262143 backend slots;
  vstorm rejects a clear overrun. The exact accounting varies slightly by version.
- **Bad values** stop the run before the database is created.
- **Restart:** `shared_buffers`, `max_worker_processes` and `max_connections` are
  read only at server start. vstorm writes the values before the first start and restarts a server that
  is already running. A pending-restart marker in the data directory keeps a retry
  restarting if an earlier restart failed.
- **CPU:** PostgreSQL has no CPU cap. These limits only bound parallel workers; the
  VM's vCPUs and `HDB_VU` (one backend per virtual user) set the real load. TPROC-C is
  short OLTP transactions, so parallel query rarely matters; the maintenance setting
  mainly speeds up index creation in the schema build.

## How it is applied

`hammerdb_workload.sh` writes the values, as given, to
`$DB_DATADIR/postgresql.auto.conf` after `initdb`. That file overrides the
`shared_buffers` and `max_connections` lines `initdb` puts in `postgresql.conf`
([precedence][setting]: server `-c` option, then `postgresql.auto.conf`, then
`postgresql.conf`). Only the keys in the table are managed: a rerun replaces them and
removes one when its variable is no longer set. Other lines are kept.

## Check inside the VM

```bash
sudo -u postgres psql -c "SELECT name, setting, unit, source, sourcefile FROM pg_settings WHERE name IN ('shared_buffers','effective_cache_size','work_mem','maintenance_work_mem','max_connections','autovacuum_max_workers','jit','max_worker_processes','max_parallel_workers','max_parallel_workers_per_gather','max_parallel_maintenance_workers');"
```

`setting` is in `unit` (`8kB` pages for the two cache settings, `kB` for the work-memory ones). A tuned value shows
`source = configuration file` with `sourcefile` ending in `postgresql.auto.conf`.
Without tuning, `shared_buffers` and `max_connections` still show `postgresql.conf` as
their source because `initdb` writes them there; the others show `default`. Unmodified lab VM:
`shared_buffers` 16384 × 8 kB (128 MB), `effective_cache_size` 524288 × 8 kB (4 GB).

Cache hit ratio during a run, to judge whether `shared_buffers` is big enough:

```bash
sudo -u postgres psql -d tpcc -c "SELECT round(100*sum(blks_hit)/nullif(sum(blks_hit)+sum(blks_read),0),2) AS hit_pct FROM pg_stat_database WHERE datname='tpcc';"
```

A block that misses `shared_buffers` may still come from the OS page cache. This
reading of `blks_hit` and `blks_read` was not checked against the statistics docs.

## SQL Server

These apply when `HDB_DB=mssql`. Leave a variable unset to keep the server's
value. Each takes a whole number. Guidance was checked against Microsoft Learn
on 2026-12-15.

| Area | Env var | Setting | Default | Microsoft's guidance |
|------|---------|---------|---------|----------------------|
| Memory | `HDB_MSSQL_MEMORY_MB` | [`memory.memorylimitmb`][mconf]: whole server | vstorm: 60% of RAM | Below physical RAM |
| Memory | `HDB_MSSQL_MAX_SERVER_MEMORY_MB` | [`max server memory (MB)`][mmem]: buffer pool, at least 128 | 2147483647 (no cap) | Below the memory limit |
| Memory | `HDB_MSSQL_MIN_SERVER_MEMORY_MB` | [`min server memory (MB)`][mmem] | 0 | Set it in VMs; no value given |
| CPU | `HDB_MSSQL_MAXDOP` | [`max degree of parallelism`][mdop]: 0 to 32767 | 0 (setup may choose another) | One NUMA node: up to the vCPU count, at most 8 |
| CPU | `HDB_MSSQL_COST_THRESHOLD` | [`cost threshold for parallelism`][mcost]: 0 to 32767 | 5 | Raise in small steps for OLTP |
| CPU | `HDB_MSSQL_MAX_WORKER_THREADS` | [`max worker threads`][mthr]: 0 (automatic) or 128 to 65535 | 0 | Keep the default for most systems |
| tempdb | `HDB_MSSQL_TEMPDB_FILES` | [data files][mos]: 1 to 64 | set by setup | One per logical CPU, up to 8 |

- **MAXDOP** (max degree of parallelism) is the most processors one parallel
  operation in a query may use. `1` turns parallelism off; `0` means all
  available processors, up to 64.
- **Cost threshold for parallelism** is the estimated query cost above which SQL
  Server considers a parallel plan.

TPROC-C is short OLTP transactions, so neither is likely to matter much during
the run.

An example for a VM with 4 vCPUs and 8 GiB of RAM. The memory sizes and the cost
threshold are starting points to test, not Microsoft's numbers:

```bash
vstorm --cloudinit=workload/hammerdb/cloudinit-hammerdb-workload.yaml \
  --dv-url=http://storage.scalelab.redhat.com/lee/vm-images/rhel9-hammerdb.qcow2 \
  --env HDB_DB=mssql \
  --env HDB_VU=4 --env HDB_WAREHOUSES=20 \
  --env HDB_MSSQL_MEMORY_MB=6144 \
  --env HDB_MSSQL_MAX_SERVER_MEMORY_MB=5120 \
  --env HDB_MSSQL_MIN_SERVER_MEMORY_MB=2048 \
  --env HDB_MSSQL_MAXDOP=4 \
  --env HDB_MSSQL_COST_THRESHOLD=50 \
  --env HDB_MSSQL_TEMPDB_FILES=4 \
  --data-disk-size=50Gi --cores=4 --memory=8Gi --vms=1
```

Values outside the ranges above, or a minimum server memory above the maximum,
stop the run before SQL Server is configured. A maximum server memory at or
above the memory limit only prints a warning.

The workload applies these after the server starts, with `sp_configure` and
`ALTER DATABASE tempdb ADD FILE`. They persist in the server: removing a
variable does not restore the default on an existing VM, and
`HDB_MSSQL_TEMPDB_FILES` only ever adds files, sized like the first one. Each
result records the requested values under `workload` (`null` when unset) and,
when the query succeeds, the values in use under `mssql_effective`. The latter
covers the `sp_configure` settings and the tempdb data file count, not the
memory limit.

Not set by vstorm, because they change the guest beyond the database:
write-through (`control.writethrough`, `control.alternatewritethrough` and trace
flag 3979, for storage that supports FUA), `noatime` on the data filesystem, and
the TuneD `mssql` profile. See the [Linux performance guidance][mos].

### Check SQL Server inside the VM

```bash
export PATH="$PATH:/opt/mssql-tools18/bin"
# Public test-only default, not a secret; use your HDB_MSSQL_SA_PASSWORD if you set one
export SQLCMDPASSWORD='Vstorm-Hdb-1' # notsecret

sqlcmd -S localhost -U sa -C -W -Q "
SELECT name, value_in_use, minimum, maximum
FROM sys.configurations
WHERE name IN ('max server memory (MB)', 'min server memory (MB)',
  'max degree of parallelism', 'cost threshold for parallelism',
  'max worker threads')
ORDER BY name;

SELECT COUNT(*) AS tempdb_data_files
FROM tempdb.sys.database_files WHERE type_desc = 'ROWS';
"

# whole-server memory limit
grep -A2 '^\[memory\]' /var/opt/mssql/mssql.conf
```

`sys.configurations` has no default column, so compare with the table above.

## References

PostgreSQL:

- [Resource consumption][res]: memory and worker-process settings
- [Query planning][ecs]: `effective_cache_size`, `jit`
- [Connections][mc] and [vacuuming][amw]
- [Setting parameters][setting] and [ALTER SYSTEM][alter]

SQL Server:

- [mssql-conf][mconf] and [Linux performance guidance][mos]
- [Server memory][mmem]
- [Max degree of parallelism][mdop], [cost threshold][mcost] and
  [max worker threads][mthr]

[res]: https://www.postgresql.org/docs/current/runtime-config-resource.html
[sb]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-SHARED-BUFFERS
[ecs]: https://www.postgresql.org/docs/current/runtime-config-query.html#GUC-EFFECTIVE-CACHE-SIZE
[wm]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-WORK-MEM
[mwm]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAINTENANCE-WORK-MEM
[mc]: https://www.postgresql.org/docs/current/runtime-config-connection.html#GUC-MAX-CONNECTIONS
[amw]: https://www.postgresql.org/docs/current/runtime-config-vacuum.html#GUC-AUTOVACUUM-MAX-WORKERS
[jit]: https://www.postgresql.org/docs/current/runtime-config-query.html#GUC-JIT
[mwp]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-WORKER-PROCESSES
[mpw]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-PARALLEL-WORKERS
[mpwg]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-PARALLEL-WORKERS-PER-GATHER
[mpmw]: https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-PARALLEL-MAINTENANCE-WORKERS
[setting]: https://www.postgresql.org/docs/current/config-setting.html
[alter]: https://www.postgresql.org/docs/current/sql-altersystem.html
[mconf]: https://learn.microsoft.com/en-us/sql/linux/sql-server-linux-configure-mssql-conf
[mmem]: https://learn.microsoft.com/en-us/sql/database-engine/configure-windows/server-memory-server-configuration-options
[mdop]: https://learn.microsoft.com/en-us/sql/database-engine/configure-windows/configure-the-max-degree-of-parallelism-server-configuration-option
[mcost]: https://learn.microsoft.com/en-us/sql/database-engine/configure-windows/configure-the-cost-threshold-for-parallelism-server-configuration-option
[mthr]: https://learn.microsoft.com/en-us/sql/database-engine/configure-windows/configure-the-max-worker-threads-server-configuration-option
[mos]: https://learn.microsoft.com/en-us/sql/linux/sql-server-linux-performance-best-practices
