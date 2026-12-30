#!/usr/bin/env bash
# Switch only an empty, closed bootstrap installation to public trial mode.
set -Eeuo pipefail
umask 077

database() {
    "${old[@]}" exec -T --interactive=false db psql -XqAt -U gitcrab -d gitcrab -v ON_ERROR_STOP=1 -c "$1"
}

restore() {
    local rc=$?
    if (( rc )); then
        set +e
        echo "::error::Trial setup stopped during $phase (exit $rc)." >&3
        if $switched; then
            if database 'UPDATE instance_settings SET signup_enabled=false WHERE singleton' &&
                "${old[@]}" up -d --no-deps --no-build --pull never --wait --wait-timeout 120 gitcrab-web &&
                ln -sfn "$prior" "$root/current" && unlink "$marker"; then
                echo '::notice::Closed registration and restored the previous web image.' >&3
            else
                echo '::error::Check the trial log on the host. Automatic rollback was incomplete.' >&3
            fi
        fi
    fi
}

verify_trial_base() {
    local prefix=$1
    cmp "${prefix}hub.yaml" deploy/compose/hub.yaml || return 1
    if [[ $prefix == */compose. ]]; then
        # A previous installation can differ only in the relocated extends path.
        sed 's@^      file: deploy/compose/hub\.yaml$@      file: compose.hub.yaml@' deploy/compose/host.yaml |
            cmp - "${prefix}host.yaml"
    else
        cmp "${prefix}host.yaml" deploy/compose/host.yaml
    fi
}

if [[ -n ${BASH_SOURCE[0]:-} && ${BASH_SOURCE[0]} != "$0" ]]; then return 0; fi

open_trial() {
    revision=${1:-} digest=${2:-} domain=${3:-} previous=${4:-}
    [[ ( $# == 3 || $# == 4 ) && $revision =~ ^[0-9a-f]{40}$ && $digest =~ ^sha256:[0-9a-f]{64}$ ]] || exit 64
    [[ $domain =~ ^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$ && $domain != *..* ]] || exit 64
    if [[ -n $previous ]]; then
        [[ $previous =~ ^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$ && $previous != *..* && $previous != "$domain" ]] || exit 64
    fi
    [[ $EUID == 0 ]]
    root=/var/lib/gitcrab-deploy
    config=/etc/gitcrab/host.env
    marker=/etc/gitcrab/public-trial
    prior=$root/initial
    work=$(mktemp -d /var/tmp/gitcrab-trial.XXXXXXXX)
    exec 3>&1 >"$work/trial.log" 2>&1
    phase=preflight
    switched=false
    trap restore EXIT
    trap 'exit 1' HUP TERM
    trap 'echo "::error::Trial setup failed at line $LINENO." >&3' ERR
    exec 8>/run/gitcrab-install.lock 9>"$root/deploy.lock"
    flock -n 8
    flock -n 9
    [[ $(readlink "$root/current") == "$prior" && ! -e $marker && ! -L $marker && ! -e /opt/gitcrab/ce-web ]]
    grep -Fxq "GITCRAB_DOMAIN=$domain" "$config"
    [[ -z $(ss -H -ltn 'sport = :2223') ]]
    prefix=$prior/deploy/compose/
    if [[ ! -f ${prefix}host.yaml ]]; then prefix=$prior/compose.; fi
    old=(docker compose --project-directory "$prior" --env-file "$config" --env-file "$prior/revision.env"
        -p gitcrab -f "${prefix}host.yaml")
    db=$("${old[@]}" ps -q db)
    [[ -n $db && -n $("${old[@]}" ps -q gitcrab-web) ]]
    empty='singleton AND NOT signup_enabled AND can_create_group AND top_level_group_creation_enabled
        AND default_projects_limit>0 AND NOT EXISTS (SELECT FROM accounts)
        AND NOT EXISTS (SELECT FROM account_registrations) AND NOT EXISTS (SELECT FROM projects)'
    [[ $(database "SELECT 1 FROM instance_settings WHERE $empty") == 1 ]]
    echo '::notice::Verified an empty installation with registration closed.' >&3

    phase='checking the published release'
    release=$(mktemp -d "$root/release.XXXXXXXX")
    git clone -q --depth 1 --filter=blob:none --no-checkout https://github.com/git-rust/git-crab.git "$release"
    cd "$release"
    [[ $(git rev-parse HEAD) == "$revision" ]]
    git sparse-checkout set --no-cone /deploy/compose/{host,hub,host-trial}.yaml /deploy/gitcrab-deploy
    git checkout -q --detach "$revision"
    # This operation must be reversible without changing the schema or database service.
    [[ $(git rev-parse HEAD:migrations) == "$(git -C "$prior" rev-parse HEAD:migrations)" ]]
    verify_trial_base "$prefix"
    image=ruthercode/gitcrab@$digest
    docker pull "$image"
    [[ $(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") == "$revision" ]]
    printf 'GITCRAB_REVISION=%s\nGITCRAB_DIGEST=%s\n' "$revision" "$digest" > revision.env
    trial=(docker compose --project-directory . --env-file "$config" --env-file revision.env -p gitcrab
        -f deploy/compose/host.yaml -f deploy/compose/host-trial.yaml)
    "${trial[@]}" config --format json | jq -e --arg image "$image" '
        .services.db.ports == null and (.services["gitcrab-web"] |
            .image==$image and .build==null and .mem_limit=="536870912" and
            (.ports|length)==2 and any(.ports[]; .published=="2223" and .target==2222) and
            any(.ports[]; .published=="3030" and .host_ip=="127.0.0.1") and
            .environment.GITCRAB_TRIAL_SIGNUP=="true")'

    phase='switching only the web container'
    touch "$marker"
    switched=true
    "${trial[@]}" up -d --no-build --pull never --no-deps --wait --wait-timeout 150 gitcrab-web
    [[ $("${trial[@]}" ps -q db) == "$db" ]]
    check() {
        curl -fsS --noproxy '*' --max-time 10 --resolve "$domain:443:127.0.0.1" "https://$domain$1" "${@:2}"
    }
    [[ $(check /health/ready -o "$work/ready" -w '%header{x-gitcrab-revision}') == "$revision" ]]
    jq -e '.database and .storage' "$work/ready"
    if [[ -n $previous ]]; then
        curl -fsS --noproxy '*' --max-time 10 --resolve "$previous:443:127.0.0.1" "https://$previous/users/sign_in" -o /dev/null
    fi
    phase='enabling signup'
    [[ $(database "UPDATE instance_settings SET signup_enabled=true WHERE $empty RETURNING 1") == 1 ]]
    check /users/sign_up -o "$work/form"
    grep -Fq 'data-testid="trial-signup"' "$work/form"
    check /users/sign_in -o "$work/login"
    grep -Fq 'data-testid="register-link"' "$work/login"
    install -o root -g root -m 0755 deploy/gitcrab-deploy /usr/local/sbin/gitcrab-deploy
    ln -sfn "$prior" "$root/previous"
    ln -sfn "$release" "$root/current"
    echo '::notice::Trial signup and HTTPS passed with the original database.' >&3
    echo "Ready $revision" >&3
}
open_trial "$@" </dev/null
