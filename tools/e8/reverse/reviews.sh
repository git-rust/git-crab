#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
mode=${1:-import}
[[ $# -le 1 && ( $mode == import || $mode == verify ) ]]
review_count=$(source_sql -c 'SELECT count(*) FROM reviews')
comment_count=$(source_sql -c 'SELECT count(*) FROM review_comments')
[[ $review_count == 1 && $comment_count == 1 ]]
review=$(source_sql -c "SELECT json_build_object('uuid',r.project_id,'author',r.author,'id',r.id,'iid',r.iid,
    'source_branch',r.source_branch,'target_branch',r.target_branch,'title',r.title,'description',r.description,
    'remove_source_branch',r.remove_source_branch,'squash',r.squash,
    'note',n.body,'by',n.author,'note_id',n.id) FROM reviews r JOIN review_comments n ON r.id=n.review_id
    WHERE n.position IS NULL AND r.milestone_id IS NULL")
pid=$(project_id "$(jq -er .uuid <<<"$review")")
iid=$(jq -er .iid <<<"$review")
role=$(role_of "$(jq -er .author <<<"$review")")
path=projects/$pid/merge_requests
if [[ $mode == import && ! -e review-map && $(api "$role" GET "$path" |jq length) == 0 ]]; then
    jq '{title,description,source_branch,target_branch,remove_source_branch,squash}' <<<"$review" |api "$role" POST "$path" --json @- |
        jq -ce '{kind:"merge_requests",target:.id,project_id,iid}' >> estimate-created
fi
# These checkpoints store MR descriptions as text and POST sends even an empty string.
mapping=$(api "$role" GET "$path/$iid" | jq -cse --argjson r "$review" --argjson pid "$pid" \
    'select(length==1) | .[0] |
     select(.project_id==$pid and .iid==$r.iid and (.id|type)=="number" and .id>0 and
      .author.username==$r.author and .state=="opened" and .title==$r.title and
      .force_remove_source_branch==$r.remove_source_branch and .squash==$r.squash and
      .source_branch==$r.source_branch and .target_branch==$r.target_branch and
      ($r.description|type)=="string" and .description==$r.description)
      | {iid,target:.id,source:$r.id,project_id}')
# Check against the original ID before estimates or notes can change. A
# failed comparison must leave the original receipt available for diagnosis.
if [[ $mode == verify || -e review-map ]]; then
    cmp review-map - <<<"$mapping" >&2
else
    printf '%s\n' "$mapping" > review-map.new
    mv review-map.new review-map
fi
if [[ $mode == verify ]]; then exit 0; fi
bash "$base/estimates.sh" import
by=$(role_of "$(jq -er .by <<<"$review")")
notes=$path/$iid/notes
if [[ $(api "$role" GET "$notes" | jq 'map(select(.system==false))|length') == 0 ]]; then
    jq '{body:.note}' <<<"$review" |api "$by" POST "$notes" --json @- >/dev/null
fi
api "$role" GET "$notes" | jq -ce --argjson r "$review" \
    'map(select(.system==false)) | select(length==1)|.[0]|select(.author.username==$r.by and .body==$r.note)
    | {source:$r.note_id,target:.id}' > review-note-map
