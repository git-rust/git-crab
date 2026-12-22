#!/usr/bin/env bash
# Exercise only a fresh GitLab CE reference lab and its Rust gateway.
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
umask 077
work=$(mktemp -d)
project=ce-web-$(openssl rand -hex 8)
unset FORGE_CE_WEB_PORT FORGE_CE_WEB_PUBLIC_URL FORGE_CE_WEB_TRUSTED_PROXY
compose=(docker compose --env-file /dev/null -p "$project" -f deploy/ce-web.compose.yaml)
trap 'echo "CE lab check failed at line $LINENO" >&2' ERR
trap '
    "${compose[@]}" down -v --timeout 30 >&2 || echo "Check remaining project $project" >&2
    rm -rf -- "$work"
' EXIT

# A prebuilt gateway can be reused across runs. Keep deployment defaults intact.
if [[ -n ${CE_WEB_TEST_IMAGE:-} ]]; then
    docker image inspect "$CE_WEB_TEST_IMAGE" >/dev/null
    jq -n --arg image "$CE_WEB_TEST_IMAGE" '{services:{web:{image:$image}}}' >"$work/web.json"
    compose+=(-f "$work/web.json")
else
    "${compose[@]}" build web
fi

gitlab() {
    "${compose[@]}" exec -T gitlab "$@"
}
ready() {
    gitlab curl -q --noproxy '*' -sS -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/-/readiness
}
puma_pid() {
    gitlab gitlab-ctl status puma | sed -nE 's/^run: puma: \(pid ([0-9]+)\).*/\1/p'
}

start() {
    local port=$1 pid code
    local url=http://localhost:$port
    local -a request=(curl -q --noproxy '*' -4 -sS --max-time 20 -w '%{http_code}')
    "${compose[@]}" config --format json | jq -e --arg url "$url" --arg port "$port" '
        .services.gitlab as $ce | .services.web as $web |
        ($ce.ports // [] | length) == 0 and
        $ce.environment.FORGE_CE_WEB_PUBLIC_URL == $url and
        $web.environment.FORGE_CE_WEB_PUBLIC_URL == $url and
        $web.environment.FORGE_CE_WEB_UPSTREAM == "http://gitlab:8080" and
        ($web.ports | length == 1 and .[0].host_ip == "127.0.0.1" and .[0].published == $port)
    ' >/dev/null
    timeout 15m "${compose[@]}" up -d --wait --wait-timeout 720 --no-build
    gitlab bash -ec '
        grep -F "listen *:8080" /var/opt/gitlab/nginx/conf/service_conf/gitlab-rails.conf
        grep -F "tcp://127.0.0.1:8188" /var/opt/gitlab/gitlab-rails/etc/puma.rb
        test -S /var/opt/gitlab/gitlab-rails/sockets/gitlab.socket
        exec 3<>/dev/tcp/127.0.0.1/8188
    '
    pid=$(puma_pid)
    [[ -n $pid && $(ready) == 200 ]]
    # Reuse the same read-only token on the second start to prove the data survived.
    if [[ ! -s "$work/header" ]]; then
        timeout 3m "${compose[@]}" exec -T gitlab gitlab-rails runner - <<'RUBY' | grep '^PRIVATE-TOKEN: .' >"$work/header"
abort if Project.exists?
user = User.find_by_username!('root')
token = user.personal_access_tokens.create!(name: 'Disposable CE lab', scopes: [:read_api], expires_at: Date.current + 2.days)
puts "PRIVATE-TOKEN: #{token.token}"
RUBY
    fi
    code=$("${request[@]}" -H "@$work/header" -o "$work/version" "$url/api/v4/version")
    [[ $code == 200 ]]
    jq -e '.version == "19.6.2" and .revision == "1d622aeef06"' "$work/version" >/dev/null
    code=$("${request[@]}" -o "$work/login" "$url/users/sign_in")
    [[ $code == 200 ]]
    grep -q 'name="user\[password\]"' "$work/login"
    sleep 10
    [[ $(puma_pid) == "$pid" && $(ready) == 200 ]]
    echo "$url: readiness 200, CE 19.6.2 1d622aeef06 200, sign-in 200, stable Puma PID $pid"
}

"${compose[@]}" config --images
start 3443
"${compose[@]}" down --timeout 60
export FORGE_CE_WEB_PORT=3444
start 3444

# Reproduce #33 in the disposable lab. A broken startup for any other reason
# must not count as a successful negative test.
gitlab bash -ec '
    sed -i "s|tcp://127.0.0.1:8188|tcp://127.0.0.1:8080|" /var/opt/gitlab/gitlab-rails/etc/puma.rb
    gitlab-ctl restart puma
'
for _ in {1..60}; do
    if gitlab grep -q EADDRINUSE /var/log/gitlab/puma/{current,puma_stderr.log} && [[ $(ready) == 502 ]]; then
        echo 'Puma on port 8080: address in use, readiness 502 as expected'
        exit 0
    fi
    sleep 2
done
echo 'Expected a bind conflict and HTTP 502 on the NGINX readiness URL' >&2
exit 1
