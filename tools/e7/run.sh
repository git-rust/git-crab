#!/usr/bin/env bash
# Isolated CE only. The optional exchange mode also stops writers and snapshots all fixture data.
set -euo pipefail
umask 077
[[ $# == 0 || ( $# == 1 && $1 == exchange ) ]]
source tools/e7/forge.sh
source tools/e7/registry-service.sh
source tools/e7/phases.sh
source tools/e7/edge.sh

: "${E7_RUN:?fresh absolute directory}" "${E7_CE_CONTAINER:?}" "${E7_CE_CREDS:?}" "${E7_REGISTRY_BIN:?}"
: "${FORGE_BIN:?}" "${FORGE_STOCK_ASSETS_DIR:?}" "${GITLAB_RUNNER:?}" "${E7_EXE:?}"
[[ $E7_RUN =~ ^/[a-zA-Z0-9._/-]+$ && ! -e $E7_RUN && -x $FORGE_BIN && -x $E7_EXE ]]
[[ $(docker port "$E7_CE_CONTAINER" 8080/tcp) == 127.0.0.1:3457 ]]
docker exec "$E7_CE_CONTAINER" cat /opt/gitlab/embedded/service/gitlab-rails/REVISION | grep -q '^1d622aeef06'
[[ $(docker inspect "$E7_CE_CONTAINER" -f '{{.Image}}') == sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831 ]]
[[ $(sha256sum "$GITLAB_RUNNER") == "295f0d264b540286e1d1ede2bd572f890269e2a4977c7a656a3f71280845bc2f "* ]]
"$GITLAB_RUNNER" --version | grep -Eq '^Version: +19\.6\.0$'
E7_LABEL=e7$(openssl rand -hex 4)
export E7_LABEL
export E7_CE_BASE=https://127.0.0.1:18446 E7_FORGE_BASE=https://127.0.0.1:18447
export E7_KEY=$E7_RUN/ca.key E7_CA=$E7_RUN/ca.crt E7_FORGE_HOST_KEY=$E7_RUN/forge/repos/.forge-ssh-host-key
export E7_MONITOR=$E7_RUN/monitor E7_SSH_CONTAINER=e7-test-ssh
export NO_PROXY=127.0.0.1,localhost
mkdir "$E7_RUN"
mkdir "$E7_RUN"/{ce,forge,results}
echo "$E7_LABEL" > "$E7_RUN/label"
cp "$E7_CE_CREDS" "$E7_RUN/ce/creds.json"
edge_prepare

monitors=()
active=()
trap e7_cleanup EXIT
if [[ ${1:-} == exchange ]]; then
    source tools/e8/exchange.sh
    e8_prepare
fi
bash tools/e7/git-ssh.sh > "$E7_RUN/ssh.id"
registry_start
edge_start
init_db
forge_env
create_accounts
launch_forge
read_accounts
for stack in ce forge; do
    target "$stack"
    active+=("$stack")
    prepare
done

paired warm
sleep 5
measure idle 60
finish_window idle
measure load 0
paired load
kill -USR1 "${monitors[@]}"
finish_window load
target ce
verify ce
target forge
verify forge ce
if [[ ${1:-} == exchange ]]; then
    e8_exchange
    exit
fi
client ci stop

# Compute the expected second state on the CE address before moving that address.
target ce
for name in "${workloads[@]}"; do samples "$name" switch; done
verify reference
for name in ci git ui registry; do client "$name" cleanup; done
active=(forge)

echo "$(date -u +%T) switch HTTPS 18446 and SSH 18448"
stop_child "$E7_RUN/ce/proxy.pid"
stop_child "$E7_RUN/forge/proxy.pid"
stop_child "$E7_RUN/forge/forge.pid"
edge switch
export FORGE_PUBLIC_URL=$E7_CE_BASE FORGE_SSH_PUBLIC_PORT=18448 FORGE_REGISTRY_PUBLIC_URL=$E7_CE_BASE
active=(switch)
launch_forge
verify restart ce
client ci start
for name in "${workloads[@]}"; do samples "$name" switch; done
verify switched reference
"$E7_EXE" report > "$E7_RUN/results/report.json"
