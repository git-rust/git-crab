# shellcheck shell=bash
# Loaded by tools/e7/run.sh exchange. Only a disposable, synthetic Omnibus is safe.
# All processes share the Linux host's boot clock, including time spent suspended.
e8_clock_ms() {
    LC_ALL=C awk 'NR==1 && $1 ~ /^[0-9]+[.][0-9]+$/ {printf "%.0f\n",$1*1000; ok=1} END{exit !ok}' /proc/uptime
}

# The driver can be newer than the server, but must match across rounds.
e8_check_driver_revision() {
    local driver
    if ! driver=$(git rev-parse --verify 'HEAD^{commit}') || [[ ! $driver =~ ^[0-9a-f]{40}$ ]] ||
        ! jq -es --arg driver "$driver" 'length==1 and .[0].environment.driver_revision==$driver' "$1" >/dev/null; then
        echo 'Round B requires the driver revision recorded in round A.' >&2
        return 1
    fi
}

# Both entry points must verify the server before starting it on a restored copy.
e8_check_recorded_server() {
    jq -es --arg revision "$E8_FORGE_SHA" --arg digest "$1" '
      length==1 and (.[0].environment.forge | .revision==$revision and .sha256==$digest)' "$E8_A" >/dev/null || {
        echo 'The server build differs from round A.' >&2
        return 1
    }
}
e8_check_unchanged_server() {
    local digest
    digest=$(sha256sum < "$FORGE_BIN") || return 1
    [[ ${digest%% *} == "$1" ]] || {
        echo 'The server build changed after preflight.' >&2
        return 1
    }
}

# Match tools/e7/ui.sh. CPU order selects the CE and Forge clients respectively.
e8_ui_clients() {
    local cpus=${E8_BROWSER_CPUS:-}
    if [[ -z $cpus ]]; then
        echo '{"affinity":"inherited","nice_adjustment":0}'
    else
        [[ $cpus =~ ^(0|[1-9][0-9]*),(0|[1-9][0-9]*)$ && ${cpus%,*} != "${cpus#*,}" ]] || return 2
        printf '{"affinity":"per_client","cpus":[%s],"nice_adjustment":10}\n' "$cpus"
    fi
}

e8_check_ui_clients() {
    local clients
    if ! clients=$(e8_ui_clients) || ! jq -es --argjson clients "$clients" \
        'length==1 and .[0].environment.profile.ui_clients==$clients' "$1" >/dev/null; then
        echo 'Round B requires the browser CPU settings recorded in round A.' >&2
        return 1
    fi
}

# Record the clients used for timed API, package and Git requests.
e8_transport_clients() {
    local http ssh
    http=$(curl -q --version) || return 1
    ssh=$(ssh -V 2>&1) || return 1
    jq -ne --arg http "$http" --arg ssh "$ssh" \
        '($http | capture("^curl (?<curl>[^[:space:]]+)")) + ($ssh | capture("^(?<ssh>OpenSSH_[^,[:space:]]+)"))'
}

e8_check_transport_clients() {
    local observed
    if ! observed=$(e8_transport_clients) || ! jq -es --argjson observed "$observed" \
        'length==1 and (.[0].environment.clients | {curl,ssh})==$observed' "$1" >/dev/null; then
        echo 'Round B requires the curl and OpenSSH versions recorded in round A.' >&2
        return 1
    fi
}

e8_prepare() {
    : "${E8_DISPOSABLE_CE_ID:?full ID of the disposable CE container}" "${E8_EXE:?}" "${E8_FORGE_SHA:?}"
    [[ $E8_DISPOSABLE_CE_ID =~ ^[0-9a-f]{64}$ && $E8_FORGE_SHA =~ ^[0-9a-f]{40}$ && -x $E8_EXE ]]
    [[ -f tools/e8/fence.sh && -x $CHROMIUM ]]
    [[ $(docker inspect -f '{{.Id}}' "$E7_CE_CONTAINER") == "$E8_DISPOSABLE_CE_ID" ]]
    [[ $(docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.CpuQuota}} {{.HostConfig.Memory}} {{.HostConfig.CpusetCpus}}' "$E8_DISPOSABLE_CE_ID") == '0 0 0 ' ]]
    local qa_versions ui_clients transport
    transport=$(e8_transport_clients)
    ui_clients=$(e8_ui_clients)
    qa_versions=$(bash tools/e8/qa.sh --versions)
    export E7_CE_CONTAINER=$E8_DISPOSABLE_CE_ID FORGE_REQUIRE_CE_ASSETS=true
    export FORGE_WEBHOOK_LOCAL_ORIGINS=http://127.0.0.1:39623
    local limits=(/sys/fs/cgroup/{cpu.max,memory.max,cpuset.cpus.effective})
    docker exec "$E7_CE_CONTAINER" cat "${limits[@]}" | cmp - <(cat "${limits[@]}")
    # Restrict the stop/start to the tested Omnibus profile, including cleanup after interruption.
    local services=(nginx sshd gitlab-kas gitlab-workhorse puma registry sidekiq gitaly redis logrotate postgresql)
    docker exec "$E7_CE_CONTAINER" gitlab-ctl status | awk -F'[: ]+' '/^run:/{print $2}' |
        sort | diff -u <(printf '%s\n' "${services[@]}" | sort) -
    : "${E8_CHECKPOINT:?new private absolute directory outside the checkout}"
    [[ $E8_CHECKPOINT =~ ^/[a-zA-Z0-9._/-]+$ && ! -e $E8_CHECKPOINT ]]
    case $(realpath -m "$E8_CHECKPOINT")/ in "$PWD/"* ) return 1 ;; esac
    mkdir -m700 "$E8_CHECKPOINT"
    e8_results=$E7_RUN/results
    jq -n --arg image "$(docker inspect -f '{{.Image}}' "$E7_CE_CONTAINER")" --arg driver "$(git rev-parse HEAD)" \
        --arg sha "$E8_FORGE_SHA" --arg digest "$(sha256sum < "$FORGE_BIN" | cut -d' ' -f1)" \
        --argjson transport "$transport" \
        --argjson qa "$qa_versions" --arg git "$(git --version)" --arg lfs "$(git lfs version)" --arg node "$(node --version)" --arg chromium "$("$CHROMIUM" --version)" \
        --arg playwright "$(node -p "require('playwright/package.json').version")" \
        --arg postgres "$(postgres --version)" --arg cpu "$(<"${limits[0]}")" \
        --arg memory "$(<"${limits[1]}")" --arg cpus "$(<"${limits[2]}")" --argjson ui_clients "$ui_clients" \
        '{driver_revision:$driver,ce:{revision:"1d622aeef067af01274e9569ac3760c8c15c7e1d",image:$image,version:"19.6.2"},
          forge:{revision:$sha,sha256:$digest,postgres:$postgres,require_ce_assets:true},
          clients:($transport + {qa:$qa,git:$git,lfs:$lfs,node:$node,chromium:$chromium,playwright:$playwright,
            runner:"19.6.0",registry:"v4.43.0-gitlab"}),
          limits:{cpu_max:$cpu,memory_max:$memory,cpus:$cpus,shared:true},
          profile:{warmups:{api:8,other:2}, repetitions:{api:80,registry:100,other:20},
            ui_clients:$ui_clients,
            concurrency:{api:[1,4],other:1},cache:"warm services, browser HTTP cache disabled",
            projects:4,git:{commits:64,branches:32,file_bytes:8192},payload_bytes:65536}}' > "$e8_results/environment.json"
    e8_stopped=0
    e8_step='setup or paired workload'
    trap e8_exit EXIT
}

e8_api() {
    local expected=$1 role=$2 method=$3 path=$4 status
    shift 4
    if [[ $path != projects && $path != groups && $path != groups/* && $path != todos\?* ]]; then path=projects/$path; fi
    status=$(jq -er --arg role "$role" '"PRIVATE-TOKEN: " + .[$role].token' "$E7_CREDS" |
        curl -qsS --noproxy '*' --cacert "$E7_CA" --max-time 30 --header @- -o "$E7_ROOT/response" \
          -w '%{http_code}' -X "$method" "$E7_BASE/api/v4/$path" "$@")
    if [[ -n ${witness:-} ]]; then echo "$((10#$status))" >> "$witness"; fi
    if [[ $status != "$expected" ]]; then
        echo "Unexpected status $status for $E7_SIDE $method $path, expected $expected" >&2
        return 1
    fi
}

# Both the transfer check and stock QA leave a scheduled project. Verify
# the original path and numeric ID again before requesting permanent removal.
e8_purge_marked_project() {
    local id=$1 path=$2 marked
    [[ $id =~ ^[1-9][0-9]*$ && -n $path ]] || return 1
    e8_api 200 owner GET "$id" || return 1
    marked=$(jq -ser --arg path "$path" --argjson id "$id" '
        select(length==1) | .[0] |
        select(.id==$id and .visibility=="private" and .marked_for_deletion_on!=null and
            (.path_with_namespace==$path or .path_with_namespace==($path+"-deletion_scheduled-"+($id|tostring)))) |
        .path_with_namespace | @uri' "$E7_ROOT/response") || return 1
    e8_api 202 owner DELETE "$id?permanently_remove=true&full_path=$marked" || return 1
    for _ in {1..90}; do
        : >"$E7_ROOT/poll"
        if ! witness="$E7_ROOT/poll" e8_api 200 owner GET "$id" 2>/dev/null; then
            [[ $(<"$E7_ROOT/poll") == 404 ]] || return 1
            break
        fi
        sleep 0.4
    done
    e8_api 404 owner GET "$id"
}

# Write the marker through the real UI project API. A denied update must leave it untouched.
e8_marker() {
    local project marker iid witness=
    project=$(jq -er '.id | tonumber' "$E7_ROOT/ui.json")
    marker="$E7_LABEL-$E7_SIDE"
    e8_api 201 owner POST "$project/issues" --json '{"title":"Origin pending"}'
    iid=$(jq -er '.iid | tonumber' "$E7_ROOT/response")
    for _ in 1 2; do
        e8_api 200 owner PUT "$project/issues/$iid" --json "{\"title\":\"$marker\"}"
        jq -e --arg marker "$marker" '.title==$marker' "$E7_ROOT/response" >/dev/null
    done
    e8_api 404 outsider PUT "$project/issues/$iid" --json '{"title":"Denied"}'
    e8_api 201 owner POST "$project/issues" --json '{"title":"Disposable"}'
    jq -er '.iid | tonumber' "$E7_ROOT/response" > "$E7_ROOT/disposable"
    printf '%s\n' "$iid" > "$E7_ROOT/marker-iid"
}

# Exercise the same temporary issue in both rounds without consuming another IID.
e8_delete_disposable() {
    local project deleted iid marker witness= title=Disposable
    project=$(jq -er '.id | tonumber' "$E7_ROOT/ui.json")
    deleted=$(<"$E7_ROOT/disposable")
    [[ $project =~ ^[1-9][0-9]*$ && $deleted =~ ^[1-9][0-9]*$ ]] || return 1
    if [[ ${E8_REPLAY:-} == 1 ]]; then title='Round B retry'; fi
    e8_api 200 owner GET "$project/issues/$deleted" || return 1
    jq -e --arg title "$title" --argjson iid "$deleted" --argjson project "$project" --slurpfile c "$E7_CREDS" \
        '.iid==$iid and .title==$title and .project_id==$project and .author.username==$c[0].owner.username' \
        "$E7_ROOT/response" >/dev/null || return 1
    e8_api 204 owner DELETE "$project/issues/$deleted"
    e8_api 404 owner GET "$project/issues/$deleted"
    e8_api 200 owner GET "$project/issues"
    if [[ ${E8_REPLAY:-} == 1 ]]; then
        jq -e --argjson iid "$deleted" 'length==2 and all(.[]; .iid!=$iid)' "$E7_ROOT/response" >/dev/null
        printf '%s\n' "$deleted" > "$E7_ROOT/new-deletion"
        return
    fi
    marker="$E7_LABEL-$E7_SIDE"
    iid=$(<"$E7_ROOT/marker-iid")
    jq -e --arg title "$marker" --argjson iid "$iid" --argjson deleted "$deleted" \
        'select(length==2 and all(.[]; .iid!=$deleted)) | map(select(.title==$title and .iid==$iid)) |
        select(length==1) | .[0] | {origin:.title,marker:{id,iid,project_id,deleted:$deleted,retried:true,outsider:404}}' \
        "$E7_ROOT/response" > "$E7_ROOT/marker.json"
}

# Start each independent scenario on both stacks before scheduling the next.
e8_project() {
    local name=$1 passed=true
    echo '{}' > "$E7_ROOT/detail.json"
    if ! bash tools/e8/project.sh "$name" >/dev/null; then passed=false; fi
    jq -s --arg name "$name" --argjson passed "$passed" --slurpfile detail "$E7_ROOT/detail.json" \
      '{($name):({passed:$passed,statuses:.}+$detail[0])}' "$E7_ROOT/statuses" >> "$E7_ROOT/checks.jsonl"
}

e8_batch() {
    local name left right
    for name in $(jq -er --argjson disposable "$1" '
        .supplemental | to_entries[] | select((.value.disposable // false)==$disposable) | .key
    ' tools/e8/coverage.json); do
        (target ce; e8_project "$name") &
        left=$!
        (target forge; e8_project "$name") &
        right=$!
        wait "$left"
        wait "$right"
    done
}

e8_checks() {
    local side
    e8_batch true
    for side in ce forge; do
        target "$side"
        e8_delete_disposable
    done
    e8_batch false
}

e8_source() {
    target "$1"
    client ui capture > "$E7_ROOT/capture.json" || echo null > "$E7_ROOT/capture.json"
    e8_marker
}

e8_reads() (
    set -euo pipefail
    local side=$1 state=$e8_results/$1-state.json
    target "$side"
    "$E8_EXE" --reads "$state" > "$E7_ROOT/reads.json" || {
        # A complete observation with contract failures still belongs in the report.
        [[ $? == 2 ]] || exit 1
    }
    local browser=$E7_ROOT/browser.json
    if ! NODE_EXTRA_CA_CERTS="$E7_CA" node tools/e8/browser.cjs > "$browser" ||
        ! jq -se 'length == 1 and (.[0] | type) == "object"' "$browser" >/dev/null; then
        echo "$side: missing browser evidence" >&2
        echo null > "$browser"
    fi
    local qa=$E7_ROOT/qa.json
    bash tools/e8/qa.sh > "$qa" || {
        [[ $? == 2 ]] || exit 1
        # A failed example still carries the outcomes of its peers.
        if [[ ! -s $qa ]]; then echo null > "$qa"; fi
    }
    jq -e --slurpfile reads "$E7_ROOT/reads.json" --slurpfile browser "$browser" --slurpfile qa "$qa" \
        'select(($reads | length) == 1 and ($reads[0] | type) == "object")
         | select(($qa | length) == 1 and ($qa[0] == null or ($qa[0] | type) == "object"))
         | .reads=$reads[0] | .browser=$browser[0] | .qa=$qa[0]' \
        "$state" > "$E7_ROOT/paired-state.json"
    mv "$E7_ROOT/paired-state.json" "$state"
)

# Collect both role checks outside the timed workloads. Route mismatches are
# recorded for the final verdict. A wrong identity or origin aborts the round.
e8_paired_reads() {
    local left right failed=0
    e8_reads ce &
    left=$!
    e8_reads forge &
    right=$!
    wait "$left" || failed=1
    wait "$right" || failed=1
    return "$failed"
}

# replay.sh records these IDs from the target GETs. Only these three marker
# fields came from the response. The remaining fields describe round A.
e8_restored_ids() {
    jq -ce --slurpfile ui "$E7_ROOT/ui.json" --argjson git "$(<"$E7_ROOT/git/id")" \
      --argjson registry "$(<"$E7_ROOT/registry/project")" --argjson ci "$(<"$E7_ROOT/ci/project")" \
      '{projects:{git:$git,registry:$registry,ci:$ci,ui:$ui[0].id},marker:(.marker|{id,iid,project_id})}' \
      "$E7_ROOT/marker.json"
}

# Read the retained group from A, even when B has also created a new team-b.
# All four private projects belong to the same personal namespace.
e8_namespace_ids() {
    local owner name project current personal= witness=
    owner=$(jq -er '.owner.username | select(test("^[a-zA-Z0-9_-]+$"))' "$E7_CREDS") || return 1
    for name in git registry ci ui; do
        # Replay stores local IDs, which may have changed during conversion.
        case $name in
            git) project=$(<"$E7_ROOT/git/id") || return 1 ;;
            registry|ci) project=$(<"$E7_ROOT/$name/project") || return 1 ;;
            ui) project=$(jq -er .id "$E7_ROOT/ui.json") || return 1 ;;
        esac
        [[ $project =~ ^[1-9][0-9]*$ ]] || return 1
        e8_api 200 owner GET "$owner%2F$E7_LABEL-$name" || return 1
        current=$(jq -ser --arg path "$owner/$E7_LABEL-$name" --arg owner "$owner" --argjson project "$project" '
            select(length==1) | .[0] |
            select(.id==$project and .path_with_namespace==$path and .visibility=="private" and
                   .namespace.kind=="user" and .namespace.full_path==$owner)
            | .namespace.id | select(type=="number" and .>0 and .==floor)' "$E7_ROOT/response") || return 1
        [[ -z $personal || $current == "$personal" ]] || return 1
        personal=$current
    done
    e8_api 200 owner GET groups --get --data-urlencode "search=$E7_LABEL-team" || return 1
    jq -ce --argjson owner "$personal" --arg name "$E7_LABEL-team" '
        map(select(.full_path==($name+"-deletion_scheduled-"+(.id|tostring)))) |
        select(length==1 and .[0].visibility=="private" and .[0].parent_id==null) |
        .[0].id | select(type=="number" and .>0 and .==floor and .!=$owner) |
        {owner:$owner,pending_group:.}' "$E7_ROOT/response"
}

e8_round() {
    local side name namespaces
    node tools/e8/compare-ui.cjs "$E7_RUN/ce" "$E7_RUN/forge" > "$e8_results/ui-comparison.json"
    for side in ce forge; do
        target "$side"
        namespaces=$(e8_namespace_ids) || namespaces=null
        jq -n --slurpfile marker "$E7_ROOT/marker.json" --slurpfile ui "$E7_ROOT/ui.json" \
            --argjson namespaces "$namespaces" \
            --argjson git "$(<"$E7_ROOT/git/id")" --argjson registry "$(<"$E7_ROOT/registry/project")" \
            --argjson ci "$(<"$E7_ROOT/ci/project")" --argjson first "$(<"$E7_ROOT/ci/first")" --argjson last "$(<"$E7_ROOT/ci/last")" \
            --arg artifact "$(sha256sum < "$E7_ROOT/ci/expected" | cut -d' ' -f1)" \
            '$marker[0]+{namespace_ids:$namespaces,projects:{git:$git,registry:$registry,ci:$ci,ui:$ui[0].id},work_item:$ui[0].iid,
              events:($ui[0].cycles*2),pipelines:{first:$first,last:$last,last_artifact_sha256:$artifact}}' > "$E7_ROOT/manifest.json"
        {
            jq -s '{supplemental:add}' "$E7_ROOT/checks.jsonl"
            jq '{capture:.}' "$E7_ROOT/capture.json"
            for name in "${workloads[@]}"; do
                jq -c --arg name "$name" '{($name):.}' "$e8_results/$side-$name.json"
            done
        } | jq -s --slurpfile manifest "$E7_ROOT/manifest.json" 'add + $manifest[0]' > "$e8_results/$side-state.json"
    done
    e8_paired_reads
}

# Preserve all complete client observations when a later operation or transfer fails.
e8_collect() {
    local side phase
    for side in ce forge; do
        if [[ $side == ce && -s $e8_results/ui-comparison.json ]]; then
            jq -c '{ui_comparison:.}' "$e8_results/ui-comparison.json"
        fi
        for phase in warm load; do
            if compgen -G "$e8_results/$side-$phase-*.jsonl" >/dev/null; then
                jq -cs --arg s "$side" --arg phase "$phase" \
                  '{raw:{($s):{($phase):.}}}' "$e8_results/$side-$phase-"*.jsonl
            fi
        done
        for phase in idle load; do
            if [[ -s $e8_results/$side-$phase.json ]]; then
                jq -c --arg s "$side" --arg phase "$phase" \
                    '{resources:{($phase):{($s):.}}}' "$e8_results/$side-$phase.json"
            fi
        done
        if [[ -s $e8_results/$side-state.json ]]; then
            jq -c --arg s "$side" '{state:{($s):.}}' "$e8_results/$side-state.json"
        fi
    done | jq -s 'reduce .[] as $r (null; (. // {}) * $r)'
}

# Snapshot only the benchmark users and personal projects. Compare the effective
# grants separately so a stale authorization or an extra grant fails conversion.
e8_access_snapshot() {
    local source=$1 projects=$2 user id
    shift 2
    while read -r user; do
        "$@" -v username="$user" < scripts/export-account-ssh-keys.sql
    done < <(jq -er '.[].username' "$E7_CE_CREDS") > "$source/keys"
    while read -r id; do
        "$@" -v project_id="$id" < scripts/export-project-protected-branches.sql > "$source/branches-$id"
    done < <(jq -er '.projects[] | tonumber' "${E8_MANIFEST:-$E7_RUN/ce/manifest.json}")
    "$@" -c "SELECT json_build_object(
        'id',m.id,'source_id',m.source_id,'source_type',m.source_type,'user_id',m.user_id,
        'access_level',m.access_level,'state',m.state,'expires_at',m.expires_at,
        'created_at',m.created_at AT TIME ZONE 'UTC',
        'forge_import_restricted',m.type<>'ProjectMember' OR m.requested_at IS NOT NULL
          OR m.invite_token IS NOT NULL OR m.invite_email IS NOT NULL OR m.ldap IS TRUE OR m.override IS TRUE
          OR m.member_role_id IS NOT NULL OR u.state<>'active' OR u.user_type<>0)
        FROM members m JOIN users u ON u.id=m.user_id
        WHERE m.source_type='Project' AND m.source_id IN ($projects) ORDER BY m.id" > "$source/members"
    "$@" -F $'\t' -c "SELECT a.project_id,u.username,a.access_level
        FROM project_authorizations a JOIN users u ON u.id=a.user_id
        WHERE a.project_id IN ($projects) ORDER BY a.project_id,u.username COLLATE \"C\"" > "$source/grants"
}

# Trace archival is asynchronous. Pin every finished log before stopping CE so
# the restored job can be compared whether the bytes were live or archived.
e8_trace_hashes() {
    local project job digest witness=
    target ce
    project=$(jq -er '.projects.ci | tonumber' "$E7_ROOT/manifest.json")
    local expiring
    expiring=$(docker exec -i "$E7_CE_CONTAINER" gitlab-psql -XqAt -v ON_ERROR_STOP=1 \
        -d gitlabhq_production -v project="$project" <<'SQL'
SELECT EXISTS(SELECT FROM p_ci_job_artifacts
    WHERE project_id=:'project' AND file_type IN (1,4) AND expire_at IS NOT NULL);
SQL
    )
    if [[ $expiring == t ]]; then
        docker exec -i "$E7_CE_CONTAINER" gitlab-rails runner - \
            < scripts/export-ci-artifact-locks.rb > "$E7_ROOT/artifact-locks.json"
    else
        [[ $expiring == f ]]
    fi
    e8_api 200 owner GET "$project/jobs?per_page=100"
    jq -er 'select(length>0 and length<100 and all(.[]; .status=="success")) | .[].id' \
        "$E7_ROOT/response" > "$E7_ROOT/trace-jobs"
    while read -r job; do
        [[ $job =~ ^[1-9][0-9]*$ ]]
        e8_api 200 owner GET "$project/jobs/$job/trace"
        [[ -s $E7_ROOT/response ]]
        digest=$(sha256sum < "$E7_ROOT/response")
        printf '%s  %s.log\n' "${digest%% *}" "$job"
    done < "$E7_ROOT/trace-jobs" > "$E7_ROOT/traces.sha256"
}

# Export only the four fixture projects for a conversion attempt after direct interchange.
e8_export() {
    local source=$E8_CHECKPOINT/ce projects ui user registry ci
    mkdir "$source"
    cp "$E7_RUN/ce/traces.sha256" "$source/"
    if [[ -f $E7_RUN/ce/artifact-locks.json ]]; then cp "$E7_RUN/ce/artifact-locks.json" "$source/"; fi
    projects=$(jq -er '.projects | [ .[] | tonumber ] | join(",")' "$E7_RUN/ce/manifest.json")
    ui=$(jq -er '.projects.ui|tonumber' "$E7_RUN/ce/manifest.json")
    ci=$(jq -er '.projects.ci|tonumber' "$E7_RUN/ce/manifest.json")
    registry=$(jq -er '.projects.registry|tonumber' "$E7_RUN/ce/manifest.json")
    local sql=(docker exec -i "$E7_CE_CONTAINER" gitlab-psql -XqAt -v ON_ERROR_STOP=1 -d gitlabhq_production)
    e8_access_snapshot "$source" "$projects" "${sql[@]}"
    while read -r user; do
        "${sql[@]}" -v username="$user" < scripts/export-accounts.sql
    done < <(jq -r '.[].username' "$E7_CE_CREDS") > "$source/accounts"
    "${sql[@]}" -F' ' -c "SELECT project_id,disk_path FROM project_repositories WHERE project_id IN ($projects)" > "$source/repositories"
    "${sql[@]}" -v project_id="$registry" < scripts/export-lfs-manifest.sql > "$source/lfs"
    "${sql[@]}" -v project_id="$ci" < scripts/export-project-ci-history.sql > "$source/pipelines"
    "${sql[@]}" -c "SELECT to_jsonb(i) || jsonb_build_object(
        'created_at',i.created_at AT TIME ZONE 'UTC','updated_at',i.updated_at AT TIME ZONE 'UTC',
        'state', CASE i.state_id WHEN 1 THEN 'opened' WHEN 2 THEN 'closed' END,
        'resource_state_events', coalesce((SELECT jsonb_agg(to_jsonb(e) || jsonb_build_object(
            'state', CASE e.state WHEN 2 THEN 'closed' WHEN 5 THEN 'reopened' END) ORDER BY e.id)
          FROM resource_state_events e WHERE e.issue_id=i.id),'[]'))
        FROM issues i WHERE i.project_id=$ui ORDER BY iid" > "$source/issues"
    chmod 400 "$source"/*
}

e8_fence() {
    local side
    e8_fence_start=$(e8_clock_ms)
    for side in ce forge; do
        target "$side"
        client ci stop
    done
    e8_trace_hashes
    e8_started=$(e8_clock_ms)
    for side in ce forge; do
        stop_child "$E7_RUN/$side/proxy.pid"
        stop_child "$E7_RUN/$side/tcp.pid"
    done
    docker stop "$(<"$E7_RUN/ssh.id")" >/dev/null
    : > "$E7_RUN/ssh.id"
    stop_child "$E7_RUN/forge/forge.pid"
    registry_stop
    e8_stopped=1
    e8_snapshot
}

# The CI hook is removed before the issue hook runs. Its request journal
# disappears with it, but the committed delivery effect remains in the dump.
e8_record_delivery() {
    local kind=$1 project=$2 journal=
    [[ $E7_SIDE == forge && ${E8_PAIRED:-0} == 1 && ${E8_REPLAY:-0} != 1 ]] || return 0
    [[ $kind == issue || $kind == push ]] || return 1
    [[ ! -e $E7_ROOT/$kind.delivery ]] || return 1
    if [[ $kind == issue ]]; then
        journal=$(jq -ceS '.[0].request_data | objects' "$E7_ROOT/response" | sha256sum) || return 1
    fi
    tail -n +2 "$E7_ROOT/receipt" | jq -ces --arg kind "$kind" --argjson project "$project" \
        --arg journal "${journal%% *}" \
        --slurpfile wire "$E7_ROOT/$kind.wire" --slurpfile api "$E7_ROOT/response" '
        select(length==1 and ($wire|length)==1 and ($api|length)==1 and ($api[0]|length)==1) |
        .[0] as $body | $wire[0] as $w | $api[0][0] as $e | $e.request_data as $saved |
        select($body.object_kind==$kind and $saved.object_kind==$kind and
          $body.project.id==$project and $saved.project.id==$project
          and $e.trigger==($kind+"_hooks") and $e.response_status=="200"
          and $w.source_id==$e.request_headers["Idempotency-Key"] and $w.source_id==$e.request_headers["webhook-id"]
          and ($w.source_id|test("^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"))
          and ($w.payload_sha256|test("^[0-9a-f]{64}$"))) |
        if $kind=="issue" then
          select($body.object_attributes.project_id==$project and $body.object_attributes.action=="open" and
                 $body.object_attributes==$saved.object_attributes and
                 ($body.object_attributes.id|type=="number" and .>0 and .==floor)) |
          {object_id:$body.object_attributes.id,commit_sha:null,journal_sha256:$journal}
        else
          select($body.project_id==$project and $saved.project_id==$project and
                 $body.ref=="refs/heads/e8-proof-a" and $saved.ref==$body.ref and
                 $body.before==("0"*40) and $saved.before==$body.before and
                 $body.after==$saved.after and ($body.after|test("^[0-9a-f]{40}$"))) |
          {object_id:$project,commit_sha:$body.after,journal_sha256:null}
        end | .+{object_kind:$e.trigger,source_id:$w.source_id,project_id:$project,payload_sha256:$w.payload_sha256}' \
        > "$E7_ROOT/$kind.delivery.new" || return 1
    mv "$E7_ROOT/$kind.delivery.new" "$E7_ROOT/$kind.delivery"
}

e8_hash_checkpoint() (
    local -a receipts=()
    cd "$E8_CHECKPOINT" || exit 1
    if [[ ${E8_PAIRED:-0} == 1 ]]; then
        jq -ces 'select(length==2 and .[0].object_kind=="issue_hooks" and .[1].object_kind=="push_hooks"
                    and .[0].source_id!=.[1].source_id and .[0].project_id!=.[1].project_id)' \
            "$E7_RUN/forge/issue.delivery" "$E7_RUN/forge/push.delivery" >forge-deliveries.json || exit 1
        chmod 400 forge-deliveries.json
        receipts=(forge-deliveries.json)
    fi
    sha256sum ./*.tar ce/* fence/{queues,watermark} "${receipts[@]}" > SHA256SUMS
)

# A queue's jobs and scores can stay the same while its Redis counters change.
# Bind both manifests to round A before trusting any locally recomputed hashes.
e8_verify_checkpoint() {
    local dir=$1 members
    # An added optional input such as ce/artifact-locks.json would otherwise
    # be consumed even if neither manifest contained a digest for it.
    members=$(
        cd "$dir" || exit 1
        local -a paths=(./*.tar ce/* fence/{queues,watermark})
        if [[ -e forge-deliveries.json || -L forge-deliveries.json ]]; then
            paths+=(forge-deliveries.json)
        fi
        jq -cn --args '$ARGS.positional|sort' "${paths[@]}"
    ) || return 1
    jq -se --argjson members "$members" --rawfile files "$dir/SHA256SUMS" --rawfile sql "$dir/direct/SHA256SUMS" '
        def matches($raw):
            all(.[]; type=="string" and test("^[0-9a-f]{64}$")) and
            ((to_entries|map(.value+"  "+.key)|sort)==($raw|split("\n")|map(select(length>0))|sort));
        select(length==1) | .[0].exchange as $e |
        ($e.checkpoint.sha256 | keys==$members and has("./ce.tar") and has("./forge.tar") and has("./ce-registry.tar")
            and has("fence/queues") and has("fence/watermark") and matches($files)) and
        ({"ce.sql":$e.ce_to_forge.direct.source_sha256,
          "forge.sql":$e.forge_to_ce.direct.source_sha256} | matches($sql))' "$2" >/dev/null || {
        echo 'Checkpoint manifests differ from round A.' >&2
        return 1
    }
    (cd "$dir" && sha256sum --strict --quiet -c SHA256SUMS && cd direct && sha256sum --strict --quiet -c SHA256SUMS)
}

e8_snapshot() {
    local dir=$E8_CHECKPOINT
    bash tools/e8/fence.sh --stop-synthetic "$dir/fence"
    jq -Rse 'split("\n") | map(capture("^(?<key>[a-z_]+) (?<value>[0-9]+)$") | .value |= tonumber) |
        from_entries | select(.pending_authz_events==0 and .ready==(.idle_authz_poller // 0)
          and (.schedule|type)=="number" and (.retry|type)=="number")' "$dir/fence/queues" > "$dir/queue"
    e8_export
    docker exec "$E7_CE_CONTAINER" tar -C /var/opt/gitlab -cf - git-data/repositories \
        gitlab-ci/builds gitlab-rails/shared gitlab-rails/uploads redis/dump.rdb -C /etc/gitlab gitlab-secrets.json > "$dir/ce.tar"
    tar -C "$E7_RUN/forge" -cf "$dir/forge.tar" repos registry/blobs registry/issuer.key
    tar -C "$E7_RUN/ce" -cf "$dir/ce-registry.tar" registry/blobs
    chmod 400 "$dir"/*.tar
    e8_hash_checkpoint
    e8_fenced=$(e8_clock_ms)
}

e8_exchange() {
    local dir=$E8_CHECKPOINT left right
    e8_step='origin markers and source manifests'
    e8_source ce &
    left=$!
    e8_source forge &
    right=$!
    wait "$left"
    wait "$right"
    e8_checks
    e8_round
    e8_step='writer fence and storage checkpoints'
    e8_fence
    e8_probe_copies
}

e8_probe_copies() {
    local dir=$E8_CHECKPOINT
    e8_step='direct interchange on disposable copies'
    forge_env 18452
    CE_CONTAINER=$E7_CE_CONTAINER bash tools/e8/direct.sh "$dir/direct" "$e8_results/direct.json"
    local direct_end converted_end
    direct_end=$(e8_clock_ms)
    e8_step='partial conversion'
    if ! bash tools/e8/convert-ce.sh > "$dir/partial.json" 2> "$dir/conversion.log"; then
        echo '{"error":"subset conversion failed"}' > "$dir/partial.json"
        echo 'See private conversion.log' >&2
    fi
    converted_end=$(e8_clock_ms)
    (cd "$dir" && sha256sum -c SHA256SUMS)
    (cd "$dir/direct" && sha256sum -c SHA256SUMS)
    # A converted subset cannot authorize round B. The isolated converters run after both direct probes.
    jq --slurpfile subset "$dir/partial.json" --slurpfile queue "$dir/queue" --rawfile hashes "$dir/SHA256SUMS" \
       --argjson start "$e8_fence_start" --argjson freeze "$((e8_fenced-e8_started))" --argjson direct "$((direct_end-e8_fenced))" \
       --argjson convert "$((converted_end-direct_end))" '
       .ce_to_forge.converted={passed:false,subset:$subset[0],reason:"Awaiting the full CE fixture converter"} |
       .forge_to_ce.converted={passed:false,reason:"Awaiting the isolated Forge fixture converter"} |
       .checkpoint={attempt:env.E8_PAIR_ID,fence_start_ms:$start,
         freeze_and_storage_ms:$freeze,dump_and_direct_ms:$direct,conversion_ms:$convert,
         ce:$queue[0],sha256:($hashes|split("\n")|map(select(length>0)|split("  "))|map({key:.[1],value:.[0]})|from_entries)} |
       .round_b="blocked before writes"' "$e8_results/direct.json" > "$e8_results/exchange.json"
    e8_step=''
}

e8_exit() {
    local status=$? code=0
    trap - EXIT
    set +e
    if (( e8_stopped )) && [[ ${E8_PAIRED:-0} == 1 ]]; then
        # The next phase rotates the fenced CE instance. Never start the
        # original writers or delete the projects between dump and conversion.
        active=()
    elif (( e8_stopped )); then
        docker exec "$E7_CE_CONTAINER" gitlab-ctl start >/dev/null || code=1
        for _ in {1..180}; do
            curl -qfs --noproxy '*' --max-time 2 http://127.0.0.1:3457/users/sign_in -o /dev/null && break
            sleep 1
        done
        curl -qfs --noproxy '*' --max-time 2 http://127.0.0.1:3457/users/sign_in -o /dev/null || code=1
        edge ce || code=1
        # The local Forge is disposable. Keep its stopped source storage closed after the dump.
        active=(ce)
    fi
    if (( code )); then e8_step='CE recovery failed'; fi
    if (( status )) && [[ -z $e8_step ]]; then e8_step='driver failed'; fi
    if ! e7_cleanup; then
        code=1
        if [[ -z $e8_step ]]; then e8_step='round A cleanup'; fi
    fi
    e8_collect > "$e8_results/a.json" || exit 1
    [[ -s $e8_results/exchange.json ]] || echo '{}' > "$e8_results/exchange.json"
    jq -n --arg error "$e8_step" --arg id "$E7_LABEL" --slurpfile environment "$e8_results/environment.json" \
       --slurpfile round "$e8_results/a.json" --slurpfile exchange "$e8_results/exchange.json" \
       '{run_id:$id,error:$error,environment:$environment[0],rounds:{A:$round[0],B:null},exchange:$exchange[0]}' > "$e8_results/input.json" || exit 1
    "$E8_EXE" "$e8_results/input.json" > "$e8_results/report.json" || code=1
    echo "Exchange report: $e8_results/report.json"
    exit "$code"
}

e8_resume_exit() {
    local rc=$? pid stack
    trap - EXIT
    set +e
    for pid in "${monitors[@]}"; do kill -TERM "$pid" 2>/dev/null; done
    for stack in "${active[@]}"; do target "$stack"; e8_replay_stop || rc=1; done
    if (( running )); then forward replay-stop || rc=1; fi
    e8_bridge_stop || rc=1
    if (( rc )) && [[ -z $step ]]; then step='round B cleanup'; fi
    if [[ -s $e8_results/input.json ]]; then
        e8_collect > "$e8_results/b.json" || exit 1
        jq --arg step "$step" --slurpfile b "$e8_results/b.json" \
          --argjson reads "$reads_verified" --argjson writes "$writes_verified" '
          .error=$step | .rounds.B=$b[0] |
          .exchange.resume += {attempt:env.E8_PAIR_ID,reads_verified_ms:$reads,writes_verified_ms:$writes} |
          .exchange.round_b=(if $step=="" then "completed" else "interrupted" end)' \
          "$e8_results/input.json" > "$e8_results/final.json" || exit 1
        "$E8_EXE" "$e8_results/final.json" > "$e8_results/report.json" || rc=1
    fi
    if [[ -n $step ]]; then echo "Stopped at $step" >&2; fi
    exit "$rc"
}
