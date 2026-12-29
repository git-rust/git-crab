# shellcheck shell=bash
# The fenced CE copy can hold an unflushed Redis increment. Apply it once
# only when the matching Sidekiq job and persisted statistic are unambiguous.
capture_ce_fetches() {
    local dir=$1 key amount buffers owner projects
    read_redis --scan --pattern '*:counters:ProjectDailyStatistic:*' | LC_ALL=C sort -u >"$dir/fetch.keys" || return 1
    read_redis zrange dead 0 -1 | awk '/ProjectDailyStatistic/ && /FlushCounterIncrementsWorker/ {bad=1}
        END {if (bad) {print "Failed CE daily fetch job" > "/dev/stderr"; exit 1}}' || return 1
    : >"$dir/fetch.buffers"
    while IFS= read -r key; do
        [[ $key =~ ^project:\{([1-9][0-9]*)\}:counters:ProjectDailyStatistic:([1-9][0-9]*):fetch_count$ ]] || {
            echo 'Unsupported CE daily fetch buffer or interrupted flush' >&2
            return 1
        }
        local project=${BASH_REMATCH[1]} statistic=${BASH_REMATCH[2]}
        amount=$(read_redis get "$key") || return 1
        [[ $amount =~ ^[1-9][0-9]*$ ]] || return 1
        printf '{"project_id":"%s","id":"%s","amount":"%s"}\n' "$project" "$statistic" "$amount" >>"$dir/fetch.buffers"
    done < "$dir/fetch.keys"
    buffers=$(jq -ces --slurpfile queue "$dir/schedule" '
        [$queue[].job | select(.class=="FlushCounterIncrementsWorker" and .args[0]=="ProjectDailyStatistic")
          | .args | if length==3 and .[2]=="fetch_count" and
              (.[1]|type=="number" and .>0 and .<=9007199254740991 and .==floor)
            then .[1]|tostring else error("invalid fetch worker") end] as $pending |
        select((map(.id)|sort)==($pending|sort) and ($pending|unique|length)==length)' "$dir/fetch.buffers") || {
        echo 'CE daily fetch buffers and scheduled jobs differ' >&2
        return 1
    }
    owner=$(jq -er .owner.username "$E7_CE_CREDS") || return 1
    projects=$(jq -cer .projects "$E8_MANIFEST") || return 1
    psql -XqAt -v ON_ERROR_STOP=1 "$E8_SOURCE" -v buffers="$buffers" -v owner="$owner" \
        -v projects="$projects" -v label="$E7_LABEL" > "$dir/fetches" <<'SQL' || return 1
BEGIN READ ONLY;
WITH scoped AS (
    SELECT p.id FROM projects p
    JOIN jsonb_each_text(:'projects'::jsonb) m ON p.id=m.value::bigint AND p.path=:'label'||'-'||m.key
    JOIN namespaces parent ON parent.id=p.namespace_id AND parent.type='User'
        AND parent.owner_id=p.creator_id AND parent.path=:'owner'
    JOIN namespaces child ON child.id=p.project_namespace_id AND child.type='Project'
        AND child.parent_id=parent.id AND child.path=p.path
    JOIN routes r ON r.source_id=p.id AND r.source_type='Project' AND r.namespace_id=child.id
        AND r.path=parent.path||'/'||p.path
), pending AS (
    SELECT * FROM jsonb_to_recordset(:'buffers'::jsonb) b(id bigint, project_id bigint, amount bigint)
), totals AS (
    SELECT f.id,f.project_id,f.date AS day,f.fetch_count AS persisted,b.amount,
           f.fetch_count::bigint+coalesce(b.amount,0) AS fetches
    FROM project_daily_statistics f FULL JOIN pending b USING(id,project_id)
)
SELECT jsonb_build_object('owner',:'owner','counts',coalesce(jsonb_agg(t ORDER BY project_id,day),'[]'::jsonb))
FROM totals t
HAVING (SELECT count(*) FROM scoped)=4 AND (SELECT count(DISTINCT id) FROM scoped)=4
   AND count(*)=count(DISTINCT id)
   AND count(*)=count(*) FILTER(WHERE id>0 AND project_id IN (SELECT id FROM scoped)
          AND persisted>=0 AND fetches BETWEEN 1 AND 2147483647
          AND isfinite(day) AND day<=(now() AT TIME ZONE 'UTC')::date);
COMMIT;
SQL
    [[ -s $dir/fetches ]] || { echo 'Invalid or unmatched CE daily statistic' >&2; return 1; }
}

replay_ce_fetches() {
    local initial=$1 dir=${work:?}/ci/queues schema projects
    schema=$(target_db -c 'SELECT max(version) FROM _sqlx_migrations WHERE success') || return 1
    [[ $schema =~ ^[0-9]+$ ]] || return 1
    if (( schema < 321 )); then
        [[ ! -e $dir/fetches ]] && return 0
        return 1
    fi
    [[ -s $dir/fetches ]] || return 1
    projects=$(jq -cer .projects "${manifest:?}") || return 1
    target_db -v initial="$initial" -v counts="$(<"$dir/fetches")" -v label="$E7_LABEL" \
        -v projects="$projects" < tools/e8/forward-fetches.sql
}
