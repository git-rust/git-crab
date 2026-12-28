#!/usr/bin/env bash
# A alone returns 1 even on success. The paired driver also needs a clean input.json.
set -euo pipefail
umask 077
source tools/e7/phases.sh
source tools/e7/edge.sh
source tools/e7/registry-service.sh
source tools/e8/exchange.sh
root=$(mktemp -d /tmp/e8-exchange-exit.XXXXXXXX)
trap 'rm -rf -- "$root"' EXIT
monitors=()
active=(ce forge)
e8_stopped=1
E7_LABEL=e712345678
E7_CE_CONTAINER=fixture
E7_CA=fixture
E7_CE_BASE=https://ce.invalid
E8_EXE=evaluate
evaluate() { cat "$1"; return 1; }
pg_ctl() { [[ $* == "-D $E7_RUN/forge/db -m fast -w stop" && $failure != postgres ]]; }
docker() { [[ $failure != restart ]]; }
# Exercise the TLS readiness probe without starting a listener or sending signals.
node() { :; }
kill() { [[ $1 == -0 && $failure != edge ]]; }
sleep() { :; }
curl() {
    if [[ $* == *'Host: edge.invalid'* ]]; then
        echo 403
        [[ $failure != transfer ]] || return 18
        if [[ $failure == retry && ! -e $E7_RUN/retry ]]; then
            touch "$E7_RUN/retry"
            return 18
        fi
    else
        [[ $failure != connection ]]
    fi
}
client() { [[ $E8_PAIRED == 0 && $failure != client ]]; }

errors=0
check() {
    local failure=$1 E8_PAIRED=$2 e8_step=$3 expected=$4 status=0 E7_RUN e8_results
    E7_RUN=$(mktemp -d "$root/a.XXXXXXXX")
    e8_results=$E7_RUN/results
    mkdir "$E7_RUN"/{ce,forge,results}
    echo 1 > "$E7_RUN/forge/postgres.pid"
    : > "$E7_RUN/ssh.id"
    echo '{}' > "$e8_results/environment.json"
    echo '{"observed":true}' > "$e8_results/ce-state.json"
    (trap e8_exit EXIT; [[ -z $e8_step ]]) >"$root/out" 2>"$root/stderr" || status=$?
    if [[ $status != 1 ]] || ! jq -se --arg expected "$expected" '
        length == 1 and (.[0] | .rounds.A.state.ce.observed and .rounds.B == null and .error == $expected)
    ' "$e8_results/input.json" >/dev/null; then
        echo "Unexpected round A result for $failure (paired=$E8_PAIRED step=$e8_step)" >&2
        errors=1
    fi
}
check none 1 '' ''
check postgres 1 '' 'round A cleanup'
check postgres 1 'partial conversion' 'partial conversion'
check none 0 '' ''
check client 0 '' 'round A cleanup'
check retry 0 '' ''
for failure in restart connection edge transfer; do check "$failure" 0 '' 'CE recovery failed'; done
exit "$errors"
