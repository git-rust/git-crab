#!/usr/bin/env bash
# Run only on an empty Linux VM. Exercise the same default startup as a clean checkout.
set +x
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source qa/upgrade-fixture.sh

stage() {
    printf '[compose +%ss] %s\n' "$SECONDS" "$1" >&2
}

refuse() {
    echo 'Requires a clean checkout and a disposable Linux VM with an empty local Docker daemon.' >&2
    exit 64
}
empty() {
    local output
    output=$(timeout -k 5s 30s "$@" </dev/null) || return 1
    [[ -z $output ]]
}

[[ $# == 0 && ${DOCKER_CONTEXT:-default} == default && ${DOCKER_HOST:-unix:///var/run/docker.sock} == unix:///var/run/docker.sock ]] || refuse
if compgen -e | grep -Eq '^(COMPOSE_|BUILDX_|BUILDKIT_HOST$|GIT_SSL_NO_VERIFY$)'; then refuse; fi
[[ $(uname -s) == Linux && -S /var/run/docker.sock && $(docker context show) == default ]] || refuse
empty git status --porcelain || refuse
for file in .env compose.override.y{a,}ml docker-compose.override.y{a,}ml; do
    [[ ! -e $file && ! -L $file ]] || refuse
done
export DOCKER_HOST=unix:///var/run/docker.sock BUILDX_BUILDER=default
empty docker ps -aq && empty docker volume ls -q && empty docker network ls -q --filter type=custom || refuse
python3 -B -c 'from playwright.async_api import async_playwright'

work=$(mktemp -d /tmp/gitcrab-compose.XXXXXXXXXX)
started=false
cleanup() {
    local code=$?
    trap - ERR
    if [[ $started == true ]]; then
        local label="label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
        stage 'Clean up the disposable project'
        timeout -k 10s 120s docker compose down --volumes --rmi local --timeout 20 </dev/null || code=1
        empty docker ps -aq --filter "$label" && empty docker volume ls -q --filter "$label" &&
            empty docker network ls -q --filter "$label" || code=1
    fi
    rm -rf -- "$work"
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
trap 'stage "Exit $? at ${BASH_SOURCE[0]}:$LINENO"' ERR

unset FORGE_PUBLIC_URL FORGE_CI_REMOTE_INCLUDE_LOCAL_ORIGINS
export COMPOSE_PROJECT_NAME FORGE_DB_PASSWORD FORGE_HTTPS_PORT FORGE_SSH_PORT
COMPOSE_PROJECT_NAME="gitcrab-qa-$(openssl rand -hex 12)"
empty docker image ls -q "$COMPOSE_PROJECT_NAME-app" || refuse
FORGE_DB_PASSWORD=$(openssl rand -hex 32)
ports=$(python3 - <<'PY'
import socket
with socket.socket() as https, socket.socket() as ssh:
    for listener in (https, ssh):
        listener.bind(("127.0.0.1", 0))
    print(https.getsockname()[1], ssh.getsockname()[1])
PY
)
read -r FORGE_HTTPS_PORT FORGE_SSH_PORT <<< "$ports"
base="https://localhost:$FORGE_HTTPS_PORT"
export CURL_CA_BUNDLE="$work/root.crt" GIT_SSL_CAINFO="$work/root.crt" NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1
export GIT_HTTP_LOW_SPEED_LIMIT=1 GIT_HTTP_LOW_SPEED_TIME=30

stage 'Validate the default Compose configuration'
timeout -k 5s 30s docker compose config --format json </dev/null | jq -e '
    .name == env.COMPOSE_PROJECT_NAME and (.services | keys) == ["app","db","proxy"] and
    .services.db.ports == null and
    ([.services[].ports[]? | [.host_ip,.published,.target]] | sort) ==
      ([["127.0.0.1",env.FORGE_SSH_PORT,2222],["127.0.0.1",env.FORGE_HTTPS_PORT,443]] | sort) and
    (.volumes | keys) == ["caddy_data","database","repositories"] and
    all(.volumes | to_entries[]; .value.name == (env.COMPOSE_PROJECT_NAME + "_" + .key) and (.value.external | not)) and
    (.networks | keys) == ["default"] and .networks.default.name == (env.COMPOSE_PROJECT_NAME + "_default") and
    (.networks.default.external | not)' >/dev/null

ready() {
    local attempt deadline=$((SECONDS + 30))
    for attempt in {1..30}; do
        stage "Read the Caddy CA (attempt $attempt)"
        if timeout -k 2s 5s docker compose exec -T proxy cat /data/caddy/pki/authorities/local/root.crt \
            </dev/null > "$work/current.crt" 2>/dev/null &&
            openssl x509 -in "$work/current.crt" -noout 2>/dev/null; then break; fi
        (( SECONDS < deadline )) || return 1
        sleep 1
    done
    openssl x509 -in "$work/current.crt" -noout
    if [[ -f $work/root.crt ]]; then
        cmp "$work/root.crt" "$work/current.crt"
    else
        mv "$work/current.crt" "$work/root.crt"
    fi
    stage 'Wait for HTTPS readiness'
    curl -q --noproxy '*' -fsS --retry 30 --retry-all-errors --retry-delay 1 --retry-max-time 60 --max-time 5 "$base/health/ready" |
        jq -e '.database == true and .storage == true' >/dev/null
}

snapshot() {
    local volume
    stage 'Inspect the persistent volumes'
    for volume in database repositories caddy_data; do
        timeout -k 5s 30s docker volume inspect --format '{{.Name}} {{.CreatedAt}}' "${COMPOSE_PROJECT_NAME}_$volume"
    done
    stage 'Read the PostgreSQL identity and migration checksums'
    timeout -k 5s 30s docker compose exec -T db psql -XAtq -v ON_ERROR_STOP=1 -U forge -d forge -c \
        "SELECT system_identifier FROM pg_control_system();
         SELECT version, encode(checksum, 'hex') FROM _sqlx_migrations ORDER BY version" </dev/null
}

browser() {
    local pin job
    stage 'Verify the Caddy certificate'
    timeout -k 5s 15s openssl s_client -no_ign_eof -connect "127.0.0.1:$FORGE_HTTPS_PORT" -servername localhost -verify_hostname localhost \
        -verify_return_error -CAfile "$work/root.crt" </dev/null > "$work/tls" 2>/dev/null
    pin=$(openssl x509 -in "$work/tls" -pubkey -noout | openssl pkey -pubin -outform DER |
        openssl dgst -sha256 -binary | base64 -w0)
    job=$(jq -er '.id | numbers' "$work/job")
    stage 'Verify browser sign-in and the CI job log'
    timeout -k 10s 120s python3 -B qa/default_compose_browser.py "$FORGE_HTTPS_PORT" "$job" "$pin" < "$work/password"
}

started=true
stage 'Build and start the default stack'
timeout -k 30s 35m docker compose up --build -d --wait </dev/null
ready
for user in owner reader outsider; do
    stage "Create the $user fixture account"
    token=$(timeout -k 5s 60s docker compose run --rm -T --no-deps app create-user "$user" </dev/null)
    [[ -n $token ]]
    printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$user" "$token" | base64 -w0)" > "$work/$user"
done
unset token
openssl rand -hex 24 > "$work/password"
stage 'Set the fixture password'
printf '%s\n' "$(<"$work/password")" |
    timeout -k 5s 60s docker compose run --rm -T --no-deps app set-password owner >/dev/null 2>&1
stage 'Seed the private project, Git refs and CI job'
seed_fixture
stage 'Verify the original project and job'
verify_fixture
browser
snapshot > "$work/before"
stage 'Stop the original containers'
timeout -k 10s 120s docker compose down --timeout 20 </dev/null
stage 'Recreate the stack with the same volumes'
timeout -k 10s 180s docker compose up --no-build -d --wait </dev/null
ready
snapshot | cmp "$work/before" -
stage 'Verify the restored project and job'
verify_fixture
browser
echo 'Default Compose verified startup, login, push, CI log, database and volumes across recreation.'
