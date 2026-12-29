#!/usr/bin/env bash
# Restore only the benchmark's four private projects from a synthetic CE 19.6.2 checkpoint.
set -euo pipefail
umask 077
: "${E8_OUTPUT:?new private absolute directory}" "${E7_LABEL:?}" "${FORGE_BIN:?}"
[[ $E8_OUTPUT =~ ^/[a-zA-Z0-9._/-]+$ && $E7_LABEL =~ ^e7[a-f0-9]{8}$ ]]
work=$E8_OUTPUT
source=$work/ce
export PGHOST=$work/dbsocket PGPORT=18452 PGUSER=bench PGDATABASE=postgres PGTZ=UTC
export FORGE_LISTEN=127.0.0.1:18558 FORGE_SSH_LISTEN=127.0.0.1:18451
if [[ ${1:-} == controls ]]; then
    export PGPORT=18539 E8_FORGE_REGISTRY_PORT=18540
    export FORGE_LISTEN=127.0.0.1:18537 FORGE_SSH_LISTEN=127.0.0.1:18538
fi
export DATABASE_URL="postgres://bench@localhost:$PGPORT/postgres?host=$PGHOST"
export FORGE_REPOS=$work/repos FORGE_GRAVATAR_ENABLED=false
export E8_URL=http://$FORGE_LISTEN FORGE_WEBHOOK_LOCAL_ORIGINS=http://127.0.0.1:39623
export FORGE_PUBLIC_URL=$E8_URL FORGE_SSH_PUBLIC_PORT=${FORGE_SSH_LISTEN##*:}

ce() { psql -XqAt -v ON_ERROR_STOP=1 "$E8_SOURCE" "$@"; }
target_db() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
# Use integer microseconds so DateStyle changes cannot simulate a restart.
db_start_us() { target_db -c 'SELECT (extract(epoch FROM pg_postmaster_start_time()) * 1000000)::bigint'; }

# Reject unrelated or expanded synthetic workloads before populating staging.
check_profile() {
    local ids=$1 matches
    matches=$(ce -c "SELECT
        (SELECT count(*) FROM issues WHERE project_id IN ($ids))=3
        AND (SELECT count(*) FROM notes WHERE project_id IN ($ids) AND NOT system)=1
        AND (SELECT count(*) FROM merge_requests WHERE target_project_id IN ($ids))=1
        AND NOT EXISTS (SELECT FROM ci_pipeline_schedules WHERE project_id IN ($ids))
        AND NOT EXISTS (SELECT FROM ci_pipeline_schedule_variables WHERE project_id IN ($ids))
        AND NOT EXISTS (SELECT FROM ci_pipeline_schedule_inputs WHERE project_id IN ($ids))
        AND (SELECT count(*) FROM releases WHERE project_id IN ($ids))=1
        AND NOT EXISTS (SELECT FROM release_links)
        AND (SELECT count(*) FROM snippets WHERE project_id IN ($ids))=1
        AND (SELECT count(*) FROM uploads WHERE project_id IN ($ids))=1
        AND NOT EXISTS (SELECT FROM project_group_links WHERE project_id IN ($ids))
        AND (SELECT count(*) FROM web_hooks WHERE project_id IN ($ids))=1
        AND (SELECT count(*) FROM integrations WHERE project_id IN ($ids) AND active)=1
        AND (SELECT count(*) FROM subscriptions WHERE project_id IN ($ids))=1
        AND (SELECT count(*) FROM environments WHERE project_id IN ($ids))=1
        AND NOT EXISTS (SELECT FROM ci_variables)
        AND NOT EXISTS (SELECT FROM ci_triggers)
        AND NOT EXISTS (SELECT FROM ci_group_variables)
        AND (SELECT count(*) FROM boards WHERE project_id IN ($ids))=1")
    [[ $matches == t ]]
}

forward_base() {
    : "${E8_SOURCE:?read-only restored CE SQL database}" "${E8_CHECKPOINT:?}" "${E8_MANIFEST:?}" "${E7_CE_CREDS:?}"
    dir=$E8_CHECKPOINT
    manifest=$E8_MANIFEST
    (cd "$dir" && sha256sum --quiet -c SHA256SUMS && cd direct && sha256sum --quiet -c SHA256SUMS)
    local read_only schema_version
    read_only=$(ce -c 'SHOW transaction_read_only')
    [[ $read_only == on ]]
    schema_version=$(ce -c 'SELECT max(version) FROM schema_migrations')
    [[ $schema_version == 20261112221109 ]]
    jq -e --arg label "$E7_LABEL" '.origin==$label+"-ce" and .marker.project_id==.projects.ui and
        ([.marker.id,.marker.iid,.marker.deleted,.work_item]|all(.[];type=="number" and .>0 and .==floor)) and
        ([.marker.iid,.marker.deleted,.work_item]|unique|length)==3 and
        (.projects | keys==["ci","git","registry","ui"] and ([.[]]|unique|length)==4
        and all(.[];type=="number" and .>0 and .==floor))' "$manifest" >/dev/null
    projects=$(jq -er '.projects | [ .[] | tonumber ] | join(",")' "$manifest")
    check_profile "$projects"
    mkdir -m700 "$work"
    trap 'if (($?)); then failed_stage; fi' EXIT
    mkdir "$PGHOST" "$source"
    openssl rand -hex 24 > "$work/password"
    initdb --no-locale -E UTF8 -D "$work/db" -U bench --auth-host=scram-sha-256 \
        --auth-local=trust --pwfile="$work/password" > "$work/init.log"
    pg_ctl -D "$work/db" -l "$work/pg.log" -o "-h 127.0.0.1 -k $PGHOST -p $PGPORT" -w start >&2
    source tools/e8/exchange.sh
    e8_access_snapshot "$source" "$projects" ce
    while read -r user; do
        ce -v username="$user" -v include_verified_email=true < scripts/export-accounts.sql
    done < <(jq -er '.[].username' "$E7_CE_CREDS") > "$source/accounts"
    jq -se --slurpfile ref "$E7_CE_CREDS" 'map([.id,.username])|sort == ($ref[0]|map([.id,.username])|sort)' "$source/accounts" >/dev/null
    ce -F' ' -c "SELECT p.id,r.disk_path FROM projects p JOIN project_repositories r ON r.project_id=p.id
        JOIN namespaces n ON n.id=p.namespace_id WHERE p.id IN ($projects) AND p.visibility_level=0
        AND n.owner_id=p.creator_id AND n.type='User' AND NOT p.archived" > "$source/repositories"
    [[ $(wc -l < "$source/repositories") == 4 ]]
    cp "$dir/ce/issues" "$source/issues"
    source tools/e8/forward-core.sh
    ce -v project="$(jq -er .projects.ui "$manifest")" -v iid="$(jq -er .marker.iid "$manifest")" \
        -v title="$E7_LABEL-ce" <tools/e8/issue-edit.sql >"$source/edit"
    jq -es --slurpfile m "$manifest" --arg owner "$owner" \
        'length==1 and .[0].issue==$m[0].marker.id and .[0].author==$owner' "$source/edit" >/dev/null
    for _ in 1 2; do
        target_db -v label="$E7_LABEL" -v edit="$(<"$source/edit")" -v write=true <tools/e8/forward-edit.sql
    done
    target_db -v project="$(jq -er .projects.ui "$manifest")" -v issue="$(jq -er .marker.id "$manifest")" \
        -v iid="$(jq -er .marker.iid "$manifest")" <<'SQL' > "$work/marker.json"
SELECT json_build_object('origin',i.title,'events',(SELECT count(*) FROM issue_state_events))
FROM gitlab_issue_imports receipt JOIN issues i ON i.id=receipt.issue_id AND i.project_id=receipt.target_project
WHERE receipt.source_project=:'project' AND receipt.source_issue=:'issue' AND i.iid=:'iid';
SQL
    jq -es --slurpfile m "$manifest" 'length==1 and .[0].origin==$m[0].origin
        and .[0].events==$m[0].events' "$work/marker.json" >/dev/null
    tar -xf "$dir/ce.tar" -C "$work" --no-same-owner gitlab-rails/shared/lfs-objects
    registry=(--owner "$owner" --name "$E7_LABEL-registry")
    "$FORGE_BIN" import-lfs "${registry[@]}" --layout gitlab --source "$work/gitlab-rails/shared/lfs-objects" \
        --manifest "$dir/ce/lfs" >&2
    "$FORGE_BIN" check-lfs "${registry[@]}" >&2
}

issue_credentials() {
    for role in owner developer reporter outsider; do
        user=$(jq -er --arg role "$role" '.[$role].username' "$E7_CE_CREDS")
        "$FORGE_BIN" rotate-token "$user" > "$work/$role.token"
        openssl rand -hex 24 > "$work/$role.password"
        "$FORGE_BIN" set-password "$user" < "$work/$role.password"
        target_db -v who="$user" <<< "SELECT api_id FROM accounts WHERE username=:'who'" > "$work/$role.id"
        jq -en --arg role "$role" --arg user "$user" --slurpfile id "$work/$role.id" \
            --rawfile token "$work/$role.token" --rawfile password "$work/$role.password" \
            'select(($id|length)==1 and ($id[0]|type)=="number") |
             {($role):{username:$user,id:$id[0],token:($token|rtrimstr("\n")),password:($password|rtrimstr("\n"))}}'
    done > "$work/credentials.ndjson"
    jq -se 'add | select(length==4)' "$work/credentials.ndjson" > "$work/credentials.json"
}

api() {
    local role=$1 route=$2 expect=$3 status
    shift 3
    status=$(jq -er --arg role "$role" '"PRIVATE-TOKEN: "+.[$role].token' "$work/credentials.json" |
        curl -q --noproxy '*' -sS --max-time 10 -H @- -o "$work/response" -w '%{http_code}' \
            "$@" "$E8_URL/api/v4/$route")
    if [[ $status != "$expect" ]]; then
        echo "Unexpected status $status for $role $route" >&2
        return 1
    fi
}

start_server() {
    source "$work/registry.env"
    if [[ ${1:-} == replay ]]; then
        FORGE_PUBLIC_URL=https://127.0.0.1:18447
        FORGE_SSH_PUBLIC_PORT=18449
        FORGE_REGISTRY_PUBLIC_URL=$FORGE_PUBLIC_URL
        FORGE_REGISTRY_API_URL=http://127.0.0.1:18457
        DATABASE_URL="postgres://bench:$(<"$work/password")@127.0.0.1:18456/postgres?sslmode=disable"
    else
        (
            unset E8_SOURCE E8_CHECKPOINT E7_CE_CREDS E8_MANIFEST E8_TRACE_SUPPLEMENT
            bash tools/e8/forward-registry.sh start >&2
        )
    fi
    env -i PATH="$PATH" HOME="$HOME" LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
        DATABASE_URL="$DATABASE_URL" FORGE_REPOS="$FORGE_REPOS" FORGE_LISTEN="$FORGE_LISTEN" \
        FORGE_PUBLIC_URL="$FORGE_PUBLIC_URL" FORGE_SSH_LISTEN="$FORGE_SSH_LISTEN" \
        FORGE_SSH_PUBLIC_PORT="$FORGE_SSH_PUBLIC_PORT" FORGE_GRAVATAR_ENABLED=false \
        FORGE_WEBHOOK_LOCAL_ORIGINS="$FORGE_WEBHOOK_LOCAL_ORIGINS" \
        FORGE_STOCK_ASSETS_DIR="${FORGE_STOCK_ASSETS_DIR:?}" FORGE_REQUIRE_CE_ASSETS=true \
        FORGE_REGISTRY_KEY_FILE="$FORGE_REGISTRY_KEY_FILE" FORGE_REGISTRY_CERT_FILE="$FORGE_REGISTRY_CERT_FILE" \
        FORGE_REGISTRY_ISSUER="$FORGE_REGISTRY_ISSUER" FORGE_REGISTRY_PUBLIC_URL="$FORGE_REGISTRY_PUBLIC_URL" \
        FORGE_REGISTRY_API_URL="$FORGE_REGISTRY_API_URL" \
        "$FORGE_BIN" serve >> "$work/server.log" 2>&1 </dev/null &
    local pid=$!
    echo "$pid" > "$work/server.pid"
    for _ in {1..300}; do
        kill -0 "$pid"
        if curl -qsf --noproxy '*' --max-time 1 "$E8_URL/-/readiness" >/dev/null; then
            [[ $(readlink "/proc/$pid/exe") == "$(realpath "$FORGE_BIN")" ]]
            return
        fi
        sleep 0.1
    done
    echo "Target readiness timeout" >&2
    return 1
}

stop_server() {
    local pid
    read -r pid < "$work/server.pid"
    [[ $pid =~ ^[0-9]+$ && $(readlink "/proc/$pid/exe") == "$(realpath "$FORGE_BIN")" ]] || return 1
    grep -Fzxq "FORGE_REPOS=$FORGE_REPOS" "/proc/$pid/environ" || return 1
    kill -TERM "$pid"
    if [[ ${1:-} != replay ]]; then bash tools/e8/forward-registry.sh stop; fi
    for _ in {1..150}; do
        if [[ ! -e /proc/$pid/exe && ( ${1:-} == replay || ! -e /proc/$(<"$work/registries/forge/registry.pid")/exe ) ]]; then
            return
        fi
        sleep 0.1
    done
    return 1
}

stop_db() { pg_ctl -D "$work/db" -m fast -w stop >&2; }
start_db() { pg_ctl -D "$work/db" -l "$work/pg.log" -o "-h 127.0.0.1 -k $PGHOST -p $PGPORT" -w start >&2; }

failed_stage() {
    jq -n '{version:1,reconciled:false,complete:false,failed:"staging"}' > "$work/proof.json"
    if [[ -s $work/server.pid ]]; then stop_server replay || true; fi
    if [[ -s $work/registries/forge/registry.pid ]]; then bash tools/e8/forward-registry.sh stop || true; fi
    if [[ -s $work/db/postmaster.pid ]]; then stop_db || true; fi
}

prepare() {
    forward_base
    issue_credentials
    source tools/e8/revoke-record.sh
    capture_revoked ce ce "$source/revoked-pat"
    restore_revoked forge target_db "$source/revoked-pat"
    source tools/e8/forward-project.sh
    source tools/e8/forward-identity.sh
    forward_identity import
    forward_identity verify
    source tools/e8/forward-relations.sh
    source tools/e8/forward-visits.sh
    source tools/e8/callouts.sh
    callout_rows ce ce > "$source/callouts"
    restore_callouts forge target_db "$source/callouts"
    bash tools/e8/forward-registry.sh import > "$work/distribution.json"
    bash tools/e8/forward-ci.sh import > "$work/history.json"
    source tools/e8/forward-fetches.sh
    replay_ce_fetches true
    replay_ce_fetches false
    sha256sum < "$dir/direct/ce.sql" | cut -d' ' -f1 > "$work/source_sha256"
    cp "$manifest" "$work/manifest.json"
    cp "$dir/ce/lfs" "$work/lfs"
    (cd "$work" && sha256sum ce/{keys,revoked-pat,group,visits,callouts,issues,edit,delivery,reviews,releases,grants,event,attachments,integration,relations,hook} \
        manifest.json lfs source_sha256 expected-keys *.json > SHA256SUMS)
    start_server
    api owner "projects/$ui_id/integrations/external-wiki" 200 -X PUT --json "@$source/integration"
    jq -e --slurpfile config "$source/integration" '.active and .properties==$config[0]' "$work/response" >/dev/null
    local initial_db
    initial_db=$(db_start_us)
    [[ $initial_db =~ ^[1-9][0-9]{0,17}$ ]]
    echo "$initial_db" > "$work/initial-db"
    (cd "$work" && sha256sum initial-db >> SHA256SUMS)
    cp "$work/server.pid" "$work/initial-server"
    cp "$work/registries/forge/registry.pid" "$work/initial-registry"
    stop_server
    stop_db
    touch "$work/prepared"
}

case "$1" in
    import|controls)
        bash tools/e8/require-ce.sh
        [[ ! -e $work && ! -L $work && $(realpath -m "$work")/ != "$PWD/"* ]]
        prepare
        if [[ $1 == controls ]]; then source tools/e8/forward-controls.sh; fi
        ;;
    start)
        [[ -f $work/prepared ]]
        start_db
        start_server
        ;;
    replay-start)
        [[ -f $work/prepared ]]
        start_server replay
        ;;
    replay-stop)
        stop_server replay
        ;;
    verify)
        [[ -f $work/prepared ]]
        unset E8_SOURCE E8_CHECKPOINT E7_CE_CREDS E8_MANIFEST E8_TRACE_SUPPLEMENT
        source tools/e8/forward-verify.sh
        ;;
    stop)
        stop_server
        stop_db
        ;;
    *) exit 2 ;;
esac
