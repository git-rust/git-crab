#!/usr/bin/env bash
# Check the migration boundary and reject a same-number, different-SQL snapshot.
set -euo pipefail
source tools/e8/reverse/schema.sh
source tools/e8/reverse/early-state.sh
source tools/e8/reverse/late-state.sh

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
# Replay the pinned DDL on an empty database. Truncating the current
# migration ledger would leave tables and columns from later migrations.
(
    source_sql -d template1 -c 'CREATE DATABASE late_state TEMPLATE template0'
    export PGDATABASE=late_state
    source_sql -c 'CREATE TABLE _sqlx_migrations(version bigint PRIMARY KEY, success boolean, checksum bytea)'
    python3 -B - <<'PY' | source_sql >/dev/null
import hashlib
from pathlib import Path

for path in sorted(Path("migrations").glob("*.sql")):
    version = int(path.name.split("_")[0])
    if version > 387:
        continue
    ddl = path.read_bytes()
    digest = hashlib.sha384(ddl).hexdigest()
    print("BEGIN;")
    print(ddl.decode("utf-8"))
    print(f"INSERT INTO _sqlx_migrations VALUES ({version},true,decode('{digest}','hex'));")
    print("COMMIT;")
PY
    [[ $(check_sqlx_history migrations 387) == 336 ]]
    [[ $(source_sql -c "SELECT to_regclass('public.membership_requests') IS NULL
        AND NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.ci_jobs'::regclass
            AND attname='retry_remaining' AND NOT attisdropped)") == t ]]
    source_sql -c "INSERT INTO accounts(username,token_digest) VALUES ('tester',sha256(gen_random_uuid()::text::bytea))"
    if check_schema migrations 387 2>"$root/error"; then exit 1; fi
    grep -Fxq 'Missing Git project ID for wiki verification' "$root/error"
    source tools/e8/test-late-state.sh
)

DATABASE_URL="postgres://bench@localhost:$PGPORT/postgres?host=$root" "$FORGE_BIN" create-user tester >/dev/null
# Test the real embedded SQLx history before simulating earlier prefixes.
current_version=$(source_sql -c 'SELECT max(version) FROM _sqlx_migrations')
[[ $current_version == 395 ]]
current_count=$(check_sqlx_history migrations "$current_version")
[[ $current_count == 343 ]]
if check_schema migrations "$current_version" 2>"$root/error"; then exit 1; fi
grep -Fxq 'Missing Git project ID for wiki verification' "$root/error"
(
    source_sql -d template1 -c 'CREATE DATABASE current_state TEMPLATE postgres'
    export PGDATABASE=current_state
    source tools/e8/test-late-state.sh
)

# Compare the current source and dump before simulating older prefixes. Keep
# these projects in a separate database so they cannot affect the wiki tests.
(
    source_sql -d template1 -c 'CREATE DATABASE fetch_source TEMPLATE postgres' \
        -c 'CREATE DATABASE fetch_copy TEMPLATE template0'
    export PGDATABASE=fetch_source
    source_sql <<'SQL'
INSERT INTO projects(id,owner,name,ready,api_id) OVERRIDING SYSTEM VALUE
SELECT gen_random_uuid(),'tester','e7ac0383b1-'||kind,true,api_id
FROM (VALUES (711,'git'),(712,'registry'),(713,'ci'),(714,'ui')) AS p(api_id,kind);
UPDATE projects SET shared_runners_enabled=false,skip_branch_pipelines_for_mrs=true WHERE api_id=713;
UPDATE projects SET group_runners_enabled=false,remove_source_branch_after_merge=false WHERE api_id=712;
UPDATE projects SET request_access_enabled=false WHERE api_id=714;
INSERT INTO accounts(username,token_digest) VALUES ('applicant',sha256(gen_random_uuid()::text::bytea));
INSERT INTO membership_requests(project_id,user_id)
SELECT p.id,a.api_id FROM projects p CROSS JOIN accounts a WHERE p.api_id=711 AND a.username='applicant';
INSERT INTO project_repository_health(project_id,generated_at,report)
SELECT id,ARRAY[statement_timestamp()],'{"size":42}' FROM projects WHERE api_id=711;
INSERT INTO project_daily_fetches(project_id,day,fetches)
SELECT p.id,v.day,v.fetches FROM (VALUES
    (713,DATE '2026-02-01',9007199254740993),
    (711,DATE '2026-01-03',3),
    (712,DATE '2026-02-01',7),
    (711,DATE '2026-01-02',2),
    (711,DATE '2026-02-01',11)
) AS v(api_id,day,fetches) JOIN projects p USING (api_id);
INSERT INTO ci_pipeline_triggers(project_id,owner,token_digest,encrypted_token,short_token,last_used)
SELECT id,owner,sha256(gen_random_uuid()::text::bytea),'fixture'::bytea,'test','2026-01-01 00:00:00+00'
FROM projects WHERE api_id=713;
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,source,checkout_id,trigger_id)
SELECT 1,project_id,repeat('a',40),'main',owner,'success','trigger',gen_random_uuid(),id
FROM ci_pipeline_triggers;
INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,finished_at,services,retry_remaining)
SELECT id,'probe','test',0,ARRAY['echo fixture'],'{}','{}','success',now(),'[{"name":"postgres:17"}]',2
FROM ci_pipelines;
-- Reject an incorrect source even if the dump restores it exactly.
SELECT true AS valid_fetch_fixture
WHERE (SELECT count(*) FROM projects p
       JOIN namespaces n ON n.id=p.namespace_id AND n.kind='user' AND n.personal_owner=p.owner
       JOIN namespace_routes r ON r.project_id=p.id AND r.full_path=p.owner||'/'||p.name
       WHERE p.owner='tester' AND n.full_path=p.owner
       AND p.shared_runners_enabled=(p.api_id<>713)
       AND p.skip_branch_pipelines_for_mrs=(p.api_id=713)
       AND p.group_runners_enabled=(p.api_id<>712)
       AND p.remove_source_branch_after_merge=(p.api_id<>712)
       AND p.request_access_enabled=(p.api_id<>714) AND (p.api_id,r.full_path) IN (
           (711,'tester/e7ac0383b1-git'),(712,'tester/e7ac0383b1-registry'),
           (713,'tester/e7ac0383b1-ci'),(714,'tester/e7ac0383b1-ui'))) = 4
  AND (SELECT count(*) FROM project_daily_fetches f JOIN projects p ON p.id=f.project_id
       WHERE (p.api_id,f.day,f.fetches) IN (
           (711,DATE '2026-01-02',2),(711,DATE '2026-01-03',3),(711,DATE '2026-02-01',11),
           (712,DATE '2026-02-01',7),(713,DATE '2026-02-01',9007199254740993))) = 5
\gset
SQL
    # A join from fetches misses the empty UI project. Read the ordered
    # sets in one snapshot, keeping full bigint precision and older days.
    snapshot() {
        source_sql "$@" -c "SET LOCAL DateStyle='ISO, YMD'" \
            -c 'SELECT p.id,p.api_id,p.namespace_id,r.full_path,p.shared_runners_enabled,
                       p.skip_branch_pipelines_for_mrs,p.group_runners_enabled,
                       p.remove_source_branch_after_merge,p.request_access_enabled FROM projects p
                LEFT JOIN namespace_routes r ON r.project_id=p.id ORDER BY p.api_id' \
            -c 'SELECT project_id,day,fetches FROM project_daily_fetches ORDER BY project_id,day' \
            -c 'SELECT p.project_id,p.id,p.created_at,t.id,t.last_used FROM ci_pipelines p
                JOIN ci_pipeline_triggers t ON (p.project_id,p.trigger_id)=(t.project_id,t.id)
                ORDER BY p.id' \
            -c 'SELECT m.id,m.project_id,m.user_id,m.requested_at,a.updated_at
                FROM membership_requests m JOIN accounts a ON a.api_id=m.user_id ORDER BY m.id' \
            -c 'SELECT project_id,generated_at,report FROM project_repository_health ORDER BY project_id' \
            -c 'SELECT id,pipeline_id,services,retry_remaining FROM ci_jobs ORDER BY id' \
            -c ROLLBACK
    }
    readback='BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY'
    snapshot -c "$readback" >"$root/fetches"
    [[ $(wc -l <"$root/fetches") == 13 ]]
    grep -Eq '[|]2026-02-01[|]9007199254740993$' "$root/fetches"
    source_inventory >"$root/fetch.counts"
    pg_dump --no-owner --no-acl -d fetch_source | source_sql -d fetch_copy >/dev/null
    export PGDATABASE=fetch_copy
    [[ $(check_sqlx_history migrations "$current_version") == "$current_count" ]]
    [[ $(source_sql -c "SELECT to_regclass('public.review_closing_candidates') IS NOT NULL") == t ]]
    [[ $(source_sql -c "SELECT shared_runners_enabled AND NOT allow_descendants_override_disabled_shared_runners
        FROM namespaces WHERE kind='user' AND personal_owner='tester'") == t ]]
    source_inventory | cmp - "$root/fetch.counts"
    snapshot -c "$readback" | cmp - "$root/fetches"
    if check_current_state 2>"$root/error"; then
        echo 'Accepted non-default project settings after restore' >&2
        exit 1
    fi
    grep -Fq 'Cannot replay SQLx 388 remove_source_branch_after_merge' "$root/error"

    # Roll each mutation back on the disposable restored copy. Equal totals
    # can hide swapped counts. The API window ending on Feb 1 omits Jan 2.
    drift() {
        local status=0
        snapshot -c BEGIN -c "$1" >"$root/changed"
        cmp -s "$root/fetches" "$root/changed" || status=$?
        [[ $status == 1 ]]
    }
    drift 'UPDATE project_daily_fetches SET fetches=5-fetches WHERE fetches IN (2,3)'
    drift 'UPDATE project_daily_fetches SET fetches=12 WHERE fetches=11'
    drift 'UPDATE ci_pipelines SET trigger_id=NULL'
    drift 'UPDATE projects SET shared_runners_enabled=true WHERE api_id=713'
    drift 'UPDATE projects SET skip_branch_pipelines_for_mrs=false WHERE api_id=713'
    drift 'UPDATE projects SET group_runners_enabled=true WHERE api_id=712'
    drift 'UPDATE projects SET remove_source_branch_after_merge=true WHERE api_id=712'
    drift 'UPDATE projects SET request_access_enabled=true WHERE api_id=714'
    drift 'DELETE FROM membership_requests'
    drift "UPDATE accounts SET updated_at=updated_at+interval '1 second' WHERE username='applicant'"
    drift 'UPDATE project_repository_health SET report=NULL'
    drift "UPDATE ci_jobs SET services='[]'"
    drift 'UPDATE ci_jobs SET retry_remaining=0'
    drift "INSERT INTO project_daily_fetches(project_id,day,fetches)
        SELECT id,DATE '2026-02-02',1 FROM projects WHERE api_id=711"
    drift "DELETE FROM project_daily_fetches WHERE day=DATE '2026-01-02'"
    drift "UPDATE namespace_routes SET full_path='tester/changed'
        WHERE project_id=(SELECT id FROM projects WHERE api_id=714)"
    drift "DELETE FROM projects WHERE api_id=714;
        INSERT INTO projects(id,owner,name,ready,api_id) OVERRIDING SYSTEM VALUE
        VALUES(gen_random_uuid(),'tester','e7ac0383b1-ui',true,714)"
    snapshot -c "$readback" | cmp - "$root/fetches"
)
echo 'Verified dump recovery for projects, requests, repository health, daily fetches, CI settings, jobs and trigger links.'

# Only the disposable ledger is changed to simulate earlier or invalid histories.
# Migration 393 is absent. A failed row above the previous endpoint must
# invalidate that prefix even when its last successful migration is correct.
for previous in 394 {392..383}; do
    source_sql -c "UPDATE _sqlx_migrations SET success=false WHERE version=$current_version"
    if check_sqlx_history migrations "$previous" 2>"$root/error"; then exit 1; fi
    grep -q 'history does not match' "$root/error"
    source_sql -c "UPDATE _sqlx_migrations SET success=true,
        checksum=(SELECT checksum FROM _sqlx_migrations WHERE version=$previous)
        WHERE version=$current_version"
    if check_sqlx_history migrations "$current_version" 2>"$root/error"; then exit 1; fi
    grep -q 'history does not match' "$root/error"
    source_sql -c "DELETE FROM _sqlx_migrations WHERE version=$current_version"
    current_version=$previous
    current_count=$((current_count - 1))
    [[ $(check_sqlx_history migrations "$current_version") == "$current_count" ]]
    if [[ $current_version == 387 ]]; then continue; fi
    if check_schema migrations "$current_version" 2>"$root/error"; then exit 1; fi
    grep -Fxq "Unsupported SQLx migration $current_version" "$root/error"
done
[[ $current_count == 332 ]]
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=363'
if check_sqlx_history migrations 383 2>"$root/error"; then exit 1; fi
grep -q 'history does not match' "$root/error"
mkdir "$root/missing363"
for file in migrations/*.sql; do
    [[ $file == migrations/0363_* ]] || ln -s "$PWD/$file" "$root/missing363/"
done
if check_sqlx_history "$root/missing363" 383 2>"$root/error"; then
    echo 'Accepted 363 missing from both the restored ledger and the checkout' >&2
    exit 1
fi
grep -Fxq 'Expected SQLx migration 363, found 364.' "$root/error"
echo 'Verified 343 SQLx rows through 0395, prefixes down to 0383, and rejection of invalid histories.'
reject_snapshot() {
    if check_schema migrations "$version" "${git_id:-}" "${wiki_head:-}" 2>"$root/error"; then
        echo "Accepted $version with $1" >&2
        exit 1
    fi
    grep -Fq "${2:-Cannot replay additional project data}" "$root/error"
}

# 321 adds repository fetch counts with no CE replay yet.
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version>321'
version=321
reject_snapshot 'daily fetch schema' 'Unsupported SQLx migration 321'
source_sql -c 'UPDATE _sqlx_migrations SET success=false WHERE version=321'
version=320
reject_snapshot 'failed 321' 'history does not match'
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=321'

# Pin the one page that the round A wiki push and Reporter read exercise.
unset E7_LABEL git_id wiki_head
source_sql <<'SQL'
INSERT INTO accounts(username,token_digest) VALUES ('wikieditor',sha256(gen_random_uuid()::text::bytea));
INSERT INTO projects(id,owner,name,ready)
    VALUES (gen_random_uuid(),'tester','e7aabbccdd-git',true), (gen_random_uuid(),'tester','e7aabbccdd-ui',true);
INSERT INTO wiki_commits(project_id,sha) SELECT id,repeat('a',40) FROM projects WHERE name='e7aabbccdd-git';
INSERT INTO wiki_edits(seq,project_id,file_path,slug,page_id,title,format,content,front_matter,removed)
    SELECT seq,project_id,'Guide.md','Guide',nextval('wiki_page_ids'),'Guide','markdown','Review steps','{}',false
    FROM wiki_commits;
SQL
reject_snapshot 'no Git project' 'Missing Git project ID'
git_id=$(source_sql -c "SELECT id FROM projects WHERE name='e7aabbccdd-git'")
reject_snapshot 'no wiki commit' 'Missing wiki commit'
printf -v wiki_head 'a%.0s' {1..40}
[[ $(check_schema migrations 320 "$git_id" "$wiki_head") == 291 ]]
source_sql -c "INSERT INTO project_stars(project_id,username,starred_since) SELECT project_id,'tester',NULL FROM wiki_edits"
reject_snapshot 'a star with unknown date'
source_sql -c "UPDATE project_stars SET starred_since='2026-12-28 02:30:00.123456+03'"
reject_snapshot 'a dated star'
source_sql -c 'DELETE FROM project_stars; ALTER TABLE project_stars RENAME COLUMN starred_since TO held_since'
reject_snapshot 'a missing star date column' 'starred_since'

version=319
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=320'
[[ $(check_schema migrations 319 "$git_id" "$wiki_head") == 290 ]]
source_sql -c "UPDATE wiki_commits SET sha=repeat('b',40)"
reject_snapshot 'a wiki commit different from the Git head' 'Cannot replay unexpected wiki page'
source_sql -c "UPDATE wiki_commits SET sha=repeat('a',40)"
# Keep the real edit behind a copy so we can vary seq independently of its FK.
source_sql -c 'ALTER TABLE wiki_edits RENAME TO held_edits;
    CREATE TABLE wiki_edits AS TABLE held_edits WITH NO DATA'
reject_snapshot 'a wiki commit without an edit' 'Cannot replay unexpected wiki page'
source_sql -c 'INSERT INTO wiki_edits TABLE held_edits'
[[ $(check_schema migrations 319 "$git_id" "$wiki_head") == 290 ]]
source_sql -c 'INSERT INTO wiki_edits TABLE held_edits'
reject_snapshot 'a duplicate wiki edit' 'Cannot replay unexpected wiki page'
source_sql -c 'TRUNCATE wiki_edits; INSERT INTO wiki_edits TABLE held_edits'
for change in "title='Other'" "slug='guide'" "file_path='Other.md'" "slug='Other',file_path='Other.md',title='Other'" \
    "format='asciidoc'" "content='Other'" "front_matter=jsonb_build_object('title','Other')" \
    "removed=true" "seq=seq+1" "project_id=(SELECT id FROM projects WHERE name='e7aabbccdd-ui')"; do
    source_sql -c "UPDATE wiki_edits SET $change"
    reject_snapshot "wiki edit $change" 'Cannot replay unexpected wiki page'
    source_sql -c 'TRUNCATE wiki_edits; INSERT INTO wiki_edits TABLE held_edits'
done
source_sql -c "UPDATE wiki_commits SET project_id=(SELECT id FROM projects WHERE name='e7aabbccdd-ui');
    UPDATE wiki_edits SET project_id=(SELECT project_id FROM wiki_commits)"
reject_snapshot 'the right page on the wrong project' 'Cannot replay unexpected wiki page'
source_sql -c "UPDATE wiki_commits SET project_id=(SELECT id FROM projects WHERE name='e7aabbccdd-git');
    DROP TABLE wiki_edits; ALTER TABLE held_edits RENAME TO wiki_edits"
[[ $(check_schema migrations 319 "$git_id" "$wiki_head") == 290 ]]

unset git_id wiki_head
version=318
source_sql -c 'DELETE FROM _sqlx_migrations WHERE version=319'
[[ $(check_schema migrations 318) == 289 ]]
source_sql -c "INSERT INTO wiki_notes(project_id,page_id,discussion_id,author,body)
    SELECT project_id,page_id,gen_random_uuid(),'tester','Original' FROM wiki_edits"
reject_snapshot 'a wiki note without an editor'
source_sql -c "UPDATE wiki_notes SET body='Edited',updated_at=now(),last_edited_by='wikieditor'"
reject_snapshot 'an edited wiki note'
source_sql -c 'DELETE FROM wiki_notes; ALTER TABLE wiki_notes RENAME COLUMN last_edited_by TO held_editor'
reject_snapshot 'a missing editor column' 'last_edited_by'
echo 'Verified SQLx prefixes 318 through 320 and rejected unrelated wiki data and stars.'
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
for version in 317 316 315; do
    source_sql -c "DELETE FROM _sqlx_migrations WHERE version > $version"
    count=$((version - 29))
    [[ $(check_schema migrations "$version") == "$count" ]]
    case $version in
        317)
            source_sql -c "INSERT INTO ci_resource_groups(project_id,key) SELECT project_id,'demo' FROM ci_pipelines"
            reject_snapshot 'an unused group' 'Cannot replay additional project data'
            # Keep the real FK target but expose an empty group table to the guard.
            source_sql -c 'ALTER TABLE ci_resource_groups RENAME TO held_groups'
            reject_snapshot 'a missing group table' 'ci_resource_groups'
            source_sql -c 'CREATE TABLE ci_resource_groups (LIKE held_groups)'
            table=ci_jobs column=resource_group_id value='(SELECT id FROM held_groups)' ;;
        316) table=ci_jobs column=erased_at value='now()' ;;
        315) table=ci_pipelines column=name value="'fixture'" ;;
    esac
    [[ $(check_schema migrations "$version") == "$count" ]]
    source_inventory >"$root/before"
    source_sql -c "UPDATE public.$table SET $column=$value"
    reject_snapshot "$table.$column" 'Cannot replay additional project data'
    source_inventory >"$root/after"
    cmp "$root/before" "$root/after"
    source_sql -c "ALTER TABLE public.$table RENAME COLUMN $column TO held_$column"
    reject_snapshot "a missing $column" "$column"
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
