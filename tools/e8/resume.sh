#!/usr/bin/env bash
# Continue a fenced run on its two converted targets. Only the isolated E8 fixture
# is supported. Never call E7's destructive project cleanup on an inherited stack.
set -euo pipefail
umask 077
source tools/e8/bridge.sh
source tools/e8/exchange.sh
source tools/e8/replay.sh
: "${E7_RUN:?fresh private directory}" "${E8_A:?original results/input.json}" "${E8_OUTPUT:?restored Forge}" "${FBASE:?restored CE}"
e8_check_driver_revision "$E8_A"
e8_check_ui_clients "$E8_A"
e8_check_transport_clients "$E8_A"
: "${FORGE_BIN:?}" "${E7_EXE:?}" "${E8_EXE:?}" "${E8_FORGE_SHA:?}" "${GITLAB_RUNNER:?}" "${CHROMIUM:?}"
[[ $E7_RUN =~ ^/[a-zA-Z0-9._/-]+$ && ! -e $E7_RUN && ! -L $E7_RUN && $(realpath -m "$E7_RUN")/ != "$PWD/"* ]]
[[ $E8_FORGE_SHA =~ ^[0-9a-f]{40}$ && -x $FORGE_BIN && -x $E7_EXE && -x $E8_EXE ]]
[[ $(sha256sum "$GITLAB_RUNNER") == "295f0d264b540286e1d1ede2bd572f890269e2a4977c7a656a3f71280845bc2f "* ]]
[[ $(docker inspect -f '{{.Image}}' "$E7_CE_CONTAINER") == sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831 ]]
limits=(/sys/fs/cgroup/{cpu.max,memory.max,cpuset.cpus.effective})
docker exec "$E7_CE_CONTAINER" cat "${limits[@]}" | cmp - <(cat "${limits[@]}")
jq -er '.environment.limits | .cpu_max,.memory_max,.cpus' "$E8_A" | cmp - <(cat "${limits[@]}")
[[ $(docker inspect -f '{{.Image}}' "$E7_CE_CONTAINER") == "$(jq -er .environment.ce.image "$E8_A")" ]]
[[ $(docker exec "$E7_CE_CONTAINER" cat /opt/gitlab/embedded/service/gitlab-rails/REVISION) == 1d622aeef06 ]]
export E8_REPLAY=1 E7_FORGE_HOST_KEY=$E8_OUTPUT/repos/.forge-ssh-host-key
E7_LABEL=$(jq -er 'select(.error=="" and .rounds.B==null) | .run_id' "$E8_A")
export E7_LABEL
[[ $E7_LABEL =~ ^e7[a-f0-9]{8}$ ]]
for dir in "$FBASE" "$E8_OUTPUT"; do
    [[ -O $dir && ! -L $dir && $(stat -c '%a' "$dir") == 700 ]]
    jq -e '.version==1 and .reconciled==true and .restarted and .original_isolated' "$dir/proof.json" >/dev/null
done
mkdir -m700 "$E7_RUN"
mkdir "$E7_RUN"/{ce,forge,results}
jq -e --slurpfile ce "$FBASE/proof.json" --slurpfile forge "$E8_OUTPUT/proof.json" \
    -f tools/e8/reconciliation.jq "$E8_A" > "$E7_RUN/results/reconciliation.json"
cp "$FBASE/creds.json" "$E7_RUN/ce/creds.json"
cp "$E8_OUTPUT/credentials.json" "$E7_RUN/forge/creds.json"
cp "$FBASE/registries/ce/registry.pid" "$E7_RUN/ce/registry.pid"
cp "$E8_OUTPUT/registries/forge/registry.pid" "$E7_RUN/forge/registry.pid"
head -1 "$E8_OUTPUT/db/postmaster.pid" > "$E7_RUN/forge/postgres.pid"
e8_results=$E7_RUN/results
active=()
monitors=()
running=0
reads_verified=null
writes_verified=null
step=bridge

# A separate shell keeps replay-stop restricted to the executable and repository
# directory of this private converted service, even on an interrupted measurement.
forward() { bash tools/e8/forward.sh "$1"; }
launch() {
    forward replay-start
    running=1
    cp "$E8_OUTPUT/server.pid" "$E7_RUN/forge/forge.pid"
}
cleanup_b() {
    local rc=$? pid stack
    trap - EXIT
    set +e
    for pid in "${monitors[@]}"; do kill -TERM "$pid" 2>/dev/null; done
    for stack in "${active[@]}"; do target "$stack"; e8_replay_stop || rc=1; done
    if (( running )); then forward replay-stop || rc=1; fi
    e8_bridge_stop || rc=1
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
trap cleanup_b EXIT

read_target() {
    local src=$1 dst=$2 plan=$3 key ok client=false origin= namespaces=null ids=null
    target "$dst"
    jq -e --arg src "$src" '.rounds.A.state[$src]' "$E8_A" > "$E7_ROOT/baseline"
    if e8_replay_read "$E7_ROOT/baseline"; then
        client=true
        origin=$(<"$E7_ROOT/inherited")
        ids=$(e8_restored_ids) || ids=null
        namespaces=$(e8_namespace_ids) || namespaces=null
    fi
    : > "$E7_ROOT/reads"
    for key in delivery projects issues wiki snippets boards merge_request release membership protected_ref environment ci_schedules lfs ci_settings notifications integration; do
        ok=false
        if bash tools/e8/inherited.sh "$key"; then ok=true; else echo "Failed read $dst/$key" >&2; fi
        jq -nc --arg key "$key" --argjson ok "$ok" '{($key):$ok}' >> "$E7_ROOT/reads"
    done
    jq -s --argjson client "$client" --argjson namespaces "$namespaces" --argjson ids "$ids" --arg origin "$origin" \
      --slurpfile proof "$plan" --slurpfile a "$E7_ROOT/baseline" '
      $proof[0] as $p | {converted:($p|{version,source_sha256,origin,checks,complete,
        single_checkpoint:(if has("single_checkpoint") then .single_checkpoint else .complete end),passed:.reconciled}),
      proof:{expected:$a[0].origin,observed:$origin,namespace_ids:$namespaces,
        projects:$ids.projects,marker:$ids.marker,
        restarted:$p.restarted,original_isolated:$p.original_isolated,
        reads:add,client_verified:$client,manifest_equal:($p.reconciled and $client and (add|all(.==true)))}}' \
        "$E7_ROOT/reads" > "$E7_ROOT/evidence"
}

e8_bridge_start
launch
step='inherited reads'
read_target ce forge "$E8_OUTPUT/proof.json" &
left=$!
read_target forge ce "$FBASE/proof.json" &
right=$!
wait "$left"
wait "$right"
jq --slurpfile ce "$E7_RUN/ce/evidence" --slurpfile forge "$E7_RUN/forge/evidence" \
   --slurpfile receipts "$e8_results/reconciliation.json" \
   --arg rev "$E8_FORGE_SHA" --arg digest "$(sha256sum < "$FORGE_BIN" | cut -d' ' -f1)" --arg driver "$(git rev-parse HEAD)" '
    .exchange.reconciliation=$receipts[0] |
    .exchange.resume={forge_revision:$rev,forge_sha256:$digest,driver_revision:$driver,
        conversion_and_restart_ms:(env.E8_CONVERSION_MS | if .==null then null else tonumber end)} |
    .exchange.ce_to_forge.initial_conversion=.exchange.ce_to_forge.converted |
    .exchange.forge_to_ce.initial_conversion=.exchange.forge_to_ce.converted |
    .exchange.ce_to_forge += $forge[0] | .exchange.forge_to_ce += $ce[0]' "$E8_A" > "$e8_results/input.json"
"$E8_EXE" --preflight "$e8_results/input.json" > "$E7_RUN/admitted.json"
reads_verified=$(e8_clock_ms)
step='runner and key enrollment'
for stack in ce forge; do
    target "$stack"
    active+=("$stack")
    e8_replay_start
done
step='inherited edits'
for stack in ce forge; do target "$stack"; bash tools/e8/inherited.sh edit; done
writes_verified=$(e8_clock_ms)
step=warm
paired warm
sleep 5
step=idle
measure idle 60
finish_window idle
step=load
measure load 0
paired load
kill -USR1 "${monitors[@]}"
finish_window load
step=verification
target ce
verify ce
target forge
verify forge ce
for stack in ce forge; do
    target "$stack"
    client ui capture > "$E7_ROOT/capture.json"
    bash tools/e8/inherited.sh fresh
    e8_replay_stop
done
active=()
step='additional scenarios'
e8_checks
e8_round
step='restart and durable reads'
forward replay-stop
running=0
CE_REVERSE_CONTAINER=$E7_CE_CONTAINER CE_REVERSE_URL=http://127.0.0.1:$E8_CE_HTTP_PORT \
    bash tools/e8/reverse/restart.sh after
launch
for stack in ce forge; do
    target "$stack"
    # The public CE listener can return 404 on /-/readiness even when Puma is ready.
    # Exercise the inherited identity over the same HTTPS path as the clients.
    ready=0
    for _ in {1..60}; do
        if jq -er '.owner.token | select(length>0) | "PRIVATE-TOKEN: "+.' "$E7_CREDS" |
            curl -qfs --noproxy '*' --cacert "$E7_CA" --max-time 5 --header @- "$E7_BASE/api/v4/user" |
            jq -e --slurpfile c "$E7_CREDS" '.id==($c[0].owner.id|tonumber) and .username==$c[0].owner.username' >/dev/null; then
            ready=1
            break
        fi
        sleep 1
    done
    [[ $ready == 1 ]]
    bash tools/e8/inherited.sh durable
    bash tools/e8/inherited.sh post_restart
    jq --argjson iid "$(<"$E7_ROOT/new-deletion")" '.+{durable_edit:true,durable_delete:true,new_deleted_iid:$iid,delivery_count:1}' "$e8_results/$stack-state.json" > "$E7_ROOT/durable"
    mv "$E7_ROOT/durable" "$e8_results/$stack-state.json"
done
step=''
