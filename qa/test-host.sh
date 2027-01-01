#!/usr/bin/env bash
# Render the settings without starting services or reading host credentials.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
export GITCRAB_REVISION=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
export GITCRAB_DIGEST="sha256:$(printf '%064d' 1)" FORGE_STOCK_ASSETS_DIR=/opt/gitcrab/ce-web
unset GITCRAB_HTTP_PORT GITCRAB_SSH_BIND GITCRAB_SSH_PUBLIC_PORT
DEPLOY_SSH_PORT=2223

compose_config() {
    env -i PATH="$PATH" HOME="$HOME" DOCKER_HOST=unix:///dev/null \
        GITCRAB_DOMAIN=code.example.test GITCRAB_DB_PASSWORD=fixture \
        GITCRAB_DIGEST="$GITCRAB_DIGEST" GITCRAB_REVISION="$GITCRAB_REVISION" \
        FORGE_STOCK_ASSETS_DIR="$FORGE_STOCK_ASSETS_DIR" GITCRAB_HTTP_PORT="${GITCRAB_HTTP_PORT:-}" \
        GITCRAB_SSH_PORT=12122 DEPLOY_SSH_PORT="$DEPLOY_SSH_PORT" GITCRAB_SSH_BIND="${GITCRAB_SSH_BIND:-}" \
        GITCRAB_SSH_PUBLIC_PORT="${GITCRAB_SSH_PUBLIC_PORT:-}" docker compose --env-file /dev/null "$@"
}

compose=(compose_config --project-directory . -p gitcrab -f deploy/compose/host.yaml)
(
    source deploy/open-trial.sh
    prior=$(mktemp -d)
    trap 'rm -rf -- "$prior"' EXIT
    cp deploy/compose/hub.yaml "$prior/compose.hub.yaml"
    sed 's@file: deploy/compose/hub\.yaml$@file: compose.hub.yaml@' deploy/compose/host.yaml > "$prior/compose.host.yaml"
    verify_trial_base "$prior/compose."
    verify_trial_base deploy/compose/
    compose_config --project-directory "$prior" -p gitcrab -f "$prior/compose.host.yaml" \
        config --format json | jq -S . > "$prior/before.json"
    "${compose[@]}" config --format json | jq -S . | cmp "$prior/before.json" -

    # Keep Compose's implicit project and volume names when -p is omitted.
    mkdir -p "$prior/deploy/compose"
    cp deploy/compose/{host,hub}.yaml "$prior/deploy/compose/"
    for stack in host hub; do
        compose_config -f "$prior/compose.$stack.yaml" config --format json | jq -S . > "$prior/before.json"
        compose_config --project-directory "$prior" -f "$prior/deploy/compose/$stack.yaml" \
            config --format json | jq -S . | cmp "$prior/before.json" -
    done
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

# Compose 2.38 omits false from bind JSON, while 5.8 omits true.
ruby -ryaml - <<'RUBY'
{"host" => "gitcrab-web", "ce" => "app"}.each do |stack, service|
  path = "deploy/compose/#{stack}-assets.yaml"
  mounts = YAML.safe_load(File.read(path)).dig("services", service, "volumes")
  assets = mounts.select { |mount| mount["target"] == "/opt/forge/ce-web" }
  abort "#{path} must disable create_host_path" unless assets.one? && assets.first.dig("bind", "create_host_path") == false
end
RUBY

check_profile() {
    local stack=$1 profile=$2 ui=$3 mode=$4
    local options=(--project-directory . -p gitcrab -f "deploy/compose/$stack.yaml")
    local assets=host-assets
    if [[ $stack == hub ]]; then assets=ce-assets; fi
    if [[ $profile == https ]]; then options+=(--profile https); fi
    if [[ $mode != plain ]]; then options+=(-f "deploy/compose/$stack-$mode.yaml"); fi
    if [[ $ui == ce ]]; then options+=(-f "deploy/compose/$assets.yaml"); fi

    echo "Checking $stack $profile $ui $mode"
    compose_config "${options[@]}" config --quiet
    compose_config "${options[@]}" config --format json |
        jq -e --arg stack "$stack" --arg profile "$profile" --arg ui "$ui" --arg mode "$mode" '
        def ports: [.ports[] | [.target, .published, .host_ip, .protocol]] | sort;
        ($stack == "host") as $host |
        ($mode == "trial") as $trial |
        (if $trial then "2223" elif $mode == "ssh" then "12122" else null end) as $ssh |
        .services as $s |
        (if $host then $s["gitcrab-web"] else $s.app end) as $app |
        $app.environment as $env |
        [$app.volumes[] | select(.target == "/opt/forge/ce-web")] as $assets |
        .name == "gitcrab" and .volumes.database.name == "gitcrab_database" and
        .volumes.repositories.name == "gitcrab_repositories" and
        any($s.db.volumes[]; .source == "database" and .target == "/var/lib/postgresql/data") and
        any($app.volumes[]; .source == "repositories" and .target == "/var/lib/forge/repositories") and
        $s.db.ports == null and ($s.db.networks | keys) == ["default"] and
        $app.build == null and $app.healthcheck.test[-1] == "http://127.0.0.1:3030/health/ready" and
        (if $host then
            $s.db.mem_limit == "335544320" and $app.mem_limit == "536870912" and
            ($app.networks | keys) == ["default","edge"] and
            $env.FORGE_PUBLIC_URL == "https://code.example.test" and
            $env.GITCRAB_REVISION == env.GITCRAB_REVISION and
            $app.image == "ruthercode/gitcrab@" + env.GITCRAB_DIGEST
         else
            ($app.networks | keys) == ["default"] and
            $env.FORGE_PUBLIC_URL == "http://127.0.0.1:3030" and $app.image == "ruthercode/gitcrab:latest"
         end) and
        ($app | ports) == ((if $ssh then [[2222, $ssh, (if $trial then null else "127.0.0.1" end), "tcp"]]
                            else [] end) + [[3030, "3030", "127.0.0.1", "tcp"]]) and
        $env.FORGE_SSH_PUBLIC_PORT == $ssh and
        $env.FORGE_SSH_LISTEN == (if $ssh then "0.0.0.0:2222" else null end) and
        $env.GITCRAB_TRIAL_SIGNUP == (if $trial then "true" else null end) and
        (if $trial then
            $env.FORGE_NPM_ALLOW_PACKAGES_IN_MULTIPLE_PROJECTS == "true" and
            $env.FORGE_PACKAGES_PROTECTED_PACKAGES_DELETE == "true"
         else true end) and
        (if $ui == "ce" then
            $env.FORGE_REQUIRE_CE_ASSETS == "true" and $env.FORGE_STOCK_ASSETS_DIR == "/opt/forge/ce-web" and
            $env.FORGE_GRAVATAR_ENABLED == "false" and
            ($assets | length) == 1 and ($assets[0] | .type == "bind" and .read_only and
                .source == env.FORGE_STOCK_ASSETS_DIR and
                (.bind | type == "object" and (has("create_host_path") == false or .create_host_path == false)))
         else $assets == [] and $env.FORGE_REQUIRE_CE_ASSETS == null and $env.FORGE_STOCK_ASSETS_DIR == null end) and
        (if $profile == "https" then
            .volumes.caddy_data.name == "gitcrab_caddy_data" and ($s.proxy.networks | keys) == ["edge"] and
            (all($s.proxy.environment | .NO_PROXY, .no_proxy; split(",") | index("gitcrab-web") != null)) and
            ($s.proxy | ports) == [[80,"80",null,"tcp"], [443,"443",null,"tcp"]] and
            any($s.proxy.volumes[]; .source == "caddy_data" and .target == "/data") and
            any($s.proxy.volumes[]; (.source | endswith("/deploy/Caddyfile.host")) and .read_only)
         else $s.proxy == null end)' >/dev/null
}

for ui in embedded ce; do
    for mode in plain ssh trial; do
        check_profile host external "$ui" "$mode"
        check_profile host https "$ui" "$mode"
        if [[ $mode != trial ]]; then check_profile hub external "$ui" "$mode"; fi
    done
done

GITCRAB_HTTP_PORT=13030 FORGE_STOCK_ASSETS_DIR=./relative-assets \
    "${compose[@]}" -f deploy/compose/host-assets.yaml config --format json |
    jq -e --arg source "$(pwd -P)/relative-assets" '
        .services["gitcrab-web"] |
        any(.ports[]; .host_ip == "127.0.0.1" and .published == "13030" and .target == 3030) and
        any(.volumes[]; .target == "/opt/forge/ce-web" and .source == $source and .read_only)' >/dev/null
for invalid in main '../bad' 'deadbeef' '11111111111111111111111111111111111111111'; do
    code=0
    printf '%s\n' "$invalid" | bash deploy/gitcrab-deploy 2>/dev/null || code=$?
    [[ $code == 64 ]]
done
echo 'Verified the host and HTTPS configurations and rejected invalid revisions.'

git_ssh=("${compose[@]}" -f deploy/compose/host-ssh.yaml)
"${git_ssh[@]}" config --environment | awk -f deploy/check-ssh-ports.awk
GITCRAB_SSH_BIND=192.0.2.10 GITCRAB_SSH_PUBLIC_PORT=32022
compose_config --project-directory . -p test -f deploy/compose/hub.yaml -f deploy/compose/hub-ssh.yaml config --format json |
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
