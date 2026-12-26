#!/usr/bin/env bash
# A failed workload retains both observations without giving the evaluator a load window.
set -euo pipefail
umask 077
source tools/e7/phases.sh
source tools/e8/exchange.sh
E7_RUN=$(mktemp -d)
export E7_RUN E7_CE_BASE=http://ce.test E7_FORGE_BASE=http://forge.test
e8_results=$E7_RUN/results
mkdir "$E7_RUN"/{ce,forge,results}
monitors=()
cleanup() {
    for pid in "${monitors[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
    rm -rf "$E7_RUN"
}
trap cleanup EXIT
E7_MONITOR=$E7_RUN/monitor
cat >"$E7_MONITOR" <<'MONITOR'
#!/usr/bin/env bash
set -eu
done=0
trap 'done=1' USR1
echo ready > "$E7_ROOT/resources.ready"
while [[ $done == 0 && $2 == 0 ]]; do sleep 0.02; done
echo ending > "$E7_ROOT/resources.ending"
while [[ ! -s $E7_RUN/resources.stop ]]; do sleep 0.02; done
echo '{"cpu_ms":42}'
MONITOR
chmod 700 "$E7_MONITOR"
workloads=(ui ci)
client() {
    [[ $1 == ui ]] || touch "$E7_RUN/unexpected"
    echo '{"op":"ui.issue.open","ok":false}'
    [[ $E7_SIDE == ce ]]
}
measure idle 60
finish_window idle
measure load 0
rc=0
paired load || rc=$?
[[ $rc == 1 && ${#monitors[@]} == 0 && ! -e $E7_RUN/unexpected ]]
for side in ce forge; do
    jq -e '.cpu_ms==42' "$e8_results/$side-load.partial.json" >/dev/null
    [[ ! -e $e8_results/$side-load.json ]]
done
if [[ ${E8_CAPACITY:-0} == 1 ]]; then
    [[ -s $e8_results/capacity-idle.json && -s $e8_results/capacity-load.partial.json ]]
    [[ ! -e $e8_results/capacity-load.json ]]
fi
e8_collect | jq -e '.resources.idle.ce.cpu_ms==42 and .resources.idle.forge.cpu_ms==42 and
    .resources.load==null and .raw.ce.load[0].ok==false and .raw.forge.load[0].ok==false'
measure load 0
kill -USR1 "${monitors[@]}"
finish_window load
e8_collect | jq -e '.resources.load.ce.cpu_ms==42 and .resources.load.forge.cpu_ms==42'
if [[ ${E8_CAPACITY:-0} == 1 ]]; then
    [[ -s $e8_results/capacity-load.json && ! -e $e8_results/capacity-load.partial.json ]]
fi
