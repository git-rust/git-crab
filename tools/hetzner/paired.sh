#!/usr/bin/env bash
# Only for a fresh, disposable E8 VM. The driver owns the entire lab directory.
set -euo pipefail
umask 077
[[ $# == 0 && $EUID != 0 && ${E8_CAPACITY:?} == 1 ]]
[[ ${LAB:?} == /var/tmp/gc-run && -d $LAB && -O $LAB && $(realpath "$LAB") == "$LAB" && $(stat -c %a "$LAB") == 700 ]]
[[ ${E8_LAB:?} == "$LAB/paired" && ! -e $E8_LAB && ! -L $E8_LAB && $LAB/ != "$PWD/"* ]]
[[ -n ${APPROVED_REVISION:?} && -n ${APPROVED_BINARY_SHA256:?} && $(git rev-parse HEAD) == "${GITHUB_SHA:?}" ]]
[[ ${E8_FORGE_SHA:?} == "$APPROVED_REVISION" ]]
changes=$(git status --porcelain)
[[ -z $changes ]]
for path in "${FORGE_BIN:?}" "${E7_EXE:?}" "${E8_EXE:?}" "${E8_CI_EXE:?}" "${CHROMIUM:?}" "${GITLAB_RUNNER:?}"; do
    [[ $path == /* && -f $path && -x $path ]]
done
bash tools/e8/paired.sh --check-candidate
bash tools/e8/qa.sh --versions

config=$(<tools/hetzner/ce.rb)
[[ -n $config ]]
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
export DOCKER_HOST=unix:///var/run/docker.sock
image=gitlab/gitlab-ce:19.6.2-ce.0@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba
for ref in "$image" caddy:2-alpine ruby:3.4.10-slim-trixie; do
    docker pull --platform linux/amd64 "$ref"
done
slot=e7$(openssl rand -hex 4)
export E8_LAB_SLOT=$slot
ce=$(docker create --platform linux/amd64 --name "gitcrab-ce-$slot" --hostname gitlab \
    --network bridge --shm-size 256m --no-healthcheck --publish 127.0.0.1:3457:8080 \
    --env 'GITLAB_POST_RECONFIGURE_SCRIPT=touch /tmp/e8-configured' \
    --env "GITLAB_OMNIBUS_CONFIG=$config" "$image")
[[ $ce =~ ^[0-9a-f]{64}$ ]]
trap 'docker rm -fv "$ce" >/dev/null || exit 1' EXIT
export E7_CE_CONTAINER=$ce E8_DISPOSABLE_CE_ID=$ce CE_REVERSE_CONTAINER=$ce CE_REVERSE_URL=http://127.0.0.1:3457
[[ $(docker inspect -f '{{.Image}}' "$ce") == sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831 ]]
docker start "$ce" >/dev/null
[[ $(docker port "$ce" 8080/tcp) == 127.0.0.1:3457 ]]
limits=(/sys/fs/cgroup/{cpu.max,memory.max,cpuset.cpus.effective})
docker exec "$ce" cat "${limits[@]}" | cmp - <(cat "${limits[@]}")

ready() {
    local code deadline=$((SECONDS + 1200))
    local args=(-qs --noproxy '*' --max-time 8 -o /dev/null -w '%{http_code}')
    while (( SECONDS < deadline )); do
        [[ $(docker inspect -f '{{.State.Running}}' "$ce") == true ]] || return 1
        if docker exec "$ce" test -f /tmp/e8-configured &&
            code=$(docker exec "$ce" curl "${args[@]}" http://127.0.0.1:8080/-/readiness) && [[ $code == 200 ]] &&
            code=$(curl "${args[@]}" "$CE_REVERSE_URL/users/sign_in") && [[ $code == 200 ]]; then
            return 0
        fi
        sleep 5
    done
    echo 'CE readiness timed out.' >&2
    return 1
}
ready

export E7_REGISTRY_BIN=$LAB/registry FORGE_STOCK_ASSETS_DIR=$LAB/assets
docker cp "$ce:/opt/gitlab/embedded/bin/registry" "$E7_REGISTRY_BIN"
source tools/e7/registry-service.sh
registry_check_binary
bash scripts/prepare-stock-ce-assets.sh --repository --project "$ce" "$LAB/assets.tar.gz" account
mkdir -m 700 "$FORGE_STOCK_ASSETS_DIR"
tar -xzf "$LAB/assets.tar.gz" -C "$FORGE_STOCK_ASSETS_DIR"

export E8_CHECKPOINT=$E8_LAB/checkpoint E7_CE_CREDS=$LAB/seed/creds.json
(
    export E7_LABEL=$slot CHECKPOINT=$E8_CHECKPOINT FBASE=$LAB/seed
    mkdir -m 700 "$FBASE"
    bash tools/e8/fence.sh --stop-synthetic "$LAB/fence-original"
    bash tools/e8/reverse/fixture.sh --fresh-synthetic
    bash tools/e8/reverse/identities.sh --seed-pair
)

# E8 can report failed budgets after both conversions. Check those receipts too.
rc=0
bash tools/e8/paired.sh || rc=$?
if [[ -s $E8_LAB/converted/proof.json && -s $E8_LAB/reverse/proof.json ]]; then
    receipts=0
    bash tools/e8/test-receipts.sh || receipts=$?
    if (( rc == 0 )); then rc=$receipts; fi
elif (( rc == 0 )); then
    echo 'Missing conversion receipts.' >&2
    exit 1
fi
exit "$rc"
