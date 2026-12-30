#!/usr/bin/env bash
# Render the settings without starting services or reading host credentials.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
export GITCRAB_DOMAIN=code.example.test GITCRAB_HTTP_PORT=13030 GITCRAB_DB_PASSWORD=fixture
export GITCRAB_REVISION=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
export GITCRAB_DIGEST="sha256:$(printf '%064d' 1)" FORGE_STOCK_ASSETS_DIR=/opt/gitcrab/ce-web
unset COMPOSE_PROFILES GITCRAB_APP_MEMORY GITCRAB_DB_MEMORY
compose=(docker compose --project-directory . --env-file /dev/null -p gitcrab -f deploy/compose/host.yaml)
(
    source deploy/open-trial.sh
    prior=$(mktemp -d)
    trap 'rm -rf -- "$prior"' EXIT
    cp deploy/compose/hub.yaml "$prior/compose.hub.yaml"
    sed 's@file: deploy/compose/hub\.yaml$@file: compose.hub.yaml@' deploy/compose/host.yaml > "$prior/compose.host.yaml"
    verify_trial_base "$prior/compose."
    verify_trial_base deploy/compose/
    docker compose --project-directory "$prior" --env-file /dev/null -p gitcrab -f "$prior/compose.host.yaml" \
        config --format json | jq -S . > "$prior/before.json"
    "${compose[@]}" config --format json | jq -S . | cmp "$prior/before.json" -
    printf '\nvolumes: {}\n' >> "$prior/compose.hub.yaml"
    if verify_trial_base "$prior/compose." >/dev/null 2>&1; then
        echo 'Accepted changed storage definitions during trial setup' >&2
        exit 1
    fi
    cp deploy/compose/hub.yaml "$prior/compose.hub.yaml"
    cp deploy/compose/host.yaml "$prior/compose.host.yaml"
    if verify_trial_base "$prior/compose." >/dev/null 2>&1; then
        echo 'Accepted a different extends path in the previous installation' >&2
        exit 1
    fi
)
for profile in external https; do
    for ui in embedded ce; do
        options=("${compose[@]}")
        if [[ $profile == https ]]; then options+=(--profile https); fi
        if [[ $ui == ce ]]; then options+=(-f deploy/compose/host-assets.yaml); fi
        "${options[@]}" config --format json | jq -e --arg profile "$profile" --arg ui "$ui" '
            .services as $s | $s["gitcrab-web"] as $app |
            .name == "gitcrab" and .volumes.database.name == "gitcrab_database" and
            .volumes.repositories.name == "gitcrab_repositories" and
            ($s.db.ports == null and ($s.db.networks | keys) == ["default"]) and
            ($s.db.mem_limit == "335544320" and $app.mem_limit == "536870912") and
            ($app.build == null and ($app.networks | keys) == ["default","edge"]) and
            ($app.ports | length == 1) and
            ($app.ports[0] | .host_ip == "127.0.0.1" and .published == "13030" and .target == 3030) and
            ($app.environment | .FORGE_PUBLIC_URL == "https://code.example.test" and
                .GITCRAB_REVISION == env.GITCRAB_REVISION and
                .GITCRAB_TRIAL_SIGNUP == null and .FORGE_SSH_LISTEN == null and .FORGE_SSH_PUBLIC_PORT == null) and
            ($app.healthcheck.test[-1] == "http://127.0.0.1:3030/health/ready") and
            ($app.image == "ruthercode/gitcrab@" + env.GITCRAB_DIGEST) and
            (any($app.volumes[]; .source == env.FORGE_STOCK_ASSETS_DIR and .read_only) == ($ui == "ce")) and
            (if $profile == "https" then
                ($s.proxy.networks | keys) == ["edge"] and
                (all($s.proxy.environment | .NO_PROXY, .no_proxy; split(",") | index("gitcrab-web") != null)) and
                ([$s.proxy.ports[].published] | sort) == ["443", "80"] and
                any($s.proxy.volumes[]; (.source | endswith("/deploy/Caddyfile.host")) and .read_only)
             else $s.proxy == null end)' >/dev/null
    done
done
FORGE_STOCK_ASSETS_DIR=./relative-assets "${compose[@]}" -f deploy/compose/host-assets.yaml config --format json |
    jq -e --arg source "$(pwd -P)/relative-assets" '
        any(.services["gitcrab-web"].volumes[]; .target == "/opt/forge/ce-web" and .source == $source and .read_only)' >/dev/null
for invalid in main '../bad' 'deadbeef' '11111111111111111111111111111111111111111'; do
    code=0
    printf '%s\n' "$invalid" | bash deploy/gitcrab-deploy 2>/dev/null || code=$?
    [[ $code == 64 ]]
done
echo 'Verified the host and HTTPS configurations and rejected invalid revisions.'

"${compose[@]}" -f deploy/compose/host-trial.yaml config --format json | jq -e '
    .services.db.ports == null and (.services["gitcrab-web"] |
        .build == null and (.ports|length)==2 and
        any(.ports[]; .published=="2223" and .target==2222) and
        any(.ports[]; .published=="13030" and .host_ip=="127.0.0.1") and
        (.environment | .GITCRAB_TRIAL_SIGNUP=="true" and .FORGE_SSH_PUBLIC_PORT=="2223" and
            .FORGE_SSH_LISTEN=="0.0.0.0:2222" and .FORGE_NPM_ALLOW_PACKAGES_IN_MULTIPLE_PROJECTS=="true" and
            .FORGE_PACKAGES_PROTECTED_PACKAGES_DELETE=="true"))' >/dev/null

# Git transport alone must not enable trial registration or publish the database.
export GITCRAB_SSH_PORT=12122 DEPLOY_SSH_PORT=2223
unset GITCRAB_SSH_BIND GITCRAB_SSH_PUBLIC_PORT
git_ssh=("${compose[@]}" -f deploy/compose/host-ssh.yaml)
"${git_ssh[@]}" config --environment | awk -f deploy/check-ssh-ports.awk
"${git_ssh[@]}" --profile https config --format json | jq -e '
    .services.db.ports == null and (.services["gitcrab-web"] |
        (.ports|length)==2 and
        any(.ports[]; .published=="12122" and .target==2222 and .host_ip=="127.0.0.1") and
        any(.ports[]; .published=="13030" and .target==3030 and .host_ip=="127.0.0.1") and
        (.environment | .GITCRAB_TRIAL_SIGNUP==null and .FORGE_SSH_PUBLIC_PORT=="12122" and
            .FORGE_SSH_LISTEN=="0.0.0.0:2222" and .FORGE_PUBLIC_URL=="https://code.example.test"))' >/dev/null
export GITCRAB_SSH_BIND=192.0.2.10 GITCRAB_SSH_PUBLIC_PORT=32022
docker compose --project-directory . --env-file /dev/null -p test -f deploy/compose/hub.yaml -f deploy/compose/hub-ssh.yaml config --format json |
    jq -e '.services.db.ports == null and (.services.app |
        (.ports|length)==2 and .environment.FORGE_SSH_PUBLIC_PORT=="32022" and
        any(.ports[]; .published=="12122" and .target==2222 and .host_ip=="192.0.2.10"))' >/dev/null
for invalid in '' 0 -1 65536 ssh 12122 32022; do
    if DEPLOY_SSH_PORT="$invalid" "${git_ssh[@]}" config --environment |
        awk -f deploy/check-ssh-ports.awk 2>/dev/null; then
        echo 'Accepted an invalid administrative or conflicting Git SSH port' >&2
        exit 1
    fi
done
echo 'Verified the opt-in Git SSH listener, advertised port and administrative separation.'
