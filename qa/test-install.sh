#!/usr/bin/env bash
# Exercise the installer against an isolated Caddy container with no host ports.
set -euo pipefail
cd "$(dirname "$0")/.."
bash -n deploy/install-host.sh
bash -n deploy/open-trial.sh
revision=$(git rev-parse HEAD)
digest="sha256:$(printf '%064d' 1)"
reject() {
    local rc=0
    for script in deploy/install-host.sh deploy/open-trial.sh; do
        rc=0
        bash "$script" "$@" || rc=$?
        [[ $rc == 64 ]]
    done
}
reject main "$digest" code.example.test
reject "$revision" latest code.example.test
reject "$revision" "$digest" 'example.test;id'
reject "$revision" "$digest" 'example..test'
reject "$revision" "$digest" code.example.test code.example.test
reject "$revision" "$digest" code.example.test 'bad;host'
# SSH streams the script on stdin. A child trying to read from stdin must
# receive EOF and leave the commands after it intact.
{
    sed '/^install_release() {$/,$d' deploy/install-host.sh
    printf '%s\n' 'install_release() { cat >/dev/null; }'
    tail -1 deploy/install-host.sh
    printf '%s\n' 'echo still-running'
} | bash -s -- | grep -Fxq still-running

work=$(mktemp -d)
proxy=
cleanup() {
    if [[ -n $proxy ]]; then docker stop --time 2 "$proxy" >/dev/null; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
printf '{\n\tauto_https off\n}\nhttp://old.example.test {\n\trespond "original"\n}\n' > "$work/Caddyfile"
proxy=$(docker run --rm -d --network none -e HTTP_PROXY= -e http_proxy= -e ALL_PROXY= -e all_proxy= -v "$work/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2-alpine)
proxy=${proxy:0:12}
for attempt in {1..15}; do
    if docker exec "$proxy" wget -Y off -qO- http://127.0.0.1:2019/config/ >/dev/null; then break; fi
    sleep 1
done
source deploy/install-host.sh
cp "$work/Caddyfile" "$work/before"
phase='testing proxy validation'
domain=old.example.test
set +e
(set -e; check_proxy)
rc=$?
set -e
[[ $rc != 0 ]]
domain=code.example.test
check_proxy
# Simulate a failure after the reload. Keep the parent cleanup trap separate.
exec 3>&1
attached=false
changed=false
set +e
(
    set -e
    trap finish EXIT
    route
    docker exec "$proxy" wget -Y off -qO- --header 'Host: old.example.test' http://127.0.0.1/ | grep -Fx original
    exit 42
)
rc=$?
set -e
[[ $rc == 42 ]]
cmp "$work/Caddyfile" "$work/before"
docker exec "$proxy" wget -Y off -qO- --header 'Host: old.example.test' http://127.0.0.1/ | grep -Fx original
echo 'Verified invalid parameters, domain conflicts, a live Caddy reload and rollback.'
