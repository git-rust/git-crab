#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
verify_edit() {
    if [[ $(<issue-edit) == null ]]; then return; fi
    target_sql -v project="$(jq -er .id ui.project)" -v iid="$(jq -er .iid issue-edit)" \
        -v title="$E7_LABEL-forge" <"$base/../issue-edit.sql" |
        jq -es --slurpfile e issue-edit --slurpfile map issue-map --slurpfile owner owner.id '
            length==1 and .[0].user_id==$owner[0] and
            .[0].issue==($map[0][]|select(.source==$e[0].issue).target) and
            (.[0]|del(.user_id,.issue,.project))==($e[0]|del(.issue))' >/dev/null
}
if [[ ${1:-} == verify-edit ]]; then verify_edit; exit; fi
# A completed import must still match before a retry restores timestamps.
if [[ -f relations.json ]]; then verify_edit; fi
source_sql -c "SELECT json_build_object('id',i.id,'iid',i.iid,'uuid',i.project_id,'author',i.author,
    'title',i.title,'description',CASE WHEN i.description_is_null THEN NULL ELSE i.description END,
    'created_at',i.created_at,'updated_at',i.updated_at,'last_iid',c.last_iid,'version',i.state_version,
    'subscribed',(SELECT subscribed FROM thread_subscriptions WHERE username=i.author AND project_id=i.project_id AND issue_iid=i.iid))
    FROM issues i JOIN issue_counters c ON c.project_id=i.project_id
    WHERE NOT i.is_closed AND NOT i.confidential AND i.milestone_id IS NULL
        AND isfinite(i.created_at) AND isfinite(i.updated_at) ORDER BY i.id" > issues
[[ $(source_sql -c 'SELECT count(*) FROM issues') == 3 && $(wc -l <issues) == 3 ]]
jq -se --arg label "$E7_LABEL" 'map(select(.title==($label+"-forge")))|length==1' issues >/dev/null
: > estimate-created
while IFS= read -r source; do
    project=$(project_id "$(jq -er .uuid <<<"$source")")
    role=$(role_of "$(jq -er .author <<<"$source")")
    iid=$(jq -er .iid <<<"$source")
    file="$project.$iid.issue"
    if ! api owner GET "projects/$project/issues" |jq -e --argjson iid "$iid" 'any(.[];.iid==$iid)' >/dev/null; then
        jq --slurpfile edit issue-edit '
            if .id==$edit[0].issue then .title=$edit[0].old_title else . end |
            {title,description,iid}' <<<"$source" |api "$role" POST "projects/$project/issues" --json @- |
            jq -ce '{kind:"issues",target:.id,project_id,iid}' >> estimate-created
    fi
    # Let CE produce its own note and metadata. Resume after an interrupted
    # creation, but never replay the PUT when the final title already exists.
    if jq -e --slurpfile edit issue-edit '.id==$edit[0].issue' <<<"$source" >/dev/null; then
        current=$(api "$role" GET "projects/$project/issues/$iid")
        jq -e --slurpfile e issue-edit '.author.username==$e[0].author and
            (.title==$e[0].old_title or .title==$e[0].new_title)' <<<"$current" >/dev/null
        if jq -e --slurpfile e issue-edit '.title==$e[0].old_title' <<<"$current" >/dev/null; then
            jq '{title:.new_title}' issue-edit | api "$role" PUT "projects/$project/issues/$iid" --json @- >/dev/null
        fi
    fi
    if jq -e '.subscribed==false' <<<"$source" >/dev/null; then
        if api "$role" GET "projects/$project/issues/$iid" | jq -e '.subscribed' >/dev/null; then
            api "$role" POST "projects/$project/issues/$iid/unsubscribe" >/dev/null
        fi
    fi
    api "$role" GET "projects/$project/issues/$iid" | jq -ce --argjson row "$source" \
      'select(.iid==$row.iid and .title==$row.title and .state=="opened" and .author.username==$row.author
          and .imported==false and .imported_from=="none"
          and (.description//"")==($row.description//"") and ($row.subscribed==null or .subscribed==$row.subscribed))
        | {source:$row.id,target:.id,iid,project_id,created_at:$row.created_at,updated_at:$row.updated_at,last_iid:$row.last_iid}' > "$file"
done < issues
jq -s . ./*.issue > issue-map
events=$(source_sql -c 'SELECT json_agg(json_build_object(
    $$issue_id$$,issue_id,$$author$$,author,$$state$$,state,$$created_at$$,created_at) ORDER BY id)
    FROM issue_state_events')
[[ $(jq length <<<"$events") == 44 ]]
mapped=$(<issue-map)
if [[ -f relations.json ]]; then
    # Require the original mapping. A completed recovery must never reset a local edit.
    mapped=$(jq -ce --slurpfile current issue-map '
        select(.issues==$current[0]) | .issues | map(.retry=true)' relations.json)
fi
target_sql -v issues="$mapped" -v events="$events" -v edit="$(<issue-edit)" < "$base/events.sql"
verify_edit
ui=$(jq -er .id ui.project)
api owner GET "projects/$ui/issues/1/resource_state_events?per_page=100" |
    jq -e --argjson source "$events" 'sort_by(.id)| map([.state,.user.username])==($source|map([.state,.author]))' >/dev/null
