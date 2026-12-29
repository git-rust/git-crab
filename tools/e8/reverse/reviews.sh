#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
mode=${1:-import}
[[ $# -le 1 && ( $mode == import || $mode == verify ) ]]
# Estimates bind only the MR. Later receipts also require the note mapping.
if [[ ( -e estimate-receipt.json && ! -s review-map ) ||
      ( ( -e review-note-map || -e queue-receipt || -e relations.json ) &&
        ( ! -s review-map || ! -s review-note-map ) ) ]]; then
    echo 'Missing merge request or note mapping during recovery' >&2
    exit 1
fi
review_count=$(source_sql -c 'SELECT count(*) FROM reviews')
comment_count=$(source_sql -c 'SELECT count(*) FROM review_comments')
[[ $review_count == 1 && $comment_count == 1 ]]
review=$(source_sql -c "SELECT json_build_object('uuid',r.project_id,'author',r.author,'id',r.id,'iid',r.iid,
    'source_branch',r.source_branch,'target_branch',r.target_branch,'title',r.title,'description',
    CASE WHEN (to_jsonb(r)->>'description_is_null')::boolean THEN NULL ELSE r.description END,
    'remove_source_branch',r.remove_source_branch,'squash',r.squash,
    'note',n.body,'by',n.author,'note_id',n.id) FROM reviews r JOIN review_comments n ON r.id=n.review_id
    WHERE n.position IS NULL AND r.milestone_id IS NULL")
pid=$(project_id "$(jq -er .uuid <<<"$review")")
iid=$(jq -er .iid <<<"$review")
role=$(role_of "$(jq -er .author <<<"$review")")
path=projects/$pid/merge_requests
if [[ $mode == import && ! -e review-map ]]; then
    # Keep the request status even when a failed transfer prints an empty array.
    count=$(api "$role" GET "$path" | jq -se 'select(length==1) | .[0] | arrays | length')
    if [[ $count == 0 ]]; then
        jq '{title,description,source_branch,target_branch,remove_source_branch,squash}
            | if .description==null then del(.description) else . end' <<<"$review" |api "$role" POST "$path" --json @- |
            jq -ce '{kind:"merge_requests",target:.id,project_id,iid}' >> estimate-created
    fi
fi
# These checkpoints store MR descriptions as text and POST sends even an empty string.
mapping=$(api "$role" GET "$path/$iid" | jq -cse --argjson r "$review" --argjson pid "$pid" \
    'select(length==1) | .[0] |
     select(.project_id==$pid and .iid==$r.iid and (.id|type)=="number" and .id>0 and
      .author.username==$r.author and .state=="opened" and .title==$r.title and
      .force_remove_source_branch==$r.remove_source_branch and .squash==$r.squash and
      .source_branch==$r.source_branch and .target_branch==$r.target_branch and
      has("description") and ($r | has("description")) and
      ($r.description==null or ($r.description|type)=="string") and .description==$r.description)
      | {iid,target:.id,source:$r.id,project_id}')
# Check against the original ID before estimates or notes can change. A
# failed comparison must leave the original receipt available for diagnosis.
if [[ $mode == verify || -e review-map ]]; then
    cmp review-map - <<<"$mapping" >&2
else
    printf '%s\n' "$mapping" > review-map.new
    mv review-map.new review-map
fi
# The restart proof reads the note as Developer on the recovered Git project.
if [[ $mode == verify ]]; then
    git_id=$(jq -ser 'select(length==1) | .[0].id' git.project)
    [[ $git_id == "$pid" ]]
    role=developer
fi
notes=$path/$iid/notes
ordinary_notes() {
    api "$role" GET "$notes" | jq -cse '
        select(length==1) | .[0] | arrays
        | select(all(.[]; type=="object" and (.system|type)=="boolean"))
        | map(select(.system==false))'
}
if [[ $mode == import ]]; then
    bash "$base/estimates.sh" import
    if [[ ! -e review-note-map ]]; then
        count=$(ordinary_notes | jq -e length)
        if [[ $count == 0 ]]; then
            by=$(role_of "$(jq -er .by <<<"$review")")
            jq '{body:.note}' <<<"$review" | api "$by" POST "$notes" --json @- >/dev/null
        fi
    fi
fi
# A retry or restart must find the original note under the same merge request.
note=$(ordinary_notes | jq -ce --argjson r "$review" --argjson mr "$mapping" '
    select(length==1) | .[0]
    | select(.type==null and .internal==false and
        .author.username==$r.by and .body==$r.note and .project_id==$mr.project_id and
        .noteable_type=="MergeRequest" and .noteable_id==$mr.target and .noteable_iid==$mr.iid and
        (.id|type)=="number" and .id>0 and (.id|floor)==.id)
    | {source:$r.note_id,target:.id}')
if [[ $mode == verify || -e review-note-map ]]; then
    cmp review-note-map - <<<"$note" >&2
else
    printf '%s\n' "$note" > review-note-map.new
    mv review-note-map.new review-note-map
fi
