#!/usr/bin/env bash
# Receive an actual issue event on each application's loopback listener.
set -euo pipefail
source tools/e8/exchange.sh
witness=$E7_ROOT/statuses
project=$(<"$E7_ROOT/git/id")
title=$E7_LABEL-delivery
if [[ ${E8_REPLAY:-} == 1 ]]; then
    title+=-b
    # Avoid delivering the second event to both the inherited and the new hook.
    id=$(<"$E7_ROOT/inherited-hook")
    [[ $id =~ ^[1-9][0-9]*$ ]]
    witness= e8_api 204 owner DELETE "$project/hooks/$id"
fi
source tools/e8/receiver.sh
e8_api 201 owner POST "$project/hooks" --json '{"url":"http://127.0.0.1:39623/issue","issues_events":true,"push_events":false}'
id=$(jq -er '.id' "$E7_ROOT/response")
e8_api 201 developer POST "$project/issues" --json "{\"title\":\"$title\"}"
iid=$(jq -er '.iid' "$E7_ROOT/response")
wait "$listener"
tail -n +2 "$E7_ROOT/receipt" | jq -se --arg title "$title" --argjson project "$project" --argjson iid "$iid" \
    'length==1 and .[0].project.id==$project and (.[0].object_attributes |
     .action=="open" and .title==$title and .iid==$iid)'
# The sender commits the event history after the receiver acknowledges the request.
for _ in {1..60}; do
    witness=$E7_ROOT/poll
    e8_api 200 owner GET "$project/hooks/$id/events"
    if jq -e 'length>0' "$E7_ROOT/response" >/dev/null; then break; fi
    sleep 0.25
done
jq -e --argjson iid "$iid" 'length==1 and .[0].response_status=="200" and .[0].request_data.object_attributes.iid==$iid' "$E7_ROOT/response"
e8_record_delivery issue "$project"
tail -1 "$E7_ROOT/poll" >> "$E7_ROOT/statuses"
