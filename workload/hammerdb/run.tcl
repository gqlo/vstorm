# TPROC-C timed run. HDB_DB selects the HammerDB target prefix:
#   pg | mysql | maria | mssql
# HammerDB calls SQL Server "mssqls"; the other names match HDB_DB.
set target $env(HDB_DB)
if {$target eq "mssql"} {
    set target mssqls
}
dbset db $target
dbset bm TPC-C
# Per-transaction latency report; must be set before loadscript.
diset tpcc ${target}_timeprofile $env(HDB_TIMEPROFILE)

switch -- $env(HDB_DB) {
    pg {
        diset connection pg_host localhost
        diset connection pg_port 5432
        diset tpcc pg_user tpcc
        diset tpcc pg_pass tpcc
        diset tpcc pg_dbase tpcc
        diset tpcc pg_driver timed
        diset tpcc pg_rampup $env(HDB_RAMPUP)
        diset tpcc pg_duration $env(HDB_DURATION)
    }
    mysql {
        # 127.0.0.1 forces TCP (localhost would use a Unix socket path HammerDB
        # often gets wrong on RHEL). See build.tcl.
        diset connection mysql_host 127.0.0.1
        diset connection mysql_port 3306
        diset connection mysql_socket null
        diset tpcc mysql_user root
        diset tpcc mysql_pass mysql
        diset tpcc mysql_dbase tpcc
        diset tpcc mysql_driver timed
        diset tpcc mysql_rampup $env(HDB_RAMPUP)
        diset tpcc mysql_duration $env(HDB_DURATION)
    }
    maria {
        diset connection maria_host 127.0.0.1
        diset connection maria_port 3306
        diset connection maria_socket null
        diset tpcc maria_user root
        diset tpcc maria_pass maria
        diset tpcc maria_dbase tpcc
        diset tpcc maria_driver timed
        diset tpcc maria_rampup $env(HDB_RAMPUP)
        diset tpcc maria_duration $env(HDB_DURATION)
    }
    mssql {
        diset connection mssqls_linux_server localhost
        diset connection mssqls_linux_authent sql
        diset connection mssqls_linux_odbc {ODBC Driver 18 for SQL Server}
        diset connection mssqls_uid sa
        diset connection mssqls_pass $env(HDB_MSSQL_SA_PASSWORD)
        diset connection mssqls_encrypt_connection true
        # The guest's server uses a self-signed certificate.
        diset connection mssqls_trust_server_cert true
        diset tpcc mssqls_dbase tpcc
        diset tpcc mssqls_driver timed
        diset tpcc mssqls_rampup $env(HDB_RAMPUP)
        diset tpcc mssqls_duration $env(HDB_DURATION)
    }
    default {
        error "unsupported HDB_DB=$env(HDB_DB) (want pg|mysql|maria|mssql)"
    }
}

loadscript
vuset vu $env(HDB_VU)
vuset logtotemp 1
vucreate
# HammerDB 6.0+: vurun blocks until all virtual users finish, so the deprecated
# runtimer/waittocomplete commands are no longer needed. Capture the jobid it
# returns so the result can be exported as structured JSON.
set jobid [vurun]
# HammerDB 6.1 may return "Benchmark Run jobid=HEX" instead of a bare HEX id.
if {![regexp {^[0-9A-Fa-f]+$} $jobid]} {
    if {![regexp -nocase {jobid=([0-9A-Fa-f]+)} $jobid -> jobid]} {
        puts "WARN: could not parse jobid from vurun result: $jobid"
        set jobid ""
    }
}
# Emit a stable marker for hammerdb_workload.sh. Do NOT use `jobs save` (broken
# on 6.1.x) or `[jobs $jobid result]` as a Tcl return value (prints to stdout
# but returns empty, which produced invalid {"result": } stubs). The shell
# builds hdb_<jobid>.json from the run log after this script exits.
if {$jobid ne ""} {
    puts "VSTORM_JOBID $jobid"
}
vudestroy
# Tcl builtin, not hammerdb's `quit` -- quit's readline teardown exits 1 in
# headless auto runs even after a successful benchmark (see build.tcl).
exit
