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
# A failed 318 invalidates the last successful 317 snapshot.
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version>318;
    UPDATE _sqlx_migrations SET success=false WHERE version=318'
if check_schema migrations 317 2>"$root/error"; then exit 1; fi
grep -q 'history does not match' "$root/error"

# A driver and database both missing 316 must still fail the prefix check.
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version>317;
    CREATE TABLE omitted AS SELECT * FROM _sqlx_migrations WHERE version=316;
    DELETE FROM _sqlx_migrations WHERE version=316'
mkdir "$root/incomplete"
for file in migrations/*.sql; do
    [[ $file == migrations/0316_* ]] || ln -s "$PWD/$file" "$root/incomplete/"
done
if check_sqlx_history "$root/incomplete" 317 2>"$root/error"; then exit 1; fi
grep -q 'history does not match' "$root/error"
source_sql -c 'INSERT INTO _sqlx_migrations SELECT * FROM omitted; DROP TABLE omitted'

# E7 already has pipelines and jobs. Changing a field preserves both counts.
source_sql <<'SQL'
INSERT INTO projects(id,owner,name,ready) VALUES (gen_random_uuid(),'tester','demo',true);
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,source,checkout_id)
    SELECT 1,id,repeat('a',40),'main','tester','success','api',gen_random_uuid()
    FROM projects WHERE owner='tester' AND name='demo';
INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,finished_at)
    SELECT id,'probe','test',0,ARRAY['echo fixture'],'{}','{}','success',now() FROM ci_pipelines;
SQL
reject_ci() {
    if check_schema migrations "$version" 2>"$root/error"; then
        echo "Accepted $version with $1" >&2
        exit 1
    fi
    grep -Fq "$2" "$root/error"
}
for version in 317 316 315; do
    source_sql -c "DELETE FROM _sqlx_migrations WHERE version > $version"
    count=$((version - 29))
    [[ $(check_schema migrations "$version") == "$count" ]]
    case $version in
        317)
            source_sql -c "INSERT INTO ci_resource_groups(project_id,key) SELECT project_id,'demo' FROM ci_pipelines"
            reject_ci 'an unused group' 'Cannot replay additional project data'
            # Keep the real FK target but expose an empty group table to the guard.
            source_sql -c 'ALTER TABLE ci_resource_groups RENAME TO held_groups'
            reject_ci 'a missing group table' 'ci_resource_groups'
            source_sql -c 'CREATE TABLE ci_resource_groups (LIKE held_groups)'
            table=ci_jobs column=resource_group_id value='(SELECT id FROM held_groups)' ;;
        316) table=ci_jobs column=erased_at value='now()' ;;
        315) table=ci_pipelines column=name value="'fixture'" ;;
    esac
    [[ $(check_schema migrations "$version") == "$count" ]]
    source_inventory >"$root/before"
    source_sql -c "UPDATE public.$table SET $column=$value"
    reject_ci "$table.$column" 'Cannot replay additional project data'
    source_inventory >"$root/after"
    cmp "$root/before" "$root/after"
    source_sql -c "ALTER TABLE public.$table RENAME COLUMN $column TO held_$column"
    reject_ci "a missing $column" "$column"
    if [[ $version == 317 ]]; then source_sql -c 'DROP TABLE ci_resource_groups'; fi
done
echo 'Verified SQLx prefixes 315 through 317 and rejected missing or populated CI fields.'
# Simulate the contiguous prefixes in descending order on the real schema.
# Each migration adds a table or changes an existing one that E7 leaves empty.
tables=(gitlab_account_imports commit_comments issue_notes snippet_notes review_note_awards
        resource_events review_context_commits label_subscriptions release_milestones)
for ((version=311; version>=303; version--)); do
    source_sql -c "DELETE FROM _sqlx_migrations WHERE version > $version"
    [[ $(check_schema migrations "$version") == "$((version - 26))" ]]
    table=${tables[version-303]}
    source_sql -c "ALTER TABLE public.$table RENAME TO held_$table"
    if check_schema migrations "$version" 2>"$root/error"; then
        echo "Accepted $version without $table" >&2
        exit 1
    fi
    # Isolate the row guard from unrelated foreign keys. Keep the real columns.
    source_sql -c "CREATE TABLE public.$table AS TABLE public.held_$table WITH NO DATA;
        INSERT INTO public.$table DEFAULT VALUES"
    if check_schema migrations "$version" 2>"$root/error"; then
        echo "Accepted $version with data in $table" >&2
        exit 1
    fi
    grep -q 'Cannot replay additional project data' "$root/error"
    source_sql -c "DROP TABLE public.$table"
    # Tables created by 306–310 must not be needed on earlier versions.
    if (( version < 306 || version == 311 )); then
        source_sql -c "ALTER TABLE public.held_$table RENAME TO $table"
    fi
    if (( version <= 305 )); then
        columns=(restricted thread_id resolved_by)
        column=${columns[version-303]}
        source_sql -c "ALTER TABLE public.$table RENAME COLUMN $column TO hidden_column"
        if check_schema migrations "$version" 2>"$root/error"; then
            echo "Accepted $version without $table.$column" >&2
            exit 1
        fi
        source_sql -c "ALTER TABLE public.$table RENAME COLUMN hidden_column TO $column"
    fi
done
echo 'Verified SQLx prefixes 303 through 311 and rejected missing or populated relations.'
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
