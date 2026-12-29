# shellcheck shell=bash
# All inputs are local to the conversion. Do not fetch a missing object from CE.
status=$work/proof.json
failure=restart
failed() {
    jq -n --arg error "$failure" '{version:1,complete:false,failed:$error}' > "$status"
}
trap 'if (($?)); then failed; fi' EXIT
(cd "$work" && grep -Eq '^[0-9a-f]{64}  initial-db$' SHA256SUMS && sha256sum --quiet -c SHA256SUMS)
manifest=$work/manifest.json
git_id=$(jq -er .projects.git "$manifest")
ui_id=$(jq -er .projects.ui "$manifest")
registry_id=$(jq -er .projects.registry "$manifest")
owner=$(jq -er .owner.username "$work/credentials.json")
initial_db=$(<"$work/initial-db")
current_db=$(db_start_us)
[[ $initial_db =~ ^[1-9][0-9]{0,17}$ && $current_db =~ ^[1-9][0-9]{0,17}$ ]]
(( current_db > initial_db ))
[[ $(<"$work/initial-server") != "$(<"$work/server.pid")" ]]
[[ $(<"$work/initial-registry") != "$(<"$work/registries/forge/registry.pid")" ]]
data_directory=$(target_db -c 'SHOW data_directory')
[[ $data_directory == "$work/db" ]]
source tools/e8/snippet-sequence.sh
snippet_sequence target_db | cmp "$work/snippet-sequence.json" -
source tools/e8/project-sequence.sh
project_sequence target_db forge | cmp "$work/project-sequence" -
project_sequence target_db forge saved-view | cmp "$work/saved-view-sequence" -
server=$(<"$work/server.pid")
[[ $(readlink "/proc/$server/exe") == "$(realpath "$FORGE_BIN")" ]]
if find "$work/repos" \( -name alternates -o -type l \) -print -quit | grep .; then
    echo 'Original stores are still attached' >&2
    exit 1
fi

# Pending groups deny variable reads, so verify actual absence in storage.
failure=ci_settings
[[ $(target_db -c 'SELECT NOT EXISTS (SELECT FROM ci_group_variables)
    AND NOT EXISTS (SELECT FROM ci_project_variables)
    AND NOT EXISTS (SELECT FROM ci_pipeline_triggers)') == t ]]

failure=release_links
[[ $(target_db -c 'SELECT NOT EXISTS (SELECT FROM release_links)') == t ]]

failure=visits
[[ $(target_db -v visits="$(<"$work/ce/visits")" <<'SQL'
WITH expected AS (
    SELECT username, project, visited_at
    FROM json_to_recordset(:'visits'::json) v(username text, project bigint, visited_at timestamptz)
), actual AS (
    SELECT username, p.api_id, visited_at FROM navigation_namespace_visits v LEFT JOIN projects p ON v.project_id=p.id
)
SELECT NOT EXISTS ((TABLE expected EXCEPT ALL TABLE actual) UNION ALL (TABLE actual EXCEPT ALL TABLE expected));
SQL
) == t ]]

failure=identity
source tools/e8/forward-identity.sh
check_forward_receipts
forward_identity verify

failure=credentials
source tools/e8/callouts.sh
callout_rows forge target_db | cmp "$source/callouts" -
if [[ -s $source/revoked-pat ]]; then
    source tools/e8/revoke-record.sh
    revoked_record forge target_db ce | cmp "$source/revoked-pat" -
fi
for role in owner developer reporter outsider; do
    api "$role" user 200
    jq -e --slurpfile c "$work/credentials.json" --arg role "$role" \
        '[.id,.username]==($c[0][$role]|[.id,.username])' "$work/response" >/dev/null
done
target_db -F $'\t' -c 'SELECT a.source_user,k.fingerprint FROM ssh_keys k
    LEFT JOIN gitlab_account_imports a USING (username)' | LC_ALL=C sort | cmp "$work/expected-keys" -
target_db -F $'\t' -c 'SELECT api_id,actor,greatest(direct_level,group_level)
    FROM project_membership ORDER BY api_id,actor COLLATE "C"' | cmp "$source/grants" -

failure=group
group_id=$(jq -er .id "$source/group")
api owner "groups/$group_id" 200
jq -e --slurpfile g "$source/group" '
    .id==$g[0].id and .full_path==$g[0].full_path and .visibility=="private"
    and .marked_for_deletion_on==$g[0].marked_on and .pending_deletion==true
    and .permanent_deletion_date==$g[0].delete_on' "$work/response" >/dev/null
api owner "groups/$group_id/members/all" 200
jq -e --arg owner "$owner" 'length==1 and .[0].username==$owner and .[0].access_level==50
    and .[0].expires_at==null' "$work/response" >/dev/null
for role in outsider developer reporter; do api "$role" "groups/$group_id" 404; done

failure=projects
for name in git registry ui ci; do
    project=$(jq -er --arg name "$name" '.projects[$name]' "$manifest")
    api owner "projects/$owner%2F$E7_LABEL-$name" 200
    jq -e --slurpfile policy "$source/$name/api" --arg path "$owner/$E7_LABEL-$name" \
        '.id==$policy[0].id and .path_with_namespace==$path and .visibility=="private"
         and .lfs_enabled==$policy[0].lfs_enabled' "$work/response" >/dev/null
    for role in outsider developer reporter; do
        user=$(jq -er --arg role "$role" '.[$role].username' "$work/credentials.json")
        code=$(awk -v id="$project" -v user="$user" '$1==id && $2==user {found=1} END{print found?200:404}' "$source/grants")
        api "$role" "projects/$project" "$code"
    done
    api owner "projects/$project/protected_branches" 200
    jq -e --slurpfile expected "$source/branches-$project" '
        def policy: map([.name,.allow_force_push, [.push_access_levels[].access_level], [.merge_access_levels[].access_level]])|sort;
        policy==($expected|policy)' "$work/response" >/dev/null
    uuid=$(target_db -c "SELECT id FROM projects WHERE api_id=$project AND ready")
    [[ $uuid =~ ^[0-9a-f-]{36}$ ]]
    path=$(awk -v id="$project" '$1==id {print $2}' "$source/repositories")
    git -C "$FORGE_REPOS/$uuid.git" fsck --full --no-dangling >&2
    git -C "$work/git-data/repositories/$path.git" for-each-ref --format='%(objectname) %(refname)' refs/heads refs/tags > "$work/refs"
    git -C "$FORGE_REPOS/$uuid.git" for-each-ref --format='%(objectname) %(refname)' refs/heads refs/tags | cmp "$work/refs" -
    [[ $(target_db -c "SELECT encode(import_digest,'hex') FROM projects WHERE api_id=$project") == \
        "$(jq -er .snapshot_sha256 "$work/$name.json")" ]]
done
api developer "projects/$git_id/repository/branches/feature-02" 200
jq -e '.protected and .can_push==false' "$work/response" >/dev/null

failure=objects
api reporter "projects/$registry_id/repository/files/payload.bin/raw?ref=main&lfs=true" 200
read -r oid size < "$work/lfs"
[[ $(stat -c%s "$work/response") == "$size" && $(sha256sum < "$work/response") == "$oid  -" ]]
url=$(jq -er '.secret+"/"+.filename | select(test("^[a-f0-9]{32}/attachment.txt$"))' "$source/attachments")
api reporter "projects/$git_id/uploads/$url" 200
[[ $(sha256sum < "$work/response") == "$(jq -er .sha256 "$source/attachments")  -" ]]
api outsider "projects/$git_id/uploads/$url" 404
api owner "projects/$ui_id/integrations/external-wiki" 200
jq -e --slurpfile config "$source/integration" '.active and .properties==$config[0]' "$work/response" >/dev/null
api owner "projects/$git_id/hooks" 200
hook=$(jq -er --slurpfile expected "$source/hook" 'select(length==1 and .[0].url==$expected[0].url and .[0].issues_events) | .[0].id' "$work/response")
api owner "projects/$git_id/hooks/$hook/events" 200
jq -e --slurpfile delivery "$source/event" 'length==1 and .[0].id==$delivery[0].id and .[0].response_status=="200"' \
    "$work/response" >/dev/null

failure=issues
target_db -v label="$E7_LABEL" -v edit="$(<"$source/edit")" -v write=false <tools/e8/forward-edit.sql
deleted=$(jq -er .marker.deleted "$manifest")
api owner "projects/$ui_id/issues/$deleted" 404
for project in "$ui_id" "$git_id"; do
    expected=issues
    if [[ $project == "$git_id" ]]; then expected=delivery; fi
    api owner "projects/$project/issues" 200
    jq -e --slurpfile issues "$source/$expected" '
        def fields: map([.iid,.title,.description,.state])|sort;
        fields==($issues|fields) and ($issues|all(.imported_from==0))
        and all(.imported==false and .imported_from=="none")' "$work/response" >/dev/null
done
target_db -c "SELECT json_agg(json_build_array(e.gitlab_source_id,a.source_user,e.state,e.created_at) ORDER BY e.id)
    FROM issue_state_events e JOIN gitlab_account_imports a ON e.author=a.username" > "$work/transitions"
jq -es --slurpfile target "$work/transitions" '[.[].resource_state_events[]|[.id,.user_id,.state,.created_at]]==$target[0]' \
    "$source/issues" >/dev/null


failure=relations
target_db <<'SQL' > "$work/links.json"
SELECT json_build_object(
    'schema',(SELECT max(version) FROM _sqlx_migrations WHERE success),
    'accounts',(SELECT json_agg(json_build_array(source_user,api_id) ORDER BY source_user)
        FROM gitlab_account_imports JOIN accounts USING(username)),
    'projects',(SELECT json_agg(json_build_array(m.source_id,p.api_id,p.id) ORDER BY p.api_id)
        FROM gitlab_repository_import_projects m JOIN projects p ON p.id=m.target_project AND p.api_id=m.source_id),
    'issues',(SELECT json_agg(json_build_array(m.source_issue,i.id,i.iid) ORDER BY i.id)
        FROM gitlab_issue_imports m JOIN issues i ON i.id=m.issue_id AND i.project_id=m.target_project),
    'reviews',(SELECT json_agg(json_build_array(m.source_review,r.api_id,r.iid))
        FROM gitlab_review_imports m JOIN reviews r ON r.id=m.review_id AND r.project_id=m.target_project),
    'notes',(SELECT json_agg(json_build_array(n.source_note,c.id)) FROM gitlab_review_note_imports n
        JOIN review_comments c ON c.id=n.comment_id JOIN gitlab_review_imports m
        ON m.source_review=n.source_review AND m.review_id=c.review_id),
    'uploads',(SELECT json_agg(json_build_array(m.source_upload_id,u.id,a.source_user,encode(u.sha256,'hex')))
        FROM gitlab_upload_imports m JOIN project_uploads u ON m.upload_id=u.id AND m.project_id=u.project_id
        AND m.sha256=u.sha256 JOIN gitlab_account_imports a ON a.username=u.uploaded_by),
    'hooks',(SELECT json_agg(json_build_array(m.source_id,h.id,e.id)) FROM gitlab_project_webhook_imports m
        JOIN project_webhooks h ON m.target_hook=h.id JOIN project_webhook_events e ON e.hook_id=h.id),
    'subscriptions',(SELECT count(*) FROM thread_subscriptions s JOIN issues i
        ON i.project_id=s.project_id AND i.iid=s.issue_iid WHERE NOT s.subscribed),
    'unvalidated',(SELECT count(*) FROM pg_constraint WHERE contype='f' AND NOT convalidated));
SQL
jq -e --slurpfile upload "$source/attachments" --slurpfile event "$source/event" --slurpfile m "$manifest" \
    '(.projects|length)==4 and (.accounts|length)==4 and (.issues|length)==3 and (.reviews|length)==1
     and any(.issues[]; .[0]==$m[0].marker.id and .[2]==$m[0].marker.iid)
     and (.notes|length)==1 and (.uploads|length)==1 and .uploads[0][0]==$upload[0].id
     and .uploads[0][2:]==[$upload[0].uploaded_by,$upload[0].sha256] and (.hooks|length)==1
     and .hooks[0][0]==$event[0].web_hook_id and .hooks[0][2]==$event[0].id and .subscriptions==1
     and .unvalidated==0' "$work/links.json" >/dev/null

failure=review-versions
source tools/e8/verify-review-versions.sh
mr=$(jq -er '.reviews[0][1]' "$work/links.json")
iid=$(jq -er '.reviews[0][2]' "$work/links.json")
verify_review_versions "$source/reviews" "$git_id" "$mr" "$iid" forge

failure=ci
bash tools/e8/forward-ci.sh verify > "$work/ci-proof.json"
failure=fetches
source tools/e8/forward-fetches.sh
replay_ce_fetches false
if [[ -s $work/ci/queues/fetches ]]; then
    today=$(date -u +%F)
    first=$(date -u -d "$today -29 days" +%F)
    for name in git registry ui ci; do
        project=$(jq -er --arg name "$name" '.projects[$name]' "$manifest")
        api owner "projects/$project/statistics" 200
        jq -se --slurpfile src "$work/ci/queues/fetches" --arg project "$project" --arg first "$first" \
            -f tools/e8/fetch-window.jq "$work/response" >/dev/null
        api outsider "projects/$project/statistics" 404
    done
    [[ $(date -u +%F) == "$today" ]]
fi
failure=registry
bash tools/e8/forward-registry.sh verify > "$work/registry-proof.json"
failure=identity-after-reads
forward_identity verify
failure=proof
jq -en --slurpfile ci "$work/ci-proof.json" --slurpfile registry "$work/registry-proof.json" \
    --slurpfile links "$work/links.json" --arg digest "$(<"$work/source_sha256")" \
    --arg binary "$(sha256sum < "$FORGE_BIN"|cut -d' ' -f1)" --slurpfile marker "$work/marker.json" \
    --arg oid "$oid" '
    select($ci[0].complete and $ci[0].verified_via_api and $ci[0].indexes_preserved==$ci[0].archives
        and $ci[0].pipelines==22 and $ci[0].archives==22 and $ci[0].jobs==44 and $ci[0].traces==44
        and $ci[0].queues.unique_ids==($ci[0].queues|.ready+.mail_retries_held+.scheduled)
        and $registry[0].complete and $registry[0].packages==102 and $registry[0].manifests==102
        and $registry[0].configs==102 and $registry[0].layers==102) |
    {version:1,source_sha256:$digest,source_schema:"20261112221109",target_sha256:$binary,
     origin:$marker[0].origin,restarted:true,original_isolated:true,
     checks:{git:true,access:true,issues:true,review_versions:true,projects:true,lfs:true,uploads:true,registry:true,
        packages:true,ci:true,queues:true,credentials:true,relations:true},
     links:$links[0],events:$marker[0].events,lfs_oid:$oid,grants:8,ssh_keys:3,protected_branches:4,
     ci:$ci[0],registry:$registry[0],single_checkpoint:$ci[0].single_checkpoint,
     reconciled:true,complete:$ci[0].single_checkpoint}' > "$status"
cat "$status"
