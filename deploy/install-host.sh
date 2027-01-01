#!/usr/bin/env bash
# First installation on a host with one existing Caddy container.
set -Eeuo pipefail
umask 077
finish() {
    local rc=$?
    if (( rc )); then
        set +e
        echo "::error::Installation stopped during $phase (exit $rc). Check the private install log on the host." >&3
        if $changed; then
            if cat "$work/original" > "$file" && reload; then
                echo 'Previous Caddy configuration restored.' >&3
            else
                echo 'Manual Caddy recovery required. The original file is in the install directory.' >&3
                exit 1
            fi
        fi
        if $attached; then docker network disconnect gitcrab_edge "$proxy"; fi
    fi
}

reload() {
    docker exec "$proxy" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
}

ready() {
    local sha
    sha=$(curl -fsS --noproxy '*' --max-time 8 -o "$work/ready" -w '%header{x-gitcrab-revision}' \
        "$@") || return 1
    [[ $sha == "$revision" ]] && jq -e '.database == true and .storage == true' "$work/ready"
}

check_proxy() {
    docker inspect "$proxy" | jq -e '.[0] | (.Config.Image | test("(^|/)caddy[:@]")) and
        ([.Config.Env[] | select(test("^(http|all)_proxy=.+";"i"))] | length == 0)' >/dev/null
    file=$(docker inspect "$proxy" | jq -er '.[0].Mounts[] |
        select(.Type=="bind" and .Destination=="/etc/caddy/Caddyfile") | .Source')
    [[ -f $file && ! -L $file ]]
    cp "$file" "$work/original"
    docker exec "$proxy" caddy adapt --config /etc/caddy/Caddyfile --adapter caddyfile | jq -S . > "$work/expected"
    docker exec "$proxy" wget -Y off -qO- http://127.0.0.1:2019/config/ | jq -S . > "$work/live"
    cmp "$work/expected" "$work/live"
    jq -e --arg domain "$domain" '
        [.. | objects | .host? // empty | .[]] as $hosts |
        ($hosts | length > 0) and all($hosts[]; . != $domain and (contains("*")|not))' "$work/live"
    cat "$work/original" > "$work/proposed"
    printf '\n%s {\n\treverse_proxy gitcrab-web:3030\n}\n' "$domain" >> "$work/proposed"
    docker exec -i "$proxy" caddy validate --config - --adapter caddyfile < "$work/proposed"
}

route() {
    # Preserve the inode of the read-only bind mount. Do not overwrite concurrent edits.
    cmp "$file" "$work/original"
    docker exec "$proxy" wget -Y off -qO- http://127.0.0.1:2019/config/ | jq -S . | cmp - "$work/live"
    changed=true
    cat "$work/proposed" > "$file"
    reload
}

previous_login() {
    curl -fsS --noproxy '*' --max-time 10 --resolve "$previous:443:127.0.0.1" \
        "https://$previous/users/sign_in" -o /dev/null
}

# The isolated proxy test sources these functions.
if [[ -n ${BASH_SOURCE[0]:-} && ${BASH_SOURCE[0]} != "$0" ]]; then return 0; fi

install_release() {
    revision=${1:-} digest=${2:-} domain=${3:-}
    [[ ( $# == 3 || $# == 4 ) && $revision =~ ^[0-9a-f]{40}$ && $digest =~ ^sha256:[0-9a-f]{64}$ ]] || exit 64
    [[ $domain =~ ^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$ && $domain != *..* ]] || exit 64
    previous=${4:-}
    if [[ -n $previous ]]; then
        [[ $previous =~ ^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$ && $previous != *..* && $previous != "$domain" ]] || exit 64
    fi
    [[ $EUID == 0 ]] || exit 1

    root=/var/lib/gitcrab-deploy
    release=$root/initial
    config=/etc/gitcrab/host.env
    entry=/usr/local/sbin/gitcrab-deploy
    image=ruthercode/gitcrab@$digest
    work=$(mktemp -d /var/tmp/gitcrab-install.XXXXXXXX)
    # Diagnostics, proxy configuration and addresses stay on the host.
    exec 3>&1 >"$work/install.log" 2>&1
    phase=preflight
    attached=false
    changed=false
    trap finish EXIT
    trap 'exit 1' HUP TERM
    trap 'echo "Failure at line $LINENO" >&2; echo "::error::Installer line $LINENO failed." >&3' ERR

    for command in curl jq openssl git docker ss flock; do command -v "$command"; done
    exec 8>/run/gitcrab-install.lock
    flock -n 8
    if [[ -d $root/initial ]]; then
        # Only finish routing for an already provisioned initial release.
        phase='verifying the staged installation'
        cd "$release"
        [[ -s $config && -x $entry && $(git rev-parse HEAD) == "$revision" ]]
        git diff --quiet "$revision" -- deploy/compose/host.yaml deploy/compose/hub.yaml deploy/gitcrab-deploy
        cmp "$entry" deploy/gitcrab-deploy
        grep -Fxq "GITCRAB_DOMAIN=$domain" "$config"
        printf 'GITCRAB_REVISION=%s\nGITCRAB_DIGEST=%s\n' "$revision" "$digest" | cmp - revision.env
        if [[ -e $root/current || -L $root/current ]]; then [[ $(readlink "$root/current") == "$release" ]]; fi
        echo '::notice::Found the same initial release. Skipping provisioning.' >&3
    else
        for path in "$root" /etc/gitcrab "$entry" /opt/gitcrab/ce-web; do
            [[ ! -e $path && ! -L $path ]]
        done
        names=$(docker ps -a --format '{{.Names}}' && docker volume ls --format '{{.Name}}' && docker network ls --format '{{.Name}}')
        if grep -Eiq '^gitcrab($|[-_])' <<<"$names"; then echo 'Existing GitCrab resources detected.' >&3; exit 1; fi
        listeners=$(ss -H -ltn 'sport = :3030')
        [[ -z $listeners ]]
        (( $(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) >= 1048576 ))
        (( $(df -Pk / | awk 'NR==2 {print $4}') >= 4194304 ))
    fi
    phase='existing proxy validation'
    proxy=$(docker ps --filter publish=443/tcp -q)
    [[ $proxy =~ ^[a-f0-9]{12}$ ]]
    check_proxy
    if [[ -n $previous ]]; then
        jq -e --arg old "$previous" '[.. | objects | .host? // empty | .[]] | index($old) != null' "$work/live"
        previous_login
    fi
    echo '::notice::Verified the current Caddy configuration.' >&3

    if [[ ! -d $release ]]; then
        phase='downloading deployment configuration and images'
        # Sparse checkout keeps the Compose configuration and upgrade command only.
        git clone -q --depth 1 --filter=blob:none --no-checkout https://github.com/git-rust/git-crab.git "$work/checkout"
        cd "$work/checkout"
        git fetch -q --depth 1 --filter=blob:none origin "$revision"
        git sparse-checkout set --no-cone /deploy/compose/{host,hub}.yaml /deploy/gitcrab-deploy
        git checkout -q --detach "$revision"
        [[ $(git rev-parse HEAD) == "$revision" ]]
        docker pull "$image"
        [[ $(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") == "$revision" ]]
        printf 'GITCRAB_REVISION=%s\nGITCRAB_DIGEST=%s\n' "$revision" "$digest" > revision.env
        printf 'GITCRAB_DB_PASSWORD=%s\nGITCRAB_DOMAIN=%s\n' "$(openssl rand -hex 32)" "$domain" > "$work/host.env"
        grep -Eq '^GITCRAB_DB_PASSWORD=[a-f0-9]{64}$' "$work/host.env"
        compose=(docker compose --project-directory . --env-file "$work/host.env" --env-file revision.env
            -p gitcrab -f deploy/compose/host.yaml)
        "${compose[@]}" config --format json | jq -e --arg image "$image" '
            (.services | keys) == ["db","gitcrab-web"] and all(.services[]; .build == null) and
            .services.db.ports == null and .services.db.mem_limit == "335544320" and
            (.services["gitcrab-web"] | .image == $image and .mem_limit == "536870912" and
                (.ports|length) == 1 and .ports[0].host_ip == "127.0.0.1" and .ports[0].published == "3030")'
        "${compose[@]}" pull db

        phase='starting isolated GitCrab'
        mkdir -m 700 /etc/gitcrab "$root"
        mv "$work/host.env" "$config"
        mv "$work/checkout" "$release"
        cd "$release"
        install -o root -g root -m 0755 deploy/gitcrab-deploy "$entry"
        compose=(docker compose --project-directory . --env-file "$config" --env-file revision.env
            -p gitcrab -f deploy/compose/host.yaml)
        "${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 180
    fi
    phase='local readiness'
    compose=(docker compose --project-directory . --env-file "$config" --env-file revision.env
        -p gitcrab -f deploy/compose/host.yaml)
    web=$("${compose[@]}" ps -q gitcrab-web)
    db=$("${compose[@]}" ps -q db)
    [[ -n $web && -n $db ]]
    [[ $(docker inspect -f '{{.Image}}' "$web") == $(docker image inspect -f '{{.Id}}' "$image") ]]
    docker inspect "$web" | jq -e --arg url "FORGE_PUBLIC_URL=https://$domain" '
        .[0] | .State.Health.Status=="healthy" and (.Config.Env | index($url) != null)
        and .HostConfig.Memory == 536870912 and .NetworkSettings.Networks.gitcrab_edge != null'
    docker inspect "$db" | jq -e '.[0] | .State.Health.Status=="healthy" and .HostConfig.Memory == 335544320
        and (.NetworkSettings.Networks | keys)==["gitcrab_default"]'
    ready http://127.0.0.1:3030/health/ready
    # Close self-registration only on an empty installation. Never reset account settings on an active site.
    "${compose[@]}" exec -T --interactive=false db psql -XqAt -U gitcrab -d gitcrab -v ON_ERROR_STOP=1 \
        -c 'UPDATE instance_settings SET signup_enabled=false WHERE singleton AND signup_enabled AND NOT EXISTS (SELECT 1 FROM accounts)' \
        -c 'SELECT signup_enabled FROM instance_settings WHERE singleton' | grep -Fx f
    curl -fsS --noproxy '*' --max-time 8 http://127.0.0.1:3030/users/sign_in > "$work/login"
    grep -q 'data-testid="login-page"' "$work/login"
    if [[ ! -L $root/current ]]; then ln -s "$release" "$root/current"; fi
    echo "::notice::Local database, storage and sign-in passed for $revision." >&3

    phase='proxy routing'
    if ! docker inspect "$proxy" | jq -e '.[0].NetworkSettings.Networks.gitcrab_edge != null'; then
        docker network connect gitcrab_edge "$proxy"
        attached=true
    fi
    docker exec "$proxy" wget -Y off -T 8 -qO- http://gitcrab-web:3030/health/ready | jq -e '.database and .storage'
    route
    phase='TLS and HTTPS verification'
    for attempt in {1..30}; do
        if ready --resolve "$domain:443:127.0.0.1" "https://$domain/health/ready"; then
            if [[ -n $previous ]]; then previous_login; fi
            echo '::notice::Caddy served the expected release and preserved the existing site.' >&3
            docker stats --no-stream --format '::notice::Memory {{.MemUsage}} CPU {{.CPUPerc}}' "$web" "$db" >&3
            echo "Ready $revision" >&3
            exit 0
        fi
        sleep 4
    done
    exit 1
}

# SSH sends this script over stdin. Parse it completely before invoking Docker,
# which otherwise reads later shell commands as interactive input.
install_release "$@" </dev/null
