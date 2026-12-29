#!/usr/bin/env bash
# Run only against the private CE 19.6.2 destination with no active CI writers.
dir=$(cd "$(dirname "$0")" && pwd)
source "$dir/reverse/env.sh"
[[ $(<"$FBASE/version") == "1-$E7_LABEL" ]]
docker exec "$CE_REVERSE_CONTAINER" cat /opt/gitlab/embedded/service/gitlab-rails/REVISION | grep -q '^1d622aeef06'
[[ $(docker port "$CE_REVERSE_CONTAINER" 8080/tcp) == "${CE_REVERSE_URL#http://}" ]]

check_downloads() {
    local job pipe sha ref digest name stage_name zip traces=0 archives=0 producer code resource
    api owner GET "projects/$id" | jq -e --slurpfile src "$work/input" \
        '.visibility=="private" and .path_with_namespace==$src[0].history[0].path' >/dev/null
    jq -r '.history[] as $p | $p.builds[] | [$p.id,$p.sha,$p.ref,.id,.name,.stage,.trace_digest,(.archive.digest//"-")] | @tsv' \
        "$work/input" > "$work/jobs"
    while read -r pipe sha ref job name stage_name digest zip; do
        api owner GET "projects/$id/jobs/$job" | jq -e --arg name "$name" --argjson pipe "$pipe" \
            --arg sha "$sha" --arg ref "$ref" --arg stage "$stage_name" --argjson job "$job" \
            '.id==$job and .name==$name and .stage==$stage and .pipeline.id==$pipe and
             .status=="success" and .commit.id==$sha and .ref==$ref and
             (.queued_duration|type)=="number" and (.duration|type)=="number"' >/dev/null
        api owner GET "projects/$id/jobs/$job/trace" > "$work/trace"
        [[ $(sha256sum < "$work/trace") == "$digest "* ]]
        traces=$((traces + 1))
        if [[ $zip != - ]]; then
            api owner GET "projects/$id/jobs/$job/artifacts" > "$work/archive"
            [[ $(sha256sum < "$work/archive") == "$zip "* ]]
            api owner GET "projects/$id/jobs/$job/artifacts/assembled.bin" > "$work/file"
            unzip -p "$work/archive" assembled.bin | cmp "$work/file" -
            archives=$((archives + 1))
            producer=$job
        fi
    done < "$work/jobs"
    for resource in trace artifacts; do
        code=$(curl -qsS --noproxy '*' --max-time 30 --header "@$FBASE/outsider.hdr" \
            -o /dev/null -w '%{http_code}' "$CE_REVERSE_URL/api/v4/projects/$id/jobs/$producer/$resource")
        [[ $code == 404 ]]
    done
    jq -e --argjson traces "$traces" --argjson archives "$archives" \
        'select(.jobs==$traces and .archives==$archives) | {traces:$traces,archives,entries:$archives,denied:2}' "$work/input"
}

work=$(mktemp -d)
trap 'if [[ -n ${stage:-} ]]; then docker exec -u git "$CE_REVERSE_CONTAINER" unlink "$stage"; fi; rm -f -- "$work"/{input,jobs,trace,archive,file}; rmdir "$work"' EXIT
source_sql -f "$dir/reverse-ci.sql" |
    jq -ce --arg name "$E7_LABEL-ci" --slurpfile map "$MAP" '
    select(.version == 1 and (.unsupported|not) and .pipelines > 0 and
           .pipelines == (.history|length) and .jobs == .pipelines*2 and .archives == .pipelines and
           all(.history[]; (.builds|length)==2 and .path==(.actor+"/"+$name))) |
    . + {map:($map[0] | {projects,users})}' > "$work/input"
# The benchmark uses CE's default artifact retention. A destination with
# other settings would apply a different policy to future pipelines.
id=$(jq -er '.map.projects[.history[0].project].id|tonumber' "$work/input")
[[ $id =~ ^[1-9][0-9]*$ ]]
[[ $(target_sql -c "SELECT a.keep_latest_artifact AND c.keep_latest_artifact
    AND a.default_artifacts_expire_in = '30 days'
    FROM application_settings a CROSS JOIN project_ci_cd_settings c WHERE c.project_id = $id") == t ]]
if [[ ${1:-} == verify ]]; then
    source "$dir/reverse/ci.sh"
    verify_recovered_ci "$work/input"
    check_downloads
    exit
fi
[[ $# == 0 ]]
stage=$(docker exec -u git "$CE_REVERSE_CONTAINER" mktemp /tmp/e8-ci.XXXXXXXX)
docker exec -i -u git "$CE_REVERSE_CONTAINER" bash -c 'cat > "$1"' -- "$stage" < "$work/input"
docker exec -i -e "E8_CI_FILE=$stage" "$CE_REVERSE_CONTAINER" gitlab-rails runner - < "$dir/../ce/migration/reverse-ci.rb"
