#!/usr/bin/env bash
# Two restores of a synthetic fixture on a private PostgreSQL 17 socket.
set -euo pipefail
umask 077
root=$(mktemp -d /tmp/e8-ci.XXXXXXXX)
cleanup() {
    if [[ -f $root/db/postmaster.pid ]]; then
        pg_ctl -D "$root/db" -m fast -w stop >/dev/null || return 1
    fi
    rm -rf -- "$root"
}
trap cleanup EXIT
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export LC_ALL=C PGHOST=$root PGPORT=18524 PGUSER=fixture PGDATABASE=postgres
initdb -D "$root/db" -U "$PGUSER" --auth-host=reject --auth-local=trust --locale=C.UTF-8 >/dev/null
pg_ctl -D "$root/db" -o "-h '' -k $root -p $PGPORT" -w -l "$root/log" start >/dev/null
sql() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
[[ $(sql -c 'SHOW data_directory') == "$root/db" ]]
[[ $(sql -c 'SHOW server_version_num') == 17???? ]]
[[ $(sql -c 'SHOW listen_addresses') == '' ]]

{
    echo 'SET client_min_messages=warning;'
    for migration in migrations/*.sql; do
        [[ $migration == migrations/0385_* ]] && break
        printf 'BEGIN;\n\\i %s\nCOMMIT;\n' "$migration"
    done
} | sql >/dev/null
sql -1 -f tools/e8/test-reverse-ci-385-387.sql >/dev/null
query=tools/e8/reverse/source-ci-385-387.sql
snapshot() {
    sql -d "$1" -1 -c 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY' -f "$query"
}
# Exercise the allocator queries against the real migrated schema as well
# as their populated temporary fixtures in the standalone regression tests.
allocators() {
    sql -d "$1" -f tools/e8/reverse/source-note-ids.sql -f tools/e8/reverse/source-list-iids.sql
}
allocators postgres >"$root/allocators"
snapshot postgres >"$root/original"
expected=$'385.pipelines|4\n385.triggers|3\n386.namespaces|5\n387.projects|5'
[[ $(cut -d'|' -f1,2 "$root/original") == "$expected" ]]
pg_dump -Fc -f "$root/fixture.dump" postgres
createdb restored
pg_restore --exit-on-error -d restored "$root/fixture.dump"
snapshot restored >"$root/after"
cmp "$root/original" "$root/after"
pg_ctl -D "$root/db" -m fast -w -l "$root/log" restart >/dev/null
snapshot restored >"$root/restarted"
cmp "$root/original" "$root/restarted"
allocators restored | cmp "$root/allocators" -

# Valid edits must change the expected digest even when all counts match.
changed() {
    sql -d "$1" -c BEGIN -c "$3" -f "$query" -c ROLLBACK >"$root/changed"
    [[ $(cut -d'|' -f1,2 "$root/changed") == "$expected" ]]
    if [[ $(grep -F "$2|" "$root/original") == "$(grep -F "$2|" "$root/changed")" ]]; then
        echo "Undetected change in $2" >&2
        exit 1
    fi
}
changed restored 385.pipelines 'UPDATE ci_pipelines SET trigger_id=2 WHERE iid=2'
changed restored 385.pipelines 'UPDATE ci_pipelines SET trigger_id=2 WHERE iid=1'
changed restored 385.triggers "UPDATE ci_pipeline_triggers SET last_used=last_used+interval '1 microsecond' WHERE id=2"
# Next ID 6 preserves the position. Reusing deleted ID 5 changes no row.
sql -d restored -c BEGIN -c 'ALTER TABLE ci_pipeline_triggers ALTER COLUMN id RESTART WITH 6' \
    -f "$query" -c ROLLBACK | cmp "$root/original" -
changed restored 385.triggers 'ALTER TABLE ci_pipeline_triggers ALTER COLUMN id RESTART WITH 5'
changed restored 386.namespaces "UPDATE namespaces SET allow_descendants_override_disabled_shared_runners=true WHERE path='strict'"
changed restored 387.projects "SET LOCAL forge.inherit_shared_runners='on';
    UPDATE projects SET shared_runners_enabled=NOT shared_runners_enabled WHERE owner='top'"

# A partial restore has data but no post-data foreign keys or edit triggers.
# Exercise malformed relations and isolated timestamp changes on that copy.
createdb partial
pg_restore --exit-on-error --section=pre-data --section=data -d partial "$root/fixture.dump"
snapshot partial >"$root/baseline"
cmp "$root/original" "$root/baseline"
changed partial 387.projects "UPDATE projects SET updated_at=updated_at+interval '1 microsecond' WHERE name='locked'"
reject() {
    if sql -d partial -c BEGIN -c "$2" -f "$query" -c ROLLBACK >"$root/out" 2>"$root/error"; then
        echo "Expected rejection for $1" >&2
        exit 1
    fi
    grep -Fq "$1" "$root/error" || { echo "Wrong failure for $1" >&2; exit 1; }
}
for adjustment in 'MAXVALUE 5' 'CYCLE' 'INCREMENT BY 2' 'CACHE 2'; do
    reject '385 invalid or exhausted trigger sequence' "ALTER SEQUENCE ci_pipeline_triggers_id_seq $adjustment"
done
reject '385 trigger sequence behind assigned IDs' 'ALTER TABLE ci_pipeline_triggers ALTER COLUMN id RESTART WITH 4'
reject '385 missing trigger project' 'UPDATE ci_pipeline_triggers SET project_id=gen_random_uuid() WHERE id=2'
reject '385 missing trigger project' "UPDATE ci_pipeline_triggers SET owner='missing' WHERE id=2"
reject '385 invalid pipeline project or trigger' 'UPDATE ci_pipelines SET project_id=gen_random_uuid() WHERE iid=1'
reject '385 invalid pipeline project or trigger' 'UPDATE ci_pipelines SET trigger_id=4 WHERE iid=2'
reject '385 invalid pipeline project or trigger' 'UPDATE ci_pipelines SET trigger_id=3 WHERE iid=4'
reject '386-387 invalid runner default' 'ALTER TABLE projects ALTER COLUMN shared_runners_enabled SET DEFAULT false'
reject '386-387 invalid runner default' 'ALTER TABLE namespaces ALTER COLUMN shared_runners_enabled SET DEFAULT false'
reject '386-387 invalid runner default' 'ALTER TABLE namespaces ALTER COLUMN allow_descendants_override_disabled_shared_runners SET DEFAULT true'
reject '386 invalid namespace ancestry' "UPDATE namespaces SET parent_id=-1 WHERE path='middle'"
reject '386 forbidden group enable' "UPDATE namespaces SET shared_runners_enabled=true,
    allow_descendants_override_disabled_shared_runners=false WHERE path='leaf'"
reject '387 invalid project namespace' "UPDATE projects SET namespace_id=-1 WHERE name='inherited'"
reject '387 invalid project namespace' "UPDATE projects SET shared_runners_enabled=true WHERE name='locked'"
echo 'SQLx 385-387 restore, restart, seven equal-count edits and seventeen malformed snapshots passed.'
