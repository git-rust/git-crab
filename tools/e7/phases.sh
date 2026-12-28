# All clients use the same test origin again after cutover, with Forge credentials.
target() {
    export E7_PHASE=$1 E7_SIDE=$1 E7_BASE=$E7_CE_BASE E7_SSH_PORT=18448 E7_RUNNER_BASE=https://127.0.0.1:18458
    if [[ $1 == forge ]]; then
        export E7_BASE=$E7_FORGE_BASE E7_SSH_PORT=18449 E7_RUNNER_BASE=https://127.0.0.1:18459
    elif [[ $1 == switch ]]; then
        export E7_SIDE=forge
    fi
    export E7_ROOT=$E7_RUN/$E7_SIDE
    export E7_CREDS=$E7_ROOT/creds.json
}

client() {
    if [[ $1 == api ]]; then "$E7_EXE" "$2"
    else bash "tools/e7/$1.sh" "$2"; fi
}

prepare() {
    for name in git registry ui ci; do
        echo "prepare $E7_SIDE $name"
        client "$name" prepare
    done
    client ci start
}

samples() {
    local workload=$1
    export E7_ROUND=$2 E7_N=2 E7_WARMUP=0
    if [[ $2 == warm ]]; then E7_WARMUP=1; fi
    if [[ $1 == api ]]; then E7_N=8; fi
    if [[ $2 == load ]]; then
        case $1 in
            api) E7_N=80 ;;
            registry) E7_N=100 ;;
            *) E7_N=20 ;;
        esac
    fi
    echo "$(date -u +%T) $E7_PHASE $2 $1 x $E7_N"
    client "$workload" run > "$E7_RUN/results/$E7_PHASE-$2-$1.jsonl"
}

workloads=(git api registry ui ci)
verify() {
    local name
    for name in "${workloads[@]}"; do
        echo "verify $1 $name"
        client "$name" verify | jq -se 'select(length==1) | .[0]' -S > "$E7_RUN/results/$1-$name.json"
        if [[ -n ${2:-} ]]; then
            diff -u "$E7_RUN/results/$2-$name.json" "$E7_RUN/results/$1-$name.json"
        fi
    done
}

# One clock barrier for both stacks. Keep the faster side in the same window,
# including any background work after its last client exits.
measure() {
    local window=$1 seconds=$2 side
    monitors=()
    rm -f "$E7_RUN"/resources.{start,stop} "$E7_RUN"/{ce,forge}/resources.{ready,ending}
    for side in ce forge; do
        target "$side"
        "$E7_MONITOR" measure "$seconds" > "$E7_RUN/results/$side-$window.partial.json" &
        monitors+=("$!")
    done
    if [[ ${E8_CAPACITY:-0} == 1 ]]; then
        rm -f "$E7_RUN/capacity.ready"
        python3 -B tools/e8/capacity_sample.py --window "$window" > "$E7_RUN/results/capacity-$window.partial.json" &
        monitors+=("$!")
    fi
    resource_barrier ready start
    echo "$(date -u +%T) $window"
    sleep 1
}

resource_barrier() {
    local ready=$1 stamp=$2 pid
    for _ in {1..1200}; do
        for pid in "${monitors[@]}"; do kill -0 "$pid" || return 1; done
        if [[ -s $E7_RUN/ce/resources.$ready && -s $E7_RUN/forge/resources.$ready &&
              ( $ready != ready || ${E8_CAPACITY:-0} != 1 || -s $E7_RUN/capacity.ready ) ]]; then
            echo "$(($(date +%s%3N)+500))" > "$E7_RUN/resources.$stamp"
            return
        fi
        sleep 0.1
    done
    echo "Resource sampler did not reach $stamp" >&2
    return 1
}

# Only promote counters after both monitors finish a complete window. Interrupted
# observations are diagnostic and must stay outside the report input.
finish_window() {
    local window=$1 pid side
    resource_barrier ending stop
    for pid in "${monitors[@]}"; do wait "$pid"; done
    monitors=()
    if [[ $window == partial ]]; then return; fi
    for side in ce forge; do
        mv "$E7_RUN/results/$side-$window.partial.json" "$E7_RUN/results/$side-$window.json"
    done
    if [[ ${E8_CAPACITY:-0} == 1 ]]; then
        mv "$E7_RUN/results/capacity-$window.partial.json" "$E7_RUN/results/capacity-$window.json"
    fi
}

paired() {
    local name ce_pid forge_pid failed
    local -x E7_BARRIER=$E7_RUN/registry-$1
    mkfifo "$E7_BARRIER-ce" "$E7_BARRIER-forge"
    for name in "${workloads[@]}"; do
        failed=0
        (target ce; samples "$name" "$1") &
        ce_pid=$!
        (target forge; samples "$name" "$1") &
        forge_pid=$!
        wait "$ce_pid" || failed=1
        wait "$forge_pid" || failed=1
        if (( failed )); then
            echo "Failed workload $name" >&2
            if [[ $1 == load ]]; then
                kill -USR1 "${monitors[@]}"
                finish_window partial
            fi
            return 1
        fi
    done
}

e7_cleanup() {
    local phase side name pid failed=0
    set +e
    for pid in "${monitors[@]}"; do kill -TERM "$pid" 2>/dev/null; done
    for phase in "${active[@]}"; do
        target "$phase"
        for name in ci git ui registry; do
            if [[ $name == ui && ! -s $E7_ROOT/ui.json ]]; then continue; fi
            if ! client "$name" cleanup; then
                echo "Check cleanup of $phase/$E7_LABEL-$name" >&2
                failed=1
            fi
        done
    done
    stop_child "$E7_RUN/forge/forge.pid"
    for side in ce forge; do
        stop_child "$E7_RUN/$side/proxy.pid"
        stop_child "$E7_RUN/$side/tcp.pid"
    done
    registry_stop
    if [[ -s $E7_RUN/forge/postgres.pid ]]; then pg_ctl -D "$E7_RUN/forge/db" -m fast -w stop || failed=1; fi
    if [[ -s $E7_RUN/ssh.id ]]; then docker stop "$(<"$E7_RUN/ssh.id")" >/dev/null || failed=1; fi
    return "$failed"
}
