#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
source "$(dirname "$0")/slot.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
[[ $# == 1 && ( $1 == import || $1 == verify ) ]]
schema=$(source_sql -c 'SELECT max(version) FROM _sqlx_migrations WHERE success')
[[ $schema =~ ^[0-9]+$ ]]
if (( schema < 321 )); then exit 0; fi
[[ $(<version) == "1-$E7_LABEL" && -s fetches.source && -s relations.json ]]
[[ $(docker port "$CE_REVERSE_CONTAINER" 8080/tcp) == "${CE_REVERSE_URL#http://}" ]]
docker exec "$CE_REVERSE_CONTAINER" test -s "/var/opt/gitlab/$e8_original/db.oid"
[[ $(target_sql -c "SELECT count(*) FROM pg_database WHERE datname IN
    ('${e8_previous}_gitlab','${e8_previous}_registry') AND NOT datallowconn") == 2 ]]

initial=false
if [[ $1 == import && ! -e fetches.receipt ]]; then initial=true; fi
if [[ $1 == verify ]]; then
    # The API window omits older rows. Compare each visible day, then verify
    # all dates and the original Rails IDs from SQL after the Git probes.
    today=$(date -u +%F)
    first=$(date -u -d "$today -29 days" +%F)
    [[ $(wc -l <projects) == 4 ]]
    while read -r -u 3 uuid id path; do
        [[ $id =~ ^[1-9][0-9]*$ && -n $path ]]
        api owner GET "projects/$id/statistics" | jq -se --slurpfile src fetches.source \
            --arg uuid "$uuid" --arg first "$first" '
            ([$src[0].counts[] | select(.project_id==$uuid and .day >= $first)
                | {date:.day,count:.fetches}] | sort_by(.date) | reverse) as $days |
            length==1 and .[0].fetches=={days:$days,total:([$days[].count]|add//0)}' >/dev/null
        code=$(curl -qsS --noproxy '*' --max-time 30 --header "@$FBASE/outsider.hdr" \
            -o /dev/null -w '%{http_code}' "$CE_REVERSE_URL/api/v4/projects/$id/statistics")
        [[ $code == 404 ]]
    done 3<projects
    [[ $(date -u +%F) == "$today" ]]
fi

# CE can queue HTTP fetch increments for ten minutes. Do not lose or flush
# pending work, including a failed worker's separate :flushed amount.
docker exec -i "$CE_REVERSE_CONTAINER" bash -seu <<'GUARD'
set -o pipefail
[[ $(date +%z) == +0000 ]]
redis() { gitlab-redis-cli -e --raw "$@"; }
[[ $(redis ping) == PONG ]]
keys=$(redis --scan --pattern '*:counters:ProjectDailyStatistic:*:fetch_count*')
[[ -z $keys ]] || { echo 'Pending CE daily fetch counters' >&2; exit 1; }
queues=$(redis smembers queues)
workers=$(redis smembers processes)
{
    for key in schedule retry dead; do redis zrange "$key" 0 -1; done
    for queue in $queues; do redis lrange "queue:$queue" 0 -1; done
    for worker in $workers; do redis hvals "$worker:work"; done
} | awk '/ProjectDailyStatistic/ && /FlushCounterIncrementsWorker/ {pending=1}
         END {if (pending) {print "Pending CE daily fetch job" > "/dev/stderr"; exit 1}}'
GUARD
target_sql -v snapshot="$(<fetches.source)" -v relations="$(<relations.json)" -v initial="$initial" \
    <"$base/fetches.sql" >fetches.observed
if [[ $initial == true ]]; then
    mv fetches.observed fetches.receipt
else
    cmp fetches.observed fetches.receipt >&2
fi
