# shellcheck shell=bash
# Shared TLS, HTTPS/SSH edges and measured TCP paths for both rounds.
edge_prepare() {
    openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 1 -subj /CN=127.0.0.1 \
        -addext subjectAltName=IP:127.0.0.1 -keyout "$E7_KEY" -out "$E7_CA" 2>"$E7_RUN/tls.log" || return 1
    rustc --edition 2024 -O tools/e7/resources.rs -o "$E7_MONITOR" || return 1
    chmod 755 "$E7_MONITOR"
}

# Only signal local children of this run.
stop_child() {
    local pid
    [[ -s $1 ]] || return 0
    read -r pid < "$1"
    if [[ $pid =~ ^[1-9][0-9]+$ && -r /proc/$pid/status && $(awk '/^PPid:/{print $2}' "/proc/$pid/status") == "$BASHPID" ]]; then
        kill "$pid" || true
        wait "$pid" || true
    fi
    : > "$1"
}

edge() {
    target "$1"
    node tools/e7/edge.cjs "$1" >> "$E7_ROOT/edge.log" 2>&1 &
    local pid=$! status
    echo "$pid" > "$E7_ROOT/proxy.pid"
    for _ in {1..100}; do
        kill -0 "$pid" || return 1
        # Probe only the local TLS edge. Backends may still be offline.
        if status=$(curl -qs --noproxy '*' --cacert "$E7_CA" --max-time 1 -o /dev/null \
                -H 'Host: edge.invalid' -w '%{http_code}' "$E7_BASE/") && [[ $status == 403 ]]; then return; fi
        sleep 0.1
    done
    return 1
}

edge_start() {
    local stack pid
    for stack in ce forge; do
        edge "$stack" || return 1
        "$E7_MONITOR" proxy > "$E7_ROOT/tcp.log" 2>&1 &
        pid=$!
        echo "$pid" > "$E7_ROOT/tcp.pid"
        for _ in {1..100}; do
            kill -0 "$pid" || return 1
            if [[ -S $E7_ROOT/network.sock ]]; then break; fi
            sleep 0.1
        done
        [[ -S $E7_ROOT/network.sock ]] || return 1
    done
}
