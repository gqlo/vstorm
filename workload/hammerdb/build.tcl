# TPROC-C schema build. HDB_DB selects the HammerDB target prefix:
#   pg | mysql | maria | mssql
# HammerDB calls SQL Server "mssqls"; the other names match HDB_DB.
set target $env(HDB_DB)
if {$target eq "mssql"} {
    set target mssqls
}
dbset db $target
dbset bm TPC-C

set warehouses $env(HDB_WAREHOUSES)
set build_vu [expr {min($env(HDB_VU), $env(HDB_WAREHOUSES))}]

switch -- $env(HDB_DB) {
    pg {
        diset connection pg_host localhost
        diset connection pg_port 5432
        diset tpcc pg_superuser postgres
        diset tpcc pg_superuserpass postgres
        diset tpcc pg_user tpcc
        diset tpcc pg_pass tpcc
        diset tpcc pg_dbase tpcc
        diset tpcc pg_count_ware $warehouses
        # Build users must not exceed the warehouse count.
        diset tpcc pg_num_vu $build_vu
    }
    mysql {
        # Use 127.0.0.1 (not localhost): mysqltcl treats localhost as a Unix
        # socket even when mysql_socket is null, and RHEL's socket is not
        # /tmp/mysql.sock.
        diset connection mysql_host 127.0.0.1
        diset connection mysql_port 3306
        diset connection mysql_socket null
        diset tpcc mysql_user root
        diset tpcc mysql_pass mysql
        diset tpcc mysql_dbase tpcc
        diset tpcc mysql_storage_engine innodb
        diset tpcc mysql_count_ware $warehouses
        diset tpcc mysql_num_vu $build_vu
    }
    maria {
        # Same as MySQL: force TCP via 127.0.0.1.
        diset connection maria_host 127.0.0.1
        diset connection maria_port 3306
        diset connection maria_socket null
        diset tpcc maria_user root
        diset tpcc maria_pass maria
        diset tpcc maria_dbase tpcc
        diset tpcc maria_storage_engine innodb
        diset tpcc maria_count_ware $warehouses
        diset tpcc maria_num_vu $build_vu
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
        diset tpcc mssqls_count_ware $warehouses
        diset tpcc mssqls_num_vu $build_vu
    }
    default {
        error "unsupported HDB_DB=$env(HDB_DB) (want pg|mysql|maria|mssql)"
    }
}

# HammerDB 6.0+: buildschema blocks until the schema build completes (it reports
# "ALL VIRTUAL USERS COMPLETE" at the end), so the deprecated waittocomplete is no
# longer needed.
buildschema
# Exit with the Tcl builtin, not hammerdb's `quit`: in headless `hammerdbcli
# auto` runs quit goes through TclReadLine::doExit, whose teardown fails with
# "can't rename ::_unknown: command doesn't exist" when the readline
# unknown-handler was never installed -- hammerdbcli then exits 1 even though
# every command above succeeded (seen on HammerDB 6.x).
exit
