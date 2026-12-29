#!/usr/bin/env bash
# Import the synthetic E7 project's terminal CI history into an isolated native target.
set -euo pipefail
umask 077
ci=${E8_OUTPUT:?}/ci
db() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }

stage() {
    local project=$1 owner
    local work=$2
    psql -XqAt -v ON_ERROR_STOP=1 "$E8_SOURCE" -v project_id="$project" \
        < scripts/export-project-ci-history.sql > "$work/pipelines"
    cmp "$work/pipelines" "$E8_CHECKPOINT/ce/pipelines" >&2
    # Stuck-build maintenance is instance-wide. Reject an unexported build
    # even if all 22 pipelines in the selected project finished successfully.
    [[ $(psql -XqAt -v ON_ERROR_STOP=1 "$E8_SOURCE" -v project="$project" <<'SQL'
SELECT count(*)=44 AND count(*) FILTER (WHERE project_id=:'project' AND status='success')=44
   AND (SELECT count(*)=22 AND count(*) FILTER (
        WHERE project_id=:'project' AND status='success' AND NOT tag AND
          ((source=5 AND ref='main') OR (source=1 AND iid=2 AND ref='e8-proof-a')))=22
        FROM p_ci_pipelines)
FROM p_ci_builds;
SQL
    ) == t ]]
    "${E8_CI_EXE:?build --example e8_ci}" "$E8_CHECKPOINT" "$E8_MANIFEST" "$work" > "$work/manifest"
    if [[ -f $E8_CHECKPOINT/ce/artifact-locks.json ]]; then
        cp "$E8_CHECKPOINT/ce/artifact-locks.json" "$work/files/"
    fi
    bash tools/e8/forward-queues.sh "$work/queues" > "$work/queue.json"
    [[ $(jq .unarchived "$work/queue.json") == "$(jq .unarchived "$work/manifest")" ]]
    owner=$(jq -er .owner.username "$E7_CE_CREDS")
    local import=("$FORGE_BIN" import-ci-history --owner "$owner" --name "$E7_LABEL-ci"
        --source-instance "$E7_LABEL" --source-project "$project" --preserve-source-ids
        --source "$work/import.ndjson" --files "$work/files")
    "${import[@]}" --preflight > "$work/preflight"
    jq -e --slurpfile m "$work/manifest" '
      .passed and ((.counts.unarchived_traces // 0)==$m[0].unarchived)' "$work/preflight" >/dev/null
    "${import[@]}" > "$work/first"
    "${import[@]}" > "$work/retry"
    jq -e --slurpfile m "$work/manifest" '
      .skipped_junit==0 and .skipped_metadata==$m[0].pipelines and
      (.pipelines|length)==$m[0].pipelines and
      all(.pipelines[]; .source_id==.target_id and .action=="matched" and
          (.jobs|length)==2 and all(.jobs|to_entries[]; (.key|tonumber)==.value))' "$work/retry" >/dev/null

    # Preserve CE's verified index in private recovery storage. Forge serves the ZIP itself.
    mkdir "$work/metadata"
    while read -r id; do
        mv "$work/files/$id.bin" "$work/metadata/$id.gz"
    done < <(jq -r '.jobs[].metadata.id // empty' "$work/manifest")
    (cd "$work"
     sha256sum manifest pipelines import.ndjson metadata/* queues/* queue.json > SHA256SUMS
     if [[ -f files/artifact-locks.json ]]; then sha256sum files/artifact-locks.json >> SHA256SUMS; fi)
}

verify_rows() {
    local work=$1 project=$2
    (cd "$work" && sha256sum --quiet -c SHA256SUMS)
    [[ $(grep -Exc '^[0-9a-f]{64}  pipelines$' "$work/SHA256SUMS") == 1 ]]
    db -v project="$project" -v label="$E7_LABEL" <<'SQL' > "$work/target"
-- A successful subset would hide runnable work on the restored instance.
WITH imported AS (
    SELECT p.id,p.iid,p.sha,p.before_sha,p.branch AS ref,p.tag,p.protected_ref AS protected,
        CASE p.source WHEN 'api' THEN 5 WHEN 'push' THEN 1 END AS source,
        r.api_id AS project_id,u.source_user AS user_id,m.source_partition AS partition_id,m.job_ids
    FROM ci_pipelines p JOIN projects r ON r.id=p.project_id AND r.api_id=:'project'
    JOIN gitlab_ci_pipeline_imports m ON m.source_instance=:'label' AND m.source_project=r.api_id
        AND m.pipeline_id=p.id AND m.source_id=p.id
    JOIN gitlab_account_imports u ON u.source_instance=m.source_instance AND u.username=p.actor
    WHERE p.imported_history AND p.status='success' AND NOT p.tag AND p.source IN ('api','push')
      AND (SELECT count(*) FROM jsonb_object_keys(m.job_ids))=2
)
SELECT json_build_object(
    'pipelines',(SELECT jsonb_agg(to_jsonb(p)-'job_ids' ORDER BY id) FROM imported p),
    'jobs',json_agg(json_strip_nulls(json_build_object(
        'pipeline',p.id,'iid',p.iid,'sha',p.sha,'id',j.id,'name',j.name,
        'trace',encode(sha256(j.trace),'hex'),'archive',encode(sha256(a.data),'hex')
    )) ORDER BY j.id))
FROM imported p JOIN ci_jobs j ON j.pipeline_id=p.id AND p.job_ids->j.id::text=to_jsonb(j.id)
LEFT JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='archive'
WHERE j.status='success'
HAVING count(*)=44 AND count(a.job_id)=22 AND (SELECT count(*) FROM imported)=22
    AND (SELECT count(*) FROM ci_pipelines)=22 AND (SELECT count(*) FROM ci_jobs)=44
    AND (SELECT count(*) FROM ci_job_artifacts)=22 AND (SELECT count(*) FROM gitlab_ci_pipeline_imports)=22
    AND (SELECT count(*) FROM ci_pipeline_counters)=1
    AND EXISTS (SELECT FROM ci_pipeline_counters c JOIN projects r ON r.id=c.project_id
        WHERE r.api_id=:'project' AND c.last_iid=(SELECT max(iid) FROM imported));
SQL
    jq -e --slurpfile actual "$work/target" --slurpfile source "$work/pipelines" \
        '.project>0 and .pipelines==22 and ($actual|length)==1 and
         ($source|map({id,iid,sha,before_sha,ref,tag,protected,source,project_id,user_id,partition_id})|sort_by(.id))
             ==$actual[0].pipelines and
         (.jobs|map(del(.metadata,.pending))|sort_by(.id))==$actual[0].jobs' "$work/manifest" >/dev/null || {
        echo 'Restored E8 CI inventory differs from the frozen source.' >&2
        return 1
    }
}

verify_api() {
    local path="$E8_URL/api/v4/projects/$1/jobs" job trace archive
    [[ $E8_URL =~ ^http://127\.0\.0\.1:[0-9]+$ ]]
    jq -er '"PRIVATE-TOKEN: " + .owner.token' "$E8_OUTPUT/credentials.json" > "$ci/header"
    trap 'rm -f "$ci/header"' EXIT
    local get=(curl -qfsS --noproxy '*' --max-time 10 -H "@$ci/header")
    while read -r job trace archive; do
        [[ $("${get[@]}" "$path/$job/trace" | sha256sum) == "$trace  -" ]]
        if [[ $archive != - ]]; then
            [[ $("${get[@]}" "$path/$job/artifacts" | sha256sum) == "$archive  -" ]]
        fi
    done < <(jq -r '.jobs[] | [.id,.trace,(.archive // "-")] | @tsv' "$ci/manifest")
    local denied
    denied=$(jq -er '"PRIVATE-TOKEN: " + .outsider.token' "$E8_OUTPUT/credentials.json" |
        curl -qsS --noproxy '*' --max-time 10 -H @- -o /dev/null -w '%{http_code}' "$path/$(jq '.jobs[0].id' "$ci/manifest")/artifacts")
    [[ $denied == 404 ]]
}

case ${1:-} in
    import)
        project=$(jq -er '.projects.ci | tonumber' "$E8_MANIFEST")
        [[ $project =~ ^[1-9][0-9]*$ ]]
        work=$(mktemp -d "$E8_OUTPUT/.ci.XXXXXXXX")
        stage "$project" "$work"
        verify_rows "$work" "$project"
        if [[ -d $ci ]]; then
            cmp "$ci/SHA256SUMS" "$work/SHA256SUMS" >&2
            (cd "$ci" && sha256sum --quiet -c SHA256SUMS)
        else
            mv "$work" "$ci"
        fi
        ;;
    verify)
        project=$(jq -er .project "$ci/manifest")
        verify_rows "$ci" "$project"
        verify_api "$project"
        ;;
    *) exit 2 ;;
esac
jq --arg mode "$1" --slurpfile queue "$ci/queue.json" '
    {complete:true,verified_via_api:($mode=="verify"),pipelines,jobs:(.jobs|length),
     archives:([.jobs[]|select(.archive)]|length),indexes_preserved:([.jobs[]|select(.metadata)]|length),
     traces:(.jobs|length),unarchived,supplemented,single_checkpoint:(.supplemented==0),
     queues:$queue[0]}' "$ci/manifest"
