#!/usr/bin/env bash
# Apply the real SQLx DDL on an isolated PostgreSQL 17 socket. No CE runtime.
set -euo pipefail
umask 077
source tools/e8/reverse/early-state.sh
root=$(mktemp -d /tmp/e8-early.XXXXXXXX)
cleanup() {
    if [[ -f $root/db/postmaster.pid ]]; then
        pg_ctl -D "$root/db" -m fast -w stop >/dev/null || return 1
    fi
    rm -rf -- "$root"
}
trap cleanup EXIT
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export PGHOST=$root PGPORT=18555 PGUSER=bench PGDATABASE=postgres
initdb -D "$root/db" -U bench --auth-host=reject --auth-local=trust --locale=C.UTF-8 >/dev/null
pg_ctl -D "$root/db" -o "-h '' -k $root -p $PGPORT" -w -l "$root/log" start >/dev/null
source_sql() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
[[ $(source_sql -c 'SHOW data_directory') == "$root/db" ]]
[[ $(source_sql -c 'SHOW server_version_num') == 17???? ]]
[[ $(source_sql -c 'SHOW listen_addresses') == '' ]]

# Keep each invalid state inside its own transaction. An invalid mutation or
# an unrelated SQL error must not count as a successful refusal.
reject() (
    local migration=$1 change=$2 expected=${3:-"Cannot replay GitCrab state on CE at SQLx $1"}
    source_sql() { psql -XqAt -v ON_ERROR_STOP=1 -c BEGIN -c "$change" "$@" -c ROLLBACK; }
    if check_early_state "$migration" 2>"$root/error"; then
        echo "Accepted unexpected state at $migration: $change" >&2
        exit 1
    fi
    grep -Fq "$expected" "$root/error" || { cat "$root/error" >&2; exit 1; }
)

# The shared note sequence is introduced with an exclusive lock in 323.
for file in migrations/*.sql; do
    [[ $file < migrations/0321 ]] || break
    printf '\\i %s\n' "$file"
done | source_sql --single-transaction >/dev/null
source_sql <<'SQL'
INSERT INTO accounts(username,token_digest) VALUES('tester',sha256('fixture'));
INSERT INTO projects(id,owner,name,ready,api_id) OVERRIDING SYSTEM VALUE
SELECT gen_random_uuid(),'tester','e7ac0383b1-'||kind,true,api_id
FROM (VALUES (711,'git'),(712,'registry'),(713,'ci'),(714,'ui')) AS p(api_id,kind);
INSERT INTO issues(project_id,iid,title,author) SELECT id,1,'issue',owner FROM projects WHERE api_id=714;
INSERT INTO reviews(id,project_id,iid,title,author,source_branch,target_branch)
   SELECT gen_random_uuid(),id,1,'review',owner,'work','main' FROM projects WHERE api_id=711;
INSERT INTO project_uploads(project_id,secret,filename) SELECT id,repeat('a',32),'attachment.txt' FROM projects WHERE api_id=711;
INSERT INTO namespaces(id,kind,name,path,full_path,traversal_ids) OVERRIDING SYSTEM VALUE
   VALUES (41,'group','source','source','source','{41}'),(42,'group','invited','invited','invited','{42}');
INSERT INTO snippets(repo_id,owner,title,head,file_paths,visibility) VALUES (gen_random_uuid(),'tester','snip',repeat('a',40),'{demo.txt}','private');
INSERT INTO snippet_notes(snippet_id,author,body,individual) SELECT id,owner,'text',true FROM snippets;
SQL
check_early_state 320
for version in {321..328} 330 331 332 338 339 340 341; do
    if (( version == 323 )); then
        # A pre-upgrade review can share its original REST ID with an edit
        # event. The migration keeps that ID and allocates a GraphQL alias.
        source_sql -d template1 -c 'CREATE DATABASE legacy TEMPLATE postgres'
        (
            export PGDATABASE=legacy
            source_sql -1 <<'SQL'
INSERT INTO review_comments(review_id,author,body) SELECT id,author,'old review' FROM reviews;
INSERT INTO issue_edit_events(issue_id,author,old_title,new_title) SELECT id,author,'old','new' FROM issues;
\i migrations/0323_review_note_global_ids.sql
SQL
            [[ $(source_sql -c 'SELECT id,legacy_graphql_id FROM review_comments') == '1|2' ]]
            [[ $(source_sql -c "SELECT nextval('issue_notes_id_seq')") == 3 ]]
            reject 323 'SELECT 1 WHERE false'
        )
    fi
    source_sql --single-transaction -f migrations/0"${version}"_*.sql
    check_early_state "$version"
    if (( version == 321 )); then
        source_sql <<'SQL'
INSERT INTO project_daily_fetches(project_id,day,fetches)
SELECT id,(now() AT TIME ZONE 'UTC')::date-age,n FROM projects
JOIN (VALUES (711,30,2),(711,29,3),(711,0,9),(712,0,14),(713,0,2147483647)) AS f(api_id,age,n) USING (api_id);
SQL
    elif (( version == 323 )); then
        source_sql <<'SQL'
INSERT INTO review_comments(review_id,author,body) SELECT id,author,'review' FROM reviews;
INSERT INTO issue_edit_events(issue_id,author,old_title,new_title) SELECT id,author,'old','new' FROM issues;
SQL
    fi
    check_early_state "$version"
done
for pair in 321:project_daily_fetches 322:group_group_links 323:review_comments 323:issue_edit_events \
    324:ci_freeze_periods 325:project_topic_ids 326:projects 327:feature_flag_user_lists \
    327:feature_flag_user_list_counters 328:project_feature_flags 328:feature_flag_strategies \
    328:feature_flag_scopes 330:issue_note_awards 331:snippet_awards 331:snippet_note_awards \
    332:review_rebases 338:project_uploads 339:badges 340:issue_designs 341:project_labels; do
    reject "${pair%:*}" "ALTER TABLE ${pair#*:} RENAME TO hidden" "relation \"public.${pair#*:}\" does not exist"
done
for field in 323:review_comments.legacy_graphql_id 326:projects.feature_flags_minimum_role \
    338:project_uploads.group_id 340:issue_designs.imported 341:project_labels.description_provided; do
    table=${field#*:}
    reject "${field%:*}" "ALTER TABLE ${table%.*} RENAME COLUMN ${field#*.} TO missing" "column \"${field#*.}\" does not exist"
done
# Even a table with no rows must retain the source bigint and calendar day.
reject 321 'DELETE FROM project_daily_fetches; ALTER TABLE project_daily_fetches ALTER COLUMN fetches TYPE integer'
reject 321 'ALTER TABLE project_daily_fetches ALTER COLUMN day TYPE timestamp'
for n in 2147483648 9007199254740993; do
    reject 321 "UPDATE project_daily_fetches SET fetches=$n WHERE fetches=9"
done
reject 321 "UPDATE project_daily_fetches SET day=(now() AT TIME ZONE 'UTC')::date+1 WHERE fetches=2"
reject 321 "UPDATE project_daily_fetches SET day='-infinity' WHERE fetches=2"
reject 322 'INSERT INTO group_group_links(source_id,invited_id,group_access,expires_at) VALUES(41,42,30,current_date-1)'
reject 323 'UPDATE review_comments SET legacy_graphql_id=21'
reject 323 'UPDATE review_comments SET id=(SELECT id FROM issue_edit_events)'
reject 323 'ALTER SEQUENCE issue_notes_id_seq RESTART WITH 2'
reject 324 "INSERT INTO ci_freeze_periods(project_id,freeze_start,freeze_end,cron_timezone)
            SELECT id,'0 22 * * *','0 8 * * *','Asia/Tokyo' FROM projects WHERE api_id=713"
reject 325 "UPDATE projects SET topics='{red}' WHERE api_id=711"
reject 325 "INSERT INTO project_topic_ids(name) VALUES('removed')"
reject 326 "UPDATE projects SET feature_flags_minimum_role='owner' WHERE api_id=714"
reject 327 'INSERT INTO feature_flag_user_list_counters SELECT id,7 FROM projects WHERE api_id=711'
reject 327 "INSERT INTO feature_flag_user_lists(project_id,iid,name,user_xids) SELECT id,7,'test','tester' FROM projects WHERE api_id=711"
reject 328 "INSERT INTO project_feature_flags(project_id,name,active) SELECT id,'test',false FROM projects WHERE api_id=711"
reject 330 "INSERT INTO issue_notes(issue_id,author,body) SELECT id,author,'ok' FROM issues;
            INSERT INTO issue_note_awards(note_id,username,name) SELECT id,author,'heart' FROM issue_notes"
reject 331 "INSERT INTO snippet_awards(snippet_id,username,name) SELECT id,owner,'heart' FROM snippets"
reject 331 "INSERT INTO snippet_note_awards(note_id,username,name) SELECT id,author,'heart' FROM snippet_notes"
for state in "NULL,sha256('fixture')" 'now(),NULL'; do
    reject 332 "INSERT INTO review_rebases(review_id,actor,source_branch,target_branch,head_sha,base_sha,skip_ci,completed_at,token_digest)
                SELECT id,author,source_branch,target_branch,repeat('a',40),repeat('b',40),false,$state FROM reviews"
done
reject 338 'UPDATE project_uploads SET project_id=NULL,group_id=41'
reject 338 'UPDATE project_uploads SET internal_issue_id=(SELECT id FROM issues)'
reject 339 "INSERT INTO badges(group_id,link_url,image_url) VALUES(41,'link','image')"
reject 339 "INSERT INTO badges(project_id,link_url,image_url) SELECT id,'link','image' FROM projects WHERE api_id=711"
for flag in true false; do
    reject 340 "INSERT INTO issue_designs(filename,issue_id,iid,imported) SELECT 'a.png',id,1,$flag FROM issues"
    reject 341 "INSERT INTO project_labels(project_id,name,description_provided) SELECT id,'label',$flag FROM projects WHERE api_id=711"
done
check_early_state 341
echo 'Verified 15 SQLx boundaries from 321 through 341 and refused missing relations and unmapped state.'

# Model the partitioned CE 19.6.2 table and exercise the real import SQL
# against a second database. There is deliberately no default partition.
export FBASE=$root E7_LABEL=e7ac0383b1
capture_daily_fetches restore
capture_daily_fetches verify
source_sql -c 'UPDATE project_daily_fetches SET fetches=5-fetches WHERE fetches IN (2,3)'
if capture_daily_fetches verify >/dev/null 2>&1; then exit 1; fi
source_sql -c 'UPDATE project_daily_fetches SET fetches=5-fetches WHERE fetches IN (2,3)'
capture_daily_fetches verify
source_sql -c 'CREATE DATABASE model'
model() { source_sql -d model "$@"; }
model <<'SQL'
SET TIME ZONE 'UTC';
CREATE TABLE projects(id bigint PRIMARY KEY,namespace_id bigint,project_namespace_id bigint,path text,organization_id bigint);
CREATE TABLE namespaces(id bigint PRIMARY KEY,parent_id bigint,type text,path text,organization_id bigint);
CREATE TABLE routes(namespace_id bigint,source_id bigint,source_type text,path text);
INSERT INTO projects SELECT id,77,id+100,'e7ac0383b1-'||name,1
   FROM (VALUES(911,'git'),(912,'registry'),(913,'ci'),(914,'ui')) AS p(id,name);
INSERT INTO namespaces VALUES(77,NULL,'User','tester',1);
INSERT INTO namespaces SELECT project_namespace_id,namespace_id,'Project',path,organization_id FROM projects;
INSERT INTO routes SELECT project_namespace_id,id,'Project','tester/'||path FROM projects;
CREATE TABLE project_daily_statistics (
    id bigserial NOT NULL, project_id bigint NOT NULL REFERENCES projects,
    fetch_count integer NOT NULL, date date NOT NULL, PRIMARY KEY(id,date)
) PARTITION BY RANGE(date);
CREATE UNIQUE INDEX project_day ON project_daily_statistics(project_id,date DESC);
SELECT format('CREATE TABLE early_days PARTITION OF project_daily_statistics FOR VALUES FROM (%L) TO (%L)',
    current_date-31,current_date)
\gexec
SELECT format('CREATE TABLE today PARTITION OF project_daily_statistics FOR VALUES FROM (%L) TO (%L)',
    current_date,current_date+1)
\gexec
SQL
jq '{projects:[.projects[]|{source:del(.api_id),target:{id:(.api_id+200),api_id,path,namespace:77,project_namespace:(.api_id+300)}}]}' \
   "$root/fetches.source" >"$root/relations.json"
replay() {
    model -v snapshot="$(<"$root/fetches.source")" -v relations="$(<"$root/relations.json")" \
        -v initial="$1" -f tools/e8/reverse/fetches.sql
}
refuse_replay() {
    if replay "$1" >"$root/observed" 2>"$root/error"; then echo "Accepted $2" >&2; exit 1; fi
    grep -Fq "$2" "$root/error" || { cat "$root/error" >&2; exit 1; }
}
model -c 'ALTER TABLE project_daily_statistics DETACH PARTITION today'
refuse_replay true 'no partition'
[[ $(model -c 'SELECT count(*) FROM project_daily_statistics') == 0 ]]
model <<'SQL'
SET TIME ZONE 'UTC';
SELECT format('ALTER TABLE project_daily_statistics ATTACH PARTITION today FOR VALUES FROM (%L) TO (%L)',
    current_date,current_date+1)
\gexec
SQL
replay true >"$root/receipt"
[[ $(wc -l <"$root/receipt") == 5 ]]
[[ $(model -c "SELECT project_id,date-(now() AT TIME ZONE 'UTC')::date,fetch_count
    FROM project_daily_statistics ORDER BY project_id,date") == $'911|-30|2\n911|-29|3\n911|0|9\n912|0|14\n913|0|2147483647' ]]
refuse_replay true 'requires an empty disposable target'
replay false | cmp "$root/receipt" -
model -c 'UPDATE project_daily_statistics SET fetch_count=5-fetch_count WHERE fetch_count IN (2,3)'
refuse_replay false 'counts or dates diverged'
model -c 'UPDATE project_daily_statistics SET fetch_count=5-fetch_count WHERE fetch_count IN (2,3)'
model -c "UPDATE routes SET path='tester/drift' WHERE source_id=914"
refuse_replay false 'project or namespace'
model -c "UPDATE routes SET path='tester/e7ac0383b1-ui' WHERE source_id=914"
model -c 'UPDATE projects SET namespace_id=78 WHERE id=911'
refuse_replay false 'project or namespace'
model -c 'UPDATE projects SET namespace_id=77 WHERE id=911'
model -c 'UPDATE namespaces SET organization_id=2 WHERE id=77'
refuse_replay false 'project or namespace'
model -c 'UPDATE namespaces SET organization_id=1 WHERE id=77'
model -c 'UPDATE namespaces SET organization_id=2 WHERE id=1014'
refuse_replay false 'project or namespace'
model -c 'UPDATE namespaces SET organization_id=1 WHERE id=1014'
# Both dates fall outside the API window. Counts, totals and projects are unchanged.
model -c 'UPDATE project_daily_statistics SET date=date-1 WHERE fetch_count=2'
refuse_replay false 'counts or dates diverged'
model -c 'UPDATE project_daily_statistics SET date=date+1 WHERE fetch_count=2'
model -c 'ALTER TABLE project_daily_statistics ALTER COLUMN fetch_count TYPE bigint'
refuse_replay false 'Unexpected CE daily fetch column types'
model -c 'ALTER TABLE project_daily_statistics ALTER COLUMN fetch_count TYPE integer'
replay false | cmp "$root/receipt" -
highest=$(model -c 'SELECT max(id) FROM project_daily_statistics')
model -c "ALTER SEQUENCE project_daily_statistics_id_seq RESTART WITH $highest"
refuse_replay false 'Invalid daily statistic ID'
model -c "ALTER SEQUENCE project_daily_statistics_id_seq RESTART WITH $((highest+1))"
replay false | cmp "$root/receipt" -
model -c "UPDATE project_daily_statistics SET id=$highest WHERE fetch_count=2"
refuse_replay false 'Invalid daily statistic ID'
echo 'Verified five daily fetch rows, rollback, retry, project mappings, historical totals and ID allocation on the PostgreSQL model.'
