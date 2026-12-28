#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
pushes=$(source_sql -c 'SELECT json_agg(e ORDER BY id) FROM push_events e')
schema=$(source_sql -c 'SELECT max(version) FROM _sqlx_migrations WHERE success')
visits=$(visit_table "$schema")
visit=$(source_sql -c "SELECT json_agg(v ORDER BY username, project_id, visited_at) FROM $visits v")
ci=$(source_sql -c "SELECT id FROM projects WHERE name='$E7_LABEL-ci'")
git_id=$(source_sql -c "SELECT id FROM projects WHERE name='$E7_LABEL-git'")
target_sql -v project_map="$(<"$MAP")" -v pushes="$pushes" -v visit="$visit" \
    -v ci="$(project_id "$ci")" -v git_id="$(project_id "$git_id")" -v owner="$(<owner.id)" < "$base/activity.sql" |
    jq -ce --argjson count "$(jq length <<<"$pushes")" 'select(length==$count and
      (unique_by(.source)|length)==$count and (unique_by(.target)|length)==$count)' >push.map
review=$(jq -er .project_id review-map)
expected=$(source_sql -c "SELECT json_build_object('head_commit_sha',head_commit_sha,'base_commit_sha',base_commit_sha,
    'start_commit_sha',start_commit_sha) FROM review_diff_versions")
versions="projects/$review/merge_requests/$(jq -er .iid review-map)/versions"
# CE collects the first version asynchronously. A 200 with [] can precede
# the row. Retry only that case or a single version in CE's initial state.
for _ in {1..30}; do
    observed=$(api developer GET "$versions")
    if ! jq -e '.==[] or (type=="array" and length==1 and .[0].state=="empty")' \
            <<<"$observed" >/dev/null; then break; fi
    sleep 1
done
jq -e --argjson row "$expected" 'type=="array" and length==1 and .[0].state=="collected" and
    (.[0]|{head_commit_sha,base_commit_sha,start_commit_sha})==$row' <<<"$observed" >/dev/null
