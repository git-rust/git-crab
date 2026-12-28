#!/usr/bin/env bash
# Check the migration boundary and reject a same-number, different-SQL snapshot.
set -euo pipefail
source tools/e8/reverse/schema.sh

if [[ $# == 0 ]]; then
    : "${FORGE_BIN:?path to the current GitCrab server}"
elif [[ $# != 1 || $1 != --fixture-302 ]]; then
    exit 2
fi
umask 077
root=$(mktemp -d /tmp/e8-schema.XXXXXXXX)
cleanup() {
    if [[ -f $root/db/postmaster.pid ]]; then
        pg_ctl -D "$root/db" -m fast -w stop >/dev/null || return 1
    fi
    rm -rf -- "$root"
}
trap cleanup EXIT
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export PGHOST=$root PGPORT=18522 PGUSER=bench PGDATABASE=postgres
initdb -D "$root/db" -U bench --auth-host=reject --auth-local=trust --locale=C.UTF-8 >/dev/null
pg_ctl -D "$root/db" -o "-h '' -k $root -p $PGPORT" -w -l "$root/log" start >/dev/null
source_sql() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
[[ $(source_sql -c 'SHOW data_directory') == "$root/db" ]]
[[ $(source_sql -c 'SHOW server_version_num') == 17???? ]]
[[ $(source_sql -c "SELECT current_setting('listen_addresses') = ''") == t ]]
if [[ ${1:-} == --fixture-302 ]]; then
    # Apply only the real 0302 DDL. The SQLx rows model the historical prefix.
    source_sql -f migrations/0302_migration_runs.sql
    source_sql -c 'CREATE TABLE _sqlx_migrations(version bigint PRIMARY KEY, success boolean, checksum bytea)'
    python3 -B - <<'PY' | source_sql
import hashlib
from pathlib import Path
for path in sorted(Path("migrations").glob("*.sql")):
    version = int(path.name.split("_")[0])
    if version <= 302:
        digest = hashlib.sha384(path.read_bytes()).hexdigest()
        print(f"INSERT INTO _sqlx_migrations VALUES ({version},true,decode('{digest}','hex'));")
PY
    [[ $(source_sql -c 'SELECT count(*) FROM _sqlx_migrations') == 276 ]]
    # A failed migration above the last success must still invalidate the history.
    source_sql -c 'UPDATE _sqlx_migrations SET success=false WHERE version=302'
    if check_schema migrations 301 2>"$root/error"; then
        echo 'Accepted a failed 302 as a complete 301 history' >&2
        exit 1
    fi
    grep -q 'history does not match' "$root/error"
    source_sql -c 'UPDATE _sqlx_migrations SET success=true WHERE version=302'
    [[ $(check_sqlx_history migrations 302) == 276 ]]
    [[ $(source_inventory) == '_sqlx_migrations|276' ]]
    [[ $(check_schema migrations 302) == 276 ]]
    # An absent relation also looks empty in the populated-table inventory.
    for table in migration_runs migration_checkpoints; do
        source_sql -c "ALTER TABLE public.$table RENAME TO hidden_table"
        if check_schema migrations 302 2>"$root/error"; then
            echo "Accepted 302 without $table" >&2
            exit 1
        fi
        source_sql -c "ALTER TABLE public.hidden_table RENAME TO $table"
    done
    reject_state() {
        source_inventory >"$root/inventory"
        cmp - "$root/inventory" <<<"$1"
        if check_schema migrations 302 2>"$root/error"; then
            echo 'Accepted a checkpoint with migration state' >&2
            exit 1
        fi
        grep -q 'Cannot replay migration state' "$root/error"
    }
    source_sql -c "INSERT INTO migration_runs(source_instance,manifest_sha256,build_sha256,storage)
        VALUES('fixture',repeat('a',64),repeat('b',64),'synthetic')"
    reject_state $'_sqlx_migrations|276\nmigration_runs|1'
    source_sql -c "INSERT INTO migration_checkpoints(source_instance,object,stage,input_sha256)
        VALUES('fixture','project','repository',repeat('c',64))"
    reject_state $'_sqlx_migrations|276\nmigration_checkpoints|1\nmigration_runs|1'
    source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=302'
    [[ $(check_schema migrations 301) == 275 ]]
    # The version now looks supported. Both extra tables must still reach the checkpoint comparison.
    source_inventory >"$root/inventory"
    cmp - "$root/inventory" <<<$'_sqlx_migrations|275\nmigration_checkpoints|1\nmigration_runs|1'
    source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=296'
    if check_schema migrations 301 2>"$root/error"; then exit 1; fi
    grep -q 'history does not match' "$root/error"
    echo 'Verified the empty 0302 fixture and rejected missing tables and migration state.'
    exit 0
fi
DATABASE_URL="postgres://bench@localhost:$PGPORT/postgres?host=$root" "$FORGE_BIN" create-user tester >/dev/null
# Test the real embedded SQLx history before simulating earlier prefixes.
[[ $(source_sql -c 'SELECT max(version) FROM _sqlx_migrations') == 383 ]]
[[ $(check_sqlx_history migrations 383) == 332 ]]
if check_schema migrations 383 2>"$root/error"; then exit 1; fi
grep -q 'Unsupported SQLx migration 383' "$root/error"
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=363'
if check_sqlx_history migrations 383 2>"$root/error"; then exit 1; fi
grep -q 'history does not match' "$root/error"
echo 'Verified 332 SQLx rows through 0383 and rejected a missing 0363.'
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version > 302'
[[ $(check_schema migrations 302) == 276 ]]
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version = 302'
[[ $(check_schema migrations 301) == 275 ]]
[[ $(visit_table 301) == navigation_namespace_visits ]]
[[ $(source_sql -c "SELECT to_regclass('$(visit_table 301)') IS NOT NULL") == t ]]
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version > 299'
[[ $(check_schema migrations 299) == 273 ]]
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version > 293'
[[ $(check_schema migrations 293) == 267 ]]
[[ $(visit_table 293) == navigation_project_visits ]]
source_sql -c "UPDATE _sqlx_migrations SET checksum='wrong' WHERE version=287"
if check_schema migrations 293 2>"$root/error"; then exit 1; fi
grep -q 'history does not match' "$root/error"
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version > 286'
[[ $(check_schema migrations 286) == 260 ]]
