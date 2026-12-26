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
    db -v project="$project" <<'SQL' > "$work/target"
SELECT coalesce(json_agg(json_strip_nulls(json_build_object(
    'pipeline',p.id,'iid',p.iid,'sha',p.sha,'id',j.id,'name',j.name,
    'trace',encode(sha256(j.trace),'hex'),'archive',encode(sha256(a.data),'hex')
)) ORDER BY j.id),'[]')
FROM projects r JOIN ci_pipelines p ON r.id=p.project_id
JOIN ci_jobs j ON j.pipeline_id=p.id
LEFT JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='archive'
WHERE r.api_id=:'project'::bigint AND p.imported_history AND p.status='success' AND j.status='success';
SQL
    jq -e --slurpfile actual "$work/target" \
        '.project>0 and (.jobs|map(del(.metadata,.pending))|sort_by(.id))==$actual[0]' "$work/manifest" >/dev/null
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
