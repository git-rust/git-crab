#!/usr/bin/env bash
# Sourced by test-upgrade.sh. Keep the synthetic tokens and expected bytes on
# the client, outside all the volumes being backed up.
set -euo pipefail

fixture_http() {
    local actor=$1 path=$2
    shift 2
    curl -q -fsS --noproxy '*' --max-time 30 -H "@$work/$actor" "$base$path" "$@"
}

fixture_git() {
    local actor=$1
    shift
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 \
        GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="$(<"$work/$actor")" \
        git -C "$work/client" "$@"
}

# A concurrent coordinator can hold the pipeline lock. Only 204 means poll
# again. Never replay a claim on a transport error or accept an empty job.
claim_job() {
    local status deadline=$((SECONDS + 30))
    while (( SECONDS < deadline )); do
        status=$(curl -q -sS --noproxy '*' --max-time 10 --json "@$work/request" \
            -o "$work/job" -w '%{http_code}' "$base/api/v4/jobs/request")
        case $status in
            201) return 0 ;;
            204) sleep 0.25 ;;
            *) echo "Unexpected Runner claim status $status" >&2; return 1 ;;
        esac
    done
    echo "Runner did not receive a job within 30 seconds" >&2
    return 1
}

# Use the Runner HTTP contract to create a completed job with a real ZIP.
seed_job() {
    local id=$1 job
    fixture_http owner "/api/v4/projects/$id/pipeline" --json '{"ref":"main"}' >/dev/null
    fixture_http owner /api/v4/user/runners --json \
        "{\"runner_type\":\"project_type\",\"project_id\":$id,\"tag_list\":[\"recovery\"]}" |
        jq -e '{token,system_id:"s_recovery41",info:{name:"gitlab-runner",version:"19.6.0"}}' > "$work/request"
    claim_job
    job=$(jq -er '.id | numbers' "$work/job")
    jq -er '"JOB-TOKEN: " + .token' "$work/job" > "$work/job-header"
    fixture_git owner archive --format=zip HEAD proof.txt > "$work/artifacts.zip"
    fixture_http job-header "/api/v4/jobs/$job/artifacts?artifact_type=archive&artifact_format=zip" \
        -F "file=@$work/artifacts.zip" >/dev/null
    printf 'trace' > "$work/trace"
    fixture_http job-header "/api/v4/jobs/$job/trace" -X PATCH -H 'Content-Range: 0-5' \
        --data-binary "@$work/trace" >/dev/null
    jq '{token,state:"success"}' "$work/job" |
        fixture_http job-header "/api/v4/jobs/$job" -X PUT --json @- >/dev/null
}

seed_fixture() {
    local id project oid
    id=$(fixture_http owner /api/v4/projects --json '{"name":"saved","visibility":"private","default_branch":"main"}' |
        jq -er '.id | numbers')
    printf '%s\n' "$id" > "$work/project-id"
    project="/api/v4/projects/$id"
    fixture_http owner "$project/members" --json '{"username":"reader","access_level":20}' >/dev/null
    openssl rand -hex 24 > "$work/secret"
    jq -Rn '{key:"RECOVERY_SECRET",value:input,masked:true}' < "$work/secret" |
        fixture_http owner "$project/variables" --json @- >/dev/null

    openssl rand 32768 > "$work/object"
    oid=$(sha256sum "$work/object" | cut -d' ' -f1)
    fixture_http owner "/owner/saved.git/info/lfs/objects/$oid/32768" -T "$work/object" >/dev/null
    mkdir "$work/client"
    printf 'version https://git-lfs.github.com/spec/v1\noid sha256:%s\nsize 32768\n' "$oid" > "$work/client/asset.bin"
    printf 'recovery fixture\n' > "$work/client/proof.txt"
    printf 'check:\n  tags: [recovery]\n  script: cat proof.txt\n  artifacts:\n    paths: [proof.txt]\n' > "$work/client/.gitlab-ci.yml"
    fixture_git owner init -q -b main
    fixture_git owner add -- proof.txt asset.bin .gitlab-ci.yml
    fixture_git owner -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'Snapshot [skip ci]'
    fixture_git owner tag snapshot
    fixture_git owner push -q "$base/owner/saved.git" main refs/tags/snapshot
    fixture_git owner ls-remote --refs . > "$work/refs"

    openssl rand 300000 > "$work/attachment.bin"
    fixture_http owner "$project/uploads" -F "file=@$work/attachment.bin" |
        jq -er '.id | numbers' > "$work/upload-id"
    openssl rand 1024 > "$work/package.bin"
    fixture_http owner "$project/packages/generic/demo/1/package.bin" -T "$work/package.bin" >/dev/null
    seed_job "$id"
}

verify_fixture() {
    local project job oid status
    project="/api/v4/projects/$(<"$work/project-id")"
    fixture_http owner "$project" | jq -e '.permissions.project_access.access_level == 50' >/dev/null
    fixture_http reader "$project" |
        jq -e '.visibility == "private" and .permissions.project_access.access_level == 20' >/dev/null
    fixture_http outsider /api/v4/user | jq -e '.username == "outsider"' >/dev/null
    status=$(curl -q -sS --noproxy '*' --max-time 10 -o /dev/null -w '%{http_code}' \
        -H "@$work/outsider" "$base$project")
    [[ $status == 404 ]]
    fixture_git reader ls-remote --refs "$base/owner/saved.git" | cmp "$work/refs" -
    fixture_http owner "$project/variables/RECOVERY_SECRET" | jq -er 'select(.masked) | .value' |
        cmp "$work/secret" -
    oid=$(sha256sum "$work/object" | cut -d' ' -f1)
    fixture_http reader "/owner/saved.git/info/lfs/objects/$oid" | cmp "$work/object" -
    fixture_http owner "$project/uploads/$(<"$work/upload-id")" | cmp "$work/attachment.bin" -
    fixture_http reader "$project/packages/generic/demo/1/package.bin" | cmp "$work/package.bin" -
    job=$(jq -er '.id | numbers' "$work/job")
    fixture_http owner "$project/jobs/$job" | jq -e '.status == "success"' >/dev/null
    fixture_http owner "$project/jobs/$job/trace" | cmp "$work/trace" -
    fixture_http owner "$project/jobs/$job/artifacts" | cmp "$work/artifacts.zip" -
}
