#!/usr/bin/env bash
# Read all data through the recovered stack after a real application restart.
source "$(dirname "$0")/env.sh"
source "$(dirname "$0")/slot.sh"
base=$(cd "$(dirname "$0")" && pwd)
[[ $(<"$FBASE/version") == "1-$E7_LABEL" ]]
printf '%s\n' '{"version":1,"complete":false,"reconciled":false}' >"$FBASE/proof.json"
trap 'echo "Reverse verification stopped at line $LINENO" >&2' ERR
bash "$base/checkpoint.sh"
source "$base/../snippet-sequence.sh"
snippet_sequence source_sql | cmp "$FBASE/snippet-sequence.json" -
snippet_sequence target_sql | cmp "$FBASE/snippet-sequence.json" -
source "$base/../project-sequence.sh"
project_sequence target_sql ce | cmp "$FBASE/project-sequence" -
project_sequence target_sql ce saved-view | cmp "$FBASE/saved-view-sequence" -
source "$base/../callouts.sh"
callout_rows ce target_sql | cmp "$FBASE/callouts" -
bash "$base/issues.sh" verify-edit
bash "$base/reviews.sh" verify
bash "$base/estimates.sh" verify
bash "$base/relations.sh"
bash "$base/sequences.sh"
if [[ -s $FBASE/revoked-pat ]]; then
    source "$base/../revoke-record.sh"
    revoked_record ce target_sql forge | cmp "$FBASE/revoked-pat" -
fi
jq -e '.before>0 and .after>0 and .before!=.after and .elapsed_ms>0' "$FBASE/restart.json" >/dev/null
[[ $FBASE/ci-read.json -nt $FBASE/restart.json && $FBASE/pkg-read.json -nt $FBASE/restart.json ]]
# Neither original storage nor either old CE database is available to the target.
docker exec -i "$CE_REVERSE_CONTAINER" bash -seu -- "$e8_original" "$e8_previous" <<'GUARD'
cd "/var/opt/gitlab/$1"
[[ $(stat -c '%a:%u' .) == 700:0 ]]
sha256sum --quiet -c sha256
[[ $(gitlab-psql -XAt -d postgres -c "SELECT count(*) FROM pg_database
   WHERE datname IN ('${2}_gitlab','${2}_registry') AND NOT datallowconn") == 2 ]]
GUARD
if curl -qs --noproxy '*' --max-time 2 http://127.0.0.1:18450/ -o /dev/null; then exit 1; fi
bash "$base/queues.sh" verify > "$FBASE/queues.json"
cd "$FBASE"
for role in owner developer reporter outsider; do
    api "$role" GET user |jq -e --arg r "$role" --slurpfile c creds.json \
      '.id==$c[0][$r].id and .username==$c[0][$r].username and .state=="active"' >/dev/null
done
as_git owner
while read -r uuid id project; do
    api owner GET "projects/$id" |jq -e --arg p "$project" '.path_with_namespace==$p and .visibility=="private"' >/dev/null
    code=$(curl -qsS --noproxy '*' --max-time 30 --header "@$FBASE/outsider.hdr" \
        -o /dev/null -w '%{http_code}' "$CE_REVERSE_URL/api/v4/projects/$id")
    [[ $code == 404 ]]
    git ls-remote --refs "$CE_REVERSE_URL/$project.git" 'refs/heads/*' 'refs/tags/*' |cmp - "$id.refs" >&2
    api_id=$(jq -er --arg u "$uuid" '.projects[$u].api_id' "$MAP")
    api owner GET "projects/$id/members/all?per_page=100" | jq -er --arg id "$api_id" -f "$base/project-grants.jq"
done <projects >observed.unsorted
LC_ALL=C sort observed.unsorted >observed.grants
ui=$(jq -er .id ui.project)
git_id=$(jq -er .id git.project)
reg=$(jq -er .id registry.project)
api owner GET "projects/$ui/issues" | jq -er --arg label "$E7_LABEL" \
    'select(length==2) | .[]|select(.iid==2 and .state=="opened")|.title' >observed.origin
api owner GET "projects/$ui/issues/1/resource_state_events?per_page=100" | jq -e 'length==44' >/dev/null
git -C "mirror-$reg" show main:payload.bin | awk '/^oid sha256:/ {print substr($2,8)}' >source.lfs
api reporter GET "projects/$reg/repository/files/payload.bin/raw?ref=main&lfs=true" >observed.lfs
api owner GET "projects/$git_id$(jq -er .url upload.json)" | cmp - attachment.txt >&2
api owner GET "projects/$git_id/snippets/$(jq -er .id snippet.json)/raw" | cmp - snippet.file >&2
api reporter GET "projects/$git_id/wikis/Guide" |
    jq -e '.slug=="Guide" and .title=="Guide" and .content=="Review steps" and .format=="markdown"' >/dev/null
api developer GET "projects/$git_id/merge_requests/$(jq -er .iid review-map)/notes" | \
    jq -e --slurpfile note review-note-map 'map(select(.system==false))|length==1 and .[0].id==$note[0].target' >/dev/null
pushes=$(source_sql -c 'SELECT count(*) FROM push_events')
[[ $(target_sql -c 'SELECT count(*) FROM push_event_payloads') == "$pushes" ]]
[[ $(target_sql -c 'SELECT count(*) FROM projects') == 4 ]]
[[ $(target_sql -c 'SELECT count(*) FROM issues') == 3 ]]
# Check source timestamps after the real restart, independent of receipt fields.
source_sql -c "SELECT id, to_char(updated_at AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS.US') FROM issues ORDER BY id" >issue-times
target_sql -v issues="$(<issue-map)" <<'SQL' | cmp issue-times -
SELECT m.source, to_char(i.updated_at,'YYYY-MM-DD HH24:MI:SS.US')
FROM json_to_recordset(:'issues'::json) m(source bigint, target bigint, project_id bigint, iid bigint)
JOIN issues i ON i.id=m.target AND i.iid=m.iid AND i.project_id=m.project_id
ORDER BY m.source;
SQL
[[ $(target_sql -c 'SELECT NOT EXISTS (SELECT FROM release_links)') == t ]]
[[ $(target_sql -c 'SELECT NOT EXISTS (SELECT FROM ci_group_variables)
    AND NOT EXISTS (SELECT FROM ci_variables)
    AND NOT EXISTS (SELECT FROM ci_triggers)') == t ]]
[[ $(target_sql -c 'SELECT count(*) FROM p_ci_pipelines') == 22 ]]
[[ $(target_sql -c 'SELECT count(*) FROM p_ci_builds') == 44 ]]
cp queue-events observed.events
bash "$base/compare.sh"
bash "$base/negative.sh"
jq -e '.complete and .packages==102 and .manifests==102 and .configs==102 and .layers==102 and
       .reporter_publish=={generic:403,oci:401} and .outsider_read=={generic:404,oci:401}' pkg-read.json >/dev/null
jq -e '.traces==44 and .archives==22 and .entries==22 and .denied==2' ci-read.json >/dev/null
jq -n --arg hash "$(head -1 source.sha | cut -d' ' -f1)" --arg origin "$(<observed.origin)" \
    --argjson pushes "$pushes" --slurpfile registry pkg-read.json --slurpfile ci ci-read.json --slurpfile queues queues.json --slurpfile restart restart.json \
    '{version:1,source_sha256:$hash,origin:$origin,complete:true,reconciled:true,restarted:true,original_isolated:true,
     checks:{git:true,access:true,issues:true,projects:true,lfs:true,uploads:true,registry:true,packages:true,ci:true,queues:true,
             credentials:true,relations:true},restart_ms:$restart[0].elapsed_ms,
     data:{registry:$registry[0],ci:$ci[0],queues:$queues[0],grants:8,projects:4,issues:3,transitions:44,pushes:$pushes},
     rejected:["foreign-origin","missing-lfs","extra-grant","duplicate-delivery"]}' >proof.new
mv proof.new proof.json
cat proof.json
