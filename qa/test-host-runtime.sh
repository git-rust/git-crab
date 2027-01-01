#!/usr/bin/env bash
# Exercise the host stack on a disposable Linux amd64 runner with a local candidate.
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
[[ $(uname -sm) == 'Linux x86_64' && $(docker context show) == default ]]
[[ ${DOCKER_HOST:-unix:///var/run/docker.sock} == unix:///var/run/docker.sock ]]
unset COMPOSE_PROFILES GITCRAB_HTTP_PORT
export GITCRAB_DOMAIN=localhost GITCRAB_DB_PASSWORD GITCRAB_DIGEST GITCRAB_REVISION FORGE_STOCK_ASSETS_DIR
GITCRAB_DB_PASSWORD=$(openssl rand -hex 32)
GITCRAB_DIGEST=$(docker image inspect -f '{{.Id}}' "${GITCRAB_IMAGE:?Provide a local image to test}")
GITCRAB_REVISION=$(git rev-parse HEAD)
project="gitcrab-host-$(openssl rand -hex 10)"
work=$(mktemp -d)
FORGE_STOCK_ASSETS_DIR="$work/ce-web"
stack=(docker compose --project-directory . --env-file /dev/null -p "$project" --profile https -f deploy/compose/host.yaml)
compose() {
    "${stack[@]}" -f "$work/local.yaml" "$@"
}
ce=
started=false
cleanup() {
    local status=$?
    if [[ -n $ce ]]; then docker rm -fv "$ce" >/dev/null || status=1; fi
    if [[ $started == true ]]; then compose down --volumes --timeout 10 || status=1; fi
    rm -rf -- "$work"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
trap 'echo "Host smoke test failed at line $LINENO" >&2' ERR

cat > "$work/local.yaml" <<'YAML'
services:
  proxy:
    ports: !override ["127.0.0.1::443"]
  gitcrab-web:
    image: ${GITCRAB_IMAGE:?}
    ports: !override
      - "127.0.0.1::3030"
YAML
start() {
    compose config --format json | jq -e 'all(.services[].ports[]?; .host_ip=="127.0.0.1" and .published==null)' >/dev/null
    started=true
    compose up -d --no-build --pull never --wait --wait-timeout 180 "$@"
}
sql() {
    compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U gitcrab -d gitcrab -c "$1"
}
get() {
    local code
    code=$(curl -q --noproxy '*' -sS --retry 10 --retry-all-errors --retry-delay 1 --max-time 5 \
        --cacert "$work/root.crt" --connect-to "localhost:443:$endpoint" \
        -o "$work/body" -w '%{http_code}' "https://localhost$1")
    [[ $code == "${2:-200}" ]] || { echo "Unexpected HTTP $code for $1" >&2; return 1; }
}

compose pull --policy missing db proxy
start
db=$(compose ps -q db)
[[ -n $db ]]
sql 'UPDATE instance_settings SET signup_enabled=false
     WHERE singleton AND signup_enabled AND NOT EXISTS (SELECT FROM accounts) RETURNING 1' | grep -Fxq 1
endpoint=$(compose port proxy 443)
[[ $endpoint =~ ^127\.0\.0\.1:[0-9]+$ ]]
compose exec -T proxy sh -ec '
    ca=/data/caddy/pki/authorities/local/root.crt
    for i in $(seq 1 20); do [ ! -s "$ca" ] || break; sleep 1; done
    cat "$ca"
' > "$work/root.crt"
get /users/sign_in
grep -Fq 'data-testid="login-page"' "$work/body"
get /users/sign_up 404

# The external package includes locales absent from the embedded web/ce.zip.
pin=$(python3 -B -c 'from qa.ce_lab import PIN; print(PIN)')
ce=$(docker run -d --network none --entrypoint sleep "$pin" infinity)
bash scripts/prepare-stock-ce-assets.sh --repository --project "$ce" "$work/assets.tar.gz" account
docker rm -fv "$ce" >/dev/null
ce=
mkdir "$FORGE_STOCK_ASSETS_DIR"
tar -xzf "$work/assets.tar.gz" -C "$FORGE_STOCK_ASSETS_DIR"
chmod -R a+rX,go-w "$FORGE_STOCK_ASSETS_DIR"

stack+=(-f deploy/compose/host-trial.yaml -f deploy/compose/host-assets.yaml)
echo '      - "127.0.0.1::2222"' >> "$work/local.yaml"
start --no-deps gitcrab-web
[[ $(compose ps -q db) == "$db" ]]
get /users/sign_up 404
sql 'UPDATE instance_settings SET signup_enabled=true
     WHERE singleton AND NOT signup_enabled RETURNING 1' | grep -Fxq 1
get /users/sign_up
grep -Fq 'data-testid="trial-signup"' "$work/body"
grep -Fq 'data-testid="signup-form"' "$work/body"
get /users/sign_in
grep -Fq 'data-testid="register-link"' "$work/body"
asset=$(jq -er 'keys[] | select(startswith("/assets/locale/fr/"))' "$FORGE_STOCK_ASSETS_DIR/provenance/asset-sha256.json")
get "$asset"
cmp "$work/body" "$FORGE_STOCK_ASSETS_DIR$asset"
echo 'Verified Caddy HTTPS, closed and trial signup, and the external CE locale.'
