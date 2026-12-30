# shellcheck shell=bash
# Sourced by test-schema.sh for the isolated 387 and 395 databases.
set -euo pipefail
[[ ${BASH_SOURCE[0]} != "$0" ]] || exit 2
[[ ( $PGDATABASE == late_state || $PGDATABASE == current_state ) && $(source_sql -c 'SHOW data_directory') == "${root:?}/db" ]]
source_sql <<'SQL'
INSERT INTO accounts(username,token_digest) VALUES ('reader',sha256(gen_random_uuid()::text::bytea));
INSERT INTO projects(id,owner,name,ready) VALUES (gen_random_uuid(),'tester','e7aabbccdd-git',true);
INSERT INTO members(project_id,username,role,created_by_id)
SELECT p.id,'reader','reader',a.api_id FROM projects p JOIN accounts a ON p.owner=a.username;
INSERT INTO wiki_commits(project_id,sha) SELECT id,repeat('a',40) FROM projects;
INSERT INTO wiki_edits(seq,project_id,file_path,slug,page_id,title,format,content,front_matter,removed)
SELECT seq,project_id,'Guide.md','Guide',nextval('wiki_page_ids'),'Guide','markdown','Review steps','{}',false
FROM wiki_commits;
INSERT INTO issues(project_id,iid,title,author) SELECT id,1,'Issue',owner FROM projects;
INSERT INTO reviews(id,project_id,iid,title,author,source_branch,target_branch)
SELECT gen_random_uuid(),id,1,'Review',owner,'topic','main' FROM projects;
INSERT INTO project_webhooks(project_id,url,pipeline_events,enable_ssl_verification,issues_events)
SELECT id,'http://127.0.0.1:39623/issue',false,true,true FROM projects;
INSERT INTO project_webhook_events(hook_id,url,trigger,request_headers,request_data,response_headers,
                                   response_body,execution_duration,response_status)
SELECT h.id,h.url,'issue_hooks','{"Idempotency-Key":"00000000-0000-4000-8000-000000000001","webhook-id":"00000000-0000-4000-8000-000000000001"}',
    jsonb_build_object('object_attributes',jsonb_build_object('title',i.title,'id',i.id)),
    '{}','OK',0.1,'200' FROM project_webhooks h JOIN issues i USING (project_id);
INSERT INTO delivery_effects(destination,queue_id,source_id,object_kind,object_id,payload_sha256,state,receipt)
SELECT 'project_hook',1,'00000000-0000-4000-8000-000000000001','issue_hooks',id,
    sha256(convert_to(format('{"object_attributes":{"id":%s,"title":"Issue"}}',id),'UTF8')),
    'delivered','200' FROM issues;
INSERT INTO projects(id,owner,name,ready) VALUES (gen_random_uuid(),'tester','e7aabbccdd-ci',true);
INSERT INTO delivery_effects(destination,queue_id,source_id,object_kind,object_id,payload_sha256,state,receipt)
SELECT 'project_hook',2,'00000000-0000-4000-8000-000000000002','push_hooks',api_id,
    sha256('push'::bytea),'delivered','200' FROM projects WHERE name='e7aabbccdd-ci';
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,source,checkout_id)
SELECT 1,id,repeat('c',40),'main','tester','success','api',gen_random_uuid()
FROM projects WHERE name='e7aabbccdd-ci';
SQL
export CHECKPOINT=$root
export E7_LABEL=e7aabbccdd
journal=$(source_sql -c 'SELECT request_data FROM project_webhook_events' | jq -ceS . | sha256sum)
source_sql -v journal="${journal%% *}" >"$root/forge-deliveries.json" <<'SQL'
SELECT json_agg(json_build_object('object_kind',object_kind,'object_id',object_id,'source_id',source_id,
    'project_id',p.api_id,'payload_sha256',encode(payload_sha256,'hex'),
    'journal_sha256',CASE WHEN queue_id=1 THEN :'journal' END,
    'commit_sha',CASE WHEN queue_id=2 THEN repeat('c',40) END) ORDER BY queue_id)
FROM delivery_effects JOIN projects p ON p.name=CASE WHEN queue_id=2 THEN 'e7aabbccdd-ci' ELSE 'e7aabbccdd-git' END;
SQL
git_id=$(source_sql -c "SELECT id FROM projects WHERE name='e7aabbccdd-git'")
wiki_head=$(source_sql -c 'SELECT sha FROM wiki_commits')
if [[ $PGDATABASE == current_state ]]; then
    source tools/e8/test-current-state.sh
    return
fi

# Check both catalog and data on a restored copy of the real migrated fixture.
source_sql -d template1 -c 'CREATE DATABASE late_copy TEMPLATE template0'
pg_dump --no-owner --no-acl -d late_state | source_sql -d late_copy >/dev/null
export PGDATABASE=late_copy
source_sql -f tools/e8/test-late-indexes.sql
source_sql -f tools/e8/test-issue-times.sql >/dev/null
for bad_index in 'DROP INDEX pending_removals_due' \
    'DROP INDEX reviews_project_author; CREATE INDEX reviews_project_author ON reviews(author,project_id)' \
    "DROP INDEX delivery_effects_uncertain; CREATE INDEX delivery_effects_uncertain
         ON delivery_effects(destination,updated_at) WHERE state='retry'"; do
    if source_sql -c BEGIN -c "$bad_index" -f tools/e8/test-late-indexes.sql 2>"$root/error"; then
        echo 'Accepted a missing, reordered or incorrect partial index' >&2
        exit 1
    fi
    grep -Eq 'Missing or changed index|Wrong predicate for' "$root/error"
done
[[ $(check_schema migrations 387 "$git_id" "$wiki_head") == 336 ]]
source_sql -f tools/e8/reverse-ci.sql | jq -e '.pipelines==1 and .jobs==0' >/dev/null

deny_late() {
    local expected=$1 change=$2 restore=$3
    source_sql -c "$change"
    if check_late_state 2>"$root/error"; then echo "Accepted $expected" >&2; exit 1; fi
    grep -Fq "$expected" "$root/error" || { cat "$root/error" >&2; exit 1; }
    source_sql -c "$restore"
    check_late_state
}
deny_late '356 issue journal' \
    "UPDATE project_webhook_events SET request_data=jsonb_set(request_data,'{object_attributes,title}',to_jsonb('Other'::text))" \
    "UPDATE project_webhook_events SET request_data=jsonb_set(request_data,'{object_attributes,title}',to_jsonb('Issue'::text))"
for change in "state='uncertain'" "state='retry'" "state='failed'" "source_id='other'" \
        "destination='mail'" "object_id=NULL" "receipt='201'"; do
    deny_late '356 delivery receipt' "UPDATE delivery_effects SET $change WHERE queue_id=1" \
        "UPDATE delivery_effects SET state='delivered',source_id='00000000-0000-4000-8000-000000000001',destination='project_hook',
            object_id=(SELECT id FROM issues),receipt='200' WHERE queue_id=1"
done
deny_late '356 delivery receipt' \
    "INSERT INTO delivery_effects(destination,queue_id,source_id,object_kind,object_id,payload_sha256,state,receipt)
       SELECT destination,3,source_id,object_kind,object_id,payload_sha256,state,receipt FROM delivery_effects WHERE queue_id=1" \
    'DELETE FROM delivery_effects WHERE queue_id=3'
deny_late '356 delivery receipt' \
    "UPDATE delivery_effects SET payload_sha256=sha256('wrong'::bytea) WHERE queue_id=2" \
    "UPDATE delivery_effects SET payload_sha256=sha256('push'::bytea) WHERE queue_id=2"
deny_late '351 imported pipeline or tag' \
    'UPDATE ci_pipelines SET tag=true' 'UPDATE ci_pipelines SET tag=false'
deny_late '385 trigger history' \
    "INSERT INTO ci_pipeline_triggers(project_id,owner,token_digest,encrypted_token,short_token)
        SELECT id,owner,sha256(gen_random_uuid()::text::bytea),'fixture'::bytea,'test'
        FROM projects WHERE name='e7aabbccdd-ci'" 'DELETE FROM ci_pipeline_triggers'
deny_late '355 active cutover' \
    "INSERT INTO forge_cutover(checkpoint,origin,watermarks) VALUES (gen_random_uuid(),'test','{}')" \
    'DELETE FROM forge_cutover'
deny_late '364 unknown grant creator' \
    "UPDATE members SET created_by_id=(SELECT api_id FROM accounts WHERE username='reader')" \
    "UPDATE members SET created_by_id=(SELECT api_id FROM accounts WHERE username='tester')"
deny_late '369-378 incomplete account' 'UPDATE accounts SET color_scheme_id=NULL' 'UPDATE accounts SET color_scheme_id=1'
deny_late '376-383 user preferences' \
    "INSERT INTO user_preferences(user_id,created_at,updated_at,projects_sort)
        SELECT api_id,now(),now(),'name_asc' FROM accounts" 'DELETE FROM user_preferences'
deny_late '386 group runner policy' \
    'UPDATE namespaces SET shared_runners_enabled=false,allow_descendants_override_disabled_shared_runners=true' \
    'UPDATE namespaces SET shared_runners_enabled=true,allow_descendants_override_disabled_shared_runners=false'
deny_late '387 project runner policy' 'UPDATE projects SET shared_runners_enabled=false' \
    'UPDATE projects SET shared_runners_enabled=true'
deny_late 'review_closing_candidates' 'ALTER TABLE review_closing_candidates RENAME TO absent' \
    'ALTER TABLE absent RENAME TO review_closing_candidates'

deny_late '350 imported issue event' \
    "INSERT INTO issue_state_events(issue_id,author,state,gitlab_source_id,source_commit)
        SELECT id,author,'closed',1,repeat('a',40) FROM issues" 'DELETE FROM issue_state_events'
deny_late '357 pending' 'INSERT INTO pending_repository_removals(project_id) VALUES(gen_random_uuid())' \
    'DELETE FROM pending_repository_removals'
deny_late '360-362 design' \
    "INSERT INTO issue_design_versions(issue_id,sha,author,created_at,parent_sha)
        SELECT id,repeat('b',40),author,now(),repeat('a',40) FROM issues;
     INSERT INTO issue_designs(issue_id,iid,filename) SELECT id,1,'screen.png' FROM issues;
     INSERT INTO issue_design_discussions(id,issue_id,design_id,version_id,x,y,width,height,source_thread,
                                          original_x,original_y,original_width,original_height)
        SELECT gen_random_uuid(),d.issue_id,d.id,v.id,3,2,10,10,repeat('f',40),1,2,5,5
        FROM issue_designs d JOIN issue_design_versions v USING(issue_id);
     INSERT INTO issue_design_notes(discussion_id,author,body,editor,last_edited_at,imported)
        SELECT id,'tester','edited','reader',now(),true FROM issue_design_discussions" \
    'DELETE FROM issue_design_versions; DELETE FROM issue_designs'
deny_late '361 imported note receipt' \
    "INSERT INTO gitlab_issue_imports(target_project,source_project,source_issue,issue_id,fingerprint)
        SELECT project_id,1,1,id,sha256('issue') FROM issues;
     INSERT INTO issue_notes(issue_id,author,body) SELECT id,author,'old' FROM issues;
     INSERT INTO gitlab_issue_note_imports(target_project,source_project,source_issue,source_note,note_id)
        SELECT i.project_id,1,1,1,n.id FROM issue_notes n JOIN issues i ON i.id=n.issue_id;
     DELETE FROM issue_notes" 'DELETE FROM gitlab_issue_imports'
deny_late '361 imported note receipt' \
    "INSERT INTO gitlab_review_imports(target_project,source_project,source_review,review_id,source_updated_at,fingerprint)
        SELECT project_id,1,1,id,now(),sha256('review') FROM reviews;
     INSERT INTO review_comments(review_id,author,body) SELECT id,author,'old' FROM reviews;
     INSERT INTO gitlab_review_note_imports(target_project,source_project,source_review,source_note,comment_id)
        SELECT r.project_id,1,1,1,n.id FROM review_comments n JOIN reviews r ON r.id=n.review_id;
     DELETE FROM review_comments" 'DELETE FROM gitlab_review_imports'
deny_late '363-366 imported grants' \
    "INSERT INTO gitlab_member_imports(project_id,source_container,source_member,source_user,username,access_level,source_created_at)
        SELECT id,1,1,1,'reader',10,now() FROM projects WHERE name='e7aabbccdd-ci'" 'DELETE FROM gitlab_member_imports'
deny_late '363-366 imported grants' \
    "INSERT INTO gitlab_member_imports(namespace_id,source_container,source_member,source_user,username,access_level,group_source_created_at)
        SELECT id,2,1,1,'reader',20,now() FROM namespaces WHERE personal_owner='tester'" 'DELETE FROM gitlab_member_imports'
deny_late '370-374 unmapped discussion' \
    "INSERT INTO issue_notes(issue_id,author,body,imported_discussion_id)
        SELECT id,author,'issue',repeat('a',40) FROM issues" 'DELETE FROM issue_notes'
deny_late '370-374 unmapped discussion' \
    "INSERT INTO review_comments(review_id,author,body,imported_discussion_id)
        SELECT id,author,'review',repeat('b',40) FROM reviews" 'DELETE FROM review_comments'
# Omission is encoded by a flag and an empty string, never a physical SQL NULL.
deny_late '377 inconsistent review description' \
    'ALTER TABLE reviews ALTER COLUMN description DROP NOT NULL; UPDATE reviews SET description=NULL' \
    "UPDATE reviews SET description=''; ALTER TABLE reviews ALTER COLUMN description SET NOT NULL"
deny_late '381 imported closure' \
    "INSERT INTO gitlab_review_imports(target_project,source_project,source_review,review_id,source_updated_at,fingerprint)
        SELECT project_id,1,1,id,now(),sha256('review') FROM reviews;
     INSERT INTO gitlab_review_closures(target_project,source_project,source_review,source_event,fingerprint)
        SELECT project_id,1,1,1,sha256('closure') FROM reviews" 'DELETE FROM gitlab_review_imports'
deny_late '382 issue mention' \
    'INSERT INTO issue_review_mentions(issue_id,review_id,author)
        SELECT i.id,r.id,r.author FROM issues i JOIN reviews r USING(project_id)' 'DELETE FROM issue_review_mentions'
deny_late '384 pending closing link' \
    'INSERT INTO review_closing_candidates SELECT r.id,i.id FROM reviews r JOIN issues i USING(project_id)' \
    'DELETE FROM review_closing_candidates'

# Changing both the supplied SQL and its applied digest must still fail.
cp -R migrations "$root/altered"
printf '\n' >>"$root/altered/0387_project_shared_runners.sql"
digest=$(sha384sum "$root/altered/0387_project_shared_runners.sql")
source_sql -c "UPDATE _sqlx_migrations SET checksum=decode('${digest%% *}','hex') WHERE version=387"
if check_sqlx_history "$root/altered" 387 2>"$root/error"; then exit 1; fi
grep -Fxq 'Unexpected SQLx 387 checksums' "$root/error"
echo 'Verified the pinned 387 source, refused changed state and a substituted migration.'
