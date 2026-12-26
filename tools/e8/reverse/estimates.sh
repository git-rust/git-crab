#!/usr/bin/env bash
# Version 1 accepts exactly three issues, one local MR and no timelogs.
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
[[ $# == 1 && ( $1 == import || $1 == verify ) ]]
expected=$(source_sql -c "SELECT json_agg(x) FROM (
    SELECT 'issues' AS kind,id::text AS original,project_id AS project,iid,time_estimate AS seconds FROM issues
    UNION ALL SELECT 'merge_requests',id::text,project_id,iid,time_estimate FROM reviews
) x WHERE NOT EXISTS (SELECT FROM timelogs)")
mapped=$(jq -ce --slurpfile projects "$MAP" --slurpfile issues issue-map --slurpfile review review-map '
    def positive: type=="number" and floor==. and .>0 and .<=9007199254740991;
    select(length==4 and ($issues|length)==1 and ($issues[0]|length)==3 and ($review|length)==1)
    | [.[] as $r
       | (if $r.kind=="issues" then $issues[0][] else $review[0] end)
       | select((.source|tostring)==$r.original and .iid==$r.iid and .project_id==$projects[0].projects[$r.project].id)
       | {kind:$r.kind,source:$r.original,target,project_id,iid,seconds:$r.seconds}]
    | sort_by(.kind,.target)
    | select(length==4 and (map(select(.kind=="issues"))|length)==3
        and (map(select(.kind=="merge_requests"))|length)==1
        and (unique_by(.kind,.target)|length)==4 and (unique_by(.kind,.source)|length)==4
        and (unique_by(.kind,.project_id,.iid)|length)==4
        and all(.[]; (.project_id|positive) and (.iid|positive) and (.target|positive) and
           (.seconds|type)=="number" and (.seconds|floor)==.seconds and .seconds>=0 and .seconds<=2147483647))' <<<"$expected")
if [[ -f relations.json ]]; then
    jq -se --slurpfile current issue-map --slurpfile review review-map '
        length==1 and .[0].issues==$current[0] and .[0].review==$review[0]' relations.json >/dev/null
fi
retry=true
if [[ -e estimate-receipt.json ]]; then
    jq -se --argjson m "$mapped" 'length==1 and .[0]==$m' estimate-receipt.json >/dev/null
elif [[ ! -f relations.json ]]; then
    # Only IDs returned by all four successful creates in this run may be initialised.
    [[ $1 == import && ! -e review-note-map ]]
    jq -se --argjson m "$mapped" 'sort_by(.kind,.target)==($m|map(del(.source,.seconds)))' estimate-created >/dev/null
    # Record intent before writing. A crash can only resume by checking exact values.
    printf '%s\n' "$mapped" > estimate-receipt.new
    mv estimate-receipt.new estimate-receipt.json
    retry=false
fi
if [[ $1 == import ]]; then
    target_sql -v mapped="$mapped" -v retry="$retry" < "$base/estimates.sql"
fi
jq -r '.[]|[.kind,.project_id,.iid,.seconds]|@tsv' <<<"$mapped" |
while read -r kind project iid seconds; do
    api owner GET "projects/$project/$kind/$iid/time_stats" |
        jq -se --argjson seconds "$seconds" 'length==1 and .[0].time_estimate==$seconds and .[0].total_time_spent==0' >/dev/null
done
