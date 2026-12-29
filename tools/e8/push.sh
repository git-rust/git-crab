#!/usr/bin/env bash
# The same authenticated push must reach both the hook and the official Runner.
set -euo pipefail
source tools/e8/exchange.sh
project=$1 head=$2 path=$3
dir=$E7_ROOT/ci
witness=$dir/push-statuses
: > "$witness"
branch=e8-proof-a repo=repo
if [[ ${E8_REPLAY:-0} == 1 ]]; then branch=e8-proof-b repo=history; fi
response=$E7_ROOT/response
source tools/e8/receiver.sh
e8_api 201 owner POST "$project/hooks" --json '{"url":"http://127.0.0.1:39623/issue","issues_events":false,"push_events":true}'
hook=$(jq -er 'select(.push_events and (.issues_events|not)) | .id' "$response")
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader \
    GIT_CONFIG_VALUE_0="Authorization: Basic $(jq -er '.owner | [.username,.token] | join(":") | @base64' "$E7_CREDS")" \
    timeout 90 git -C "$dir/$repo" push -q "$E7_BASE/$path.git" "$head:refs/heads/$branch"
wait "$listener"
tail -n +2 "$E7_ROOT/receipt" | jq -se --arg ref "refs/heads/$branch" --arg sha "$head" --argjson project "$project" \
    'length==1 and (.[0] | .object_kind=="push" and .ref==$ref and .after==$sha and
        .before==("0"*40) and .project.id==$project)' >/dev/null
# The application commits the response asynchronously. Keep only the terminal poll.
for _ in {1..100}; do
    witness=$dir/push-events e8_api 200 owner GET "$project/hooks/$hook/events"
    if jq -e 'length>0' "$response" >/dev/null; then break; fi
    sleep 0.25
done
jq -e --arg ref "refs/heads/$branch" --arg sha "$head" --argjson project "$project" \
    'length==1 and .[0].response_status=="200" and (.[0].request_data |
     .object_kind=="push" and .ref==$ref and .after==$sha and .project.id==$project)' "$response" >/dev/null
e8_record_delivery push "$project"
tail -1 "$dir/push-events" >> "$witness"
e8_api 204 owner DELETE "$project/hooks/$hook"
for _ in {1..120}; do
    witness= e8_api 200 owner GET "$project/pipelines?ref=$branch&per_page=100"
    if jq -e --arg ref "$branch" 'any(.[]; .ref==$ref)' "$response" >/dev/null; then break; fi
    sleep 0.25
done
jq -ce --arg ref "$branch" --arg sha "$head" \
    'map(select(.ref==$ref)) | select(length==1) | .[0] | select(.sha==$sha and .source=="push")' "$response"
