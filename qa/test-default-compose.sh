#!/usr/bin/env bash
# Run only on an empty Linux VM. Exercise the same default startup as a clean checkout.
set +x
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source qa/upgrade-fixture.sh

refuse() {
    echo 'Requires a clean checkout and a disposable Linux VM with an empty local Docker daemon.' >&2
    exit 64
}
empty() {
    local output
    output=$("$@") || return 1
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
python3 -B -c 'from playwright.sync_api import sync_playwright'

work=$(mktemp -d /tmp/gitcrab-compose.XXXXXXXXXX)
started=false
cleanup() {
    local code=$?
    trap - ERR
    if [[ $started == true ]]; then
        local label="label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
        docker compose down --volumes --rmi local --timeout 20 || code=1
        empty docker ps -aq --filter "$label" && empty docker volume ls -q --filter "$label" &&
            empty docker network ls -q --filter "$label" || code=1
    fi
    rm -rf -- "$work"
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
trap 'echo "Default Compose test failed at ${BASH_SOURCE[0]}:$LINENO" >&2' ERR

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

docker compose config --format json | jq -e '
    .name == env.COMPOSE_PROJECT_NAME and (.services | keys) == ["app","db","proxy"] and
    .services.db.ports == null and
    ([.services[].ports[]? | [.host_ip,.published,.target]] | sort) ==
      ([["127.0.0.1",env.FORGE_SSH_PORT,2222],["127.0.0.1",env.FORGE_HTTPS_PORT,443]] | sort) and
    (.volumes | keys) == ["caddy_data","database","repositories"] and
    all(.volumes | to_entries[]; .value.name == (env.COMPOSE_PROJECT_NAME + "_" + .key) and (.value.external | not)) and
    (.networks | keys) == ["default"] and .networks.default.name == (env.COMPOSE_PROJECT_NAME + "_default") and
    (.networks.default.external | not)' >/dev/null

ready() {
    for _ in {1..30}; do
        if docker compose exec -T proxy cat /data/caddy/pki/authorities/local/root.crt > "$work/current.crt" 2>/dev/null &&
            openssl x509 -in "$work/current.crt" -noout 2>/dev/null; then break; fi
        sleep 1
    done
    openssl x509 -in "$work/current.crt" -noout
    if [[ -f $work/root.crt ]]; then
        cmp "$work/root.crt" "$work/current.crt"
    else
        mv "$work/current.crt" "$work/root.crt"
    fi
    curl -q --noproxy '*' -fsS --retry 30 --retry-all-errors --retry-delay 1 --max-time 5 "$base/health/ready" |
        jq -e '.database == true and .storage == true' >/dev/null
}

snapshot() {
    local volume
    for volume in database repositories caddy_data; do
        docker volume inspect --format '{{.Name}} {{.CreatedAt}}' "${COMPOSE_PROJECT_NAME}_$volume"
    done
    docker compose exec -T db psql -XAtq -v ON_ERROR_STOP=1 -U forge -d forge -c \
        "SELECT system_identifier FROM pg_control_system();
         SELECT version, encode(checksum, 'hex') FROM _sqlx_migrations ORDER BY version"
}

browser() {
    local pin job
    openssl s_client -connect "127.0.0.1:$FORGE_HTTPS_PORT" -servername localhost -verify_hostname localhost \
        -verify_return_error -CAfile "$work/root.crt" </dev/null > "$work/tls" 2>/dev/null
    pin=$(openssl x509 -in "$work/tls" -pubkey -noout | openssl pkey -pubin -outform DER |
        openssl dgst -sha256 -binary | base64 -w0)
    job=$(jq -er '.id | numbers' "$work/job")
    python3 -B qa/default_compose_browser.py "$FORGE_HTTPS_PORT" "$job" "$pin" < "$work/password"
}

started=true
docker compose up --build -d --wait
ready
for user in owner reader outsider; do
    token=$(docker compose exec -T app gitcrab create-user "$user")
    [[ -n $token ]]
    printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$user" "$token" | base64 -w0)" > "$work/$user"
done
unset token
openssl rand -hex 24 > "$work/password"
docker compose exec -T app gitcrab set-password owner < "$work/password"
seed_fixture
verify_fixture
browser
snapshot > "$work/before"
docker compose down --timeout 20
docker compose up --no-build -d --wait
ready
snapshot | cmp "$work/before" -
verify_fixture
browser
echo 'Default Compose verified startup, login, push, CI log, database and volumes across recreation.'
