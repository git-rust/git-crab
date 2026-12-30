# shellcheck shell=bash
# Sourced after creating the same wiki and delivery proof used at 387.
set -euo pipefail
[[ ${BASH_SOURCE[0]} != "$0" ]] || exit 2
[[ $PGDATABASE == current_state && $(source_sql -c 'SHOW data_directory') == "${root:?}/db" ]]
source_sql <<'SQL'
INSERT INTO ci_pipeline_counters(project_id,last_iid) SELECT project_id,iid FROM ci_pipelines;
INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,finished_at)
SELECT id,'probe','test',0,ARRAY['echo fixture'],'{}','{}','success',now() FROM ci_pipelines;
UPDATE accounts SET updated_at=created_at+interval '1 microsecond' WHERE username='reader';
SQL
[[ $(check_schema migrations 395 "$git_id" "$wiki_head") == 343 ]]
source_inventory >"$root/current.counts"
source_sql -d template1 -c 'CREATE DATABASE current_copy TEMPLATE template0'
pg_dump --no-owner --no-acl -d current_state | source_sql -d current_copy >/dev/null
export PGDATABASE=current_copy
source_inventory | cmp - "$root/current.counts"
[[ $(check_schema migrations 395 "$git_id" "$wiki_head") == 343 ]]
[[ $(source_sql -c "SELECT updated_at=created_at+interval '1 microsecond' FROM accounts WHERE username='reader'") == t ]]
source_sql -f tools/e8/reverse-ci.sql |
    jq -e '.unsupported==false and .pipelines==1 and .jobs==1 and .history[0].builds[0].name=="probe"' >/dev/null

deny_current() {
    local expected=$1 change=$2 restore=$3
    source_sql -c "$change"
    if check_schema migrations 395 "$git_id" "$wiki_head" 2>"$root/error"; then
        echo "Accepted 395 with $change" >&2
        exit 1
    fi
    grep -Fq "$expected" "$root/error" || { cat "$root/error" >&2; exit 1; }
    if [[ $change == 'UPDATE ci_jobs '* || $change == 'ALTER TABLE ci_jobs '* ]]; then
        if source_sql -f tools/e8/reverse-ci.sql >"$root/ci" 2>"$root/error"; then
            echo "Exported $expected" >&2
            exit 1
        fi
        grep -Fq "$expected" "$root/error"
        [[ ! -s $root/ci ]]
    fi
    source_sql -c "$restore"
}

deny_current 'SQLx 321' \
    "INSERT INTO project_daily_fetches(project_id,day,fetches) VALUES ('$git_id',DATE '2026-01-02',2147483648)" \
    'DELETE FROM project_daily_fetches'
deny_current '387 project runner policy' 'UPDATE projects SET shared_runners_enabled=false' \
    'UPDATE projects SET shared_runners_enabled=true'
deny_current '388 remove_source_branch_after_merge' 'UPDATE projects SET remove_source_branch_after_merge=false' \
    'UPDATE projects SET remove_source_branch_after_merge=true'
for table in namespaces projects; do
    deny_current '389 request_access_enabled' "UPDATE $table SET request_access_enabled=false" \
        "UPDATE $table SET request_access_enabled=true"
done
deny_current '389 pending membership request' \
    "INSERT INTO membership_requests(project_id,user_id) SELECT '$git_id',api_id FROM accounts WHERE username='reader'" \
    'DELETE FROM membership_requests'
for stamp in "'infinity'" "created_at-interval '1 microsecond'"; do
    deny_current '390 invalid account updated_at' "UPDATE accounts SET updated_at=$stamp WHERE username='reader'" \
        "UPDATE accounts SET updated_at=created_at+interval '1 microsecond' WHERE username='reader'"
done
deny_current '391 repository health' \
    "INSERT INTO project_repository_health(project_id,generated_at) VALUES ('$git_id',ARRAY[now()])" \
    'DELETE FROM project_repository_health'
deny_current '392 skip_branch_pipelines_for_mrs' 'UPDATE projects SET skip_branch_pipelines_for_mrs=true' \
    'UPDATE projects SET skip_branch_pipelines_for_mrs=false'
deny_current '392 group_runners_enabled' 'UPDATE projects SET group_runners_enabled=false' \
    'UPDATE projects SET group_runners_enabled=true'
deny_current '394 CI job services' "UPDATE ci_jobs SET services='[{\"name\":\"postgres:17\"}]'" \
    "UPDATE ci_jobs SET services='[]'"
deny_current '395 CI job retry_remaining' 'UPDATE ci_jobs SET retry_remaining=1' 'UPDATE ci_jobs SET retry_remaining=0'

for table in membership_requests project_repository_health; do
    deny_current "$table" "ALTER TABLE $table RENAME TO absent" "ALTER TABLE absent RENAME TO $table"
done
for field in projects.remove_source_branch_after_merge namespaces.request_access_enabled projects.request_access_enabled \
        accounts.updated_at projects.skip_branch_pipelines_for_mrs projects.group_runners_enabled \
        ci_jobs.services ci_jobs.retry_remaining; do
    table=${field%.*}
    column=${field#*.}
    deny_current "$column" "ALTER TABLE $table RENAME COLUMN $column TO absent" \
        "ALTER TABLE $table RENAME COLUMN absent TO $column"
done
deny_current 'history does not match' 'UPDATE _sqlx_migrations SET success=false WHERE version=388' \
    'UPDATE _sqlx_migrations SET success=true WHERE version=388'
deny_current 'history does not match' 'UPDATE _sqlx_migrations SET version=393 WHERE version=394' \
    'UPDATE _sqlx_migrations SET version=394 WHERE version=393'
[[ $(check_schema migrations 395 "$git_id" "$wiki_head") == 343 ]]
source_sql -c "INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time)
    VALUES(396,'future',true,sha384('future'::bytea),0)"
if check_schema migrations 396 "$git_id" "$wiki_head" 2>"$root/error"; then exit 1; fi
grep -Fxq 'Unsupported SQLx migration 396' "$root/error"
echo 'Verified the restored 395 fixture and rejected unsupported state, missing schema and invalid histories.'
