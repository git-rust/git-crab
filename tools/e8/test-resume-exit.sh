#!/usr/bin/env bash
# A failing shutdown must survive offline re-evaluation of the round B report.
set -euo pipefail
umask 077
source tools/e8/exchange.sh
root=$(mktemp -d /tmp/e8-resume-exit.XXXXXXXX)
trap 'rm -rf -- "$root"' EXIT
monitors=()
active=()
running=1
reads_verified=null
writes_verified=null
E8_EXE=cat
forward() { [[ $1 == replay-stop && $failure != forward ]]; }
e8_bridge_stop() { [[ $failure != bridge ]]; }

errors=0
check() {
    local failure=$1 step=$2 expected=$3 phase=$4 reason=$5 status=0 e8_results
    e8_results=$(mktemp -d "$root/round.XXXXXXXX")
    echo '{"rounds":{},"exchange":{"resume":{}}}' > "$e8_results/input.json"
    echo '{"observed":true}' > "$e8_results/ce-state.json"
    (trap e8_resume_exit EXIT; [[ -z $step ]]) 2>"$root/stderr" || status=$?
    if [[ $status != "$expected" ]] || ! jq -se --arg phase "$phase" --arg reason "$reason" '
        length == 1 and (.[0] | .rounds.B.state.ce.observed and .exchange.round_b == $phase and .error == $reason)
    ' "$e8_results/report.json" >/dev/null; then
        echo "Unexpected round B status $status for shutdown=$failure step=$step" >&2
        errors=1
    fi
}
check none '' 0 completed ''
check forward '' 1 interrupted 'round B cleanup'
check bridge '' 1 interrupted 'round B cleanup'
check bridge 'inherited edits' 1 interrupted 'inherited edits'
exit "$errors"
