#!/usr/bin/env bash
# Source once as bench from the clean GitCrab checkout.
set -euo pipefail
umask 077
[[ $EUID != 0 && $LAB == /* && -d $LAB && -O $LAB && ! -L $LAB && $(stat -c %a "$LAB") == 700 ]]
case $MODE in smoke|compatibility|performance|full) ;; *) return 2 ;; esac
export PATH="/usr/lib/postgresql/17/bin:$PATH"
[[ $(postgres --version) == 'postgres (PostgreSQL) 17.'* ]]
[[ $MODE != smoke ]] || return 0

bench_fetch() {
    curl -q --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 300 "$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | sha256sum --check
}

bench_module() {
    local archive=$LAB/clients/$1.tgz
    bench_fetch "https://registry.npmjs.org/$1/-/$1-$2.tgz" "$archive" "$3"
    mkdir "$NODE_PATH/$1"
    tar -xf "$archive" --strip-components=1 -C "$NODE_PATH/$1"
}

bench_clients() {
    local root=$LAB/clients channel chrome=159.0.8154.112
    mkdir "$root"
    # E7 builds its resource monitor here even when the server was built in Actions.
    export CARGO_HOME=$root/cargo RUSTUP_HOME=$root/rustup
    export PATH="$CARGO_HOME/bin:$PATH"
    bench_fetch https://static.rust-lang.org/rustup/archive/1.28.2/x86_64-unknown-linux-gnu/rustup-init \
        "$root/rustup-init" 20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c
    chmod 700 "$root/rustup-init"
    "$root/rustup-init" -y --no-modify-path --default-toolchain none
    channel=$(python3 -c 'import tomllib; print(tomllib.load(open("rust-toolchain.toml", "rb"))["toolchain"]["channel"])')
    [[ $channel =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
    rustup toolchain install "$channel" --profile minimal --component clippy --component rustfmt --no-self-update
    ./scripts/doctor server
    [[ $MODE != compatibility ]] || return 0

    mkdir "$root/bin" "$root/node" "$root/node_modules" "$root/redis"
    export PATH="$root/bin:$root/node/bin:$PATH" NODE_PATH=$root/node_modules
    export GITLAB_RUNNER=$root/bin/gitlab-runner CHROMIUM=/usr/bin/google-chrome
    bench_fetch https://gitlab-runner-downloads.s3.amazonaws.com/v19.6.0/binaries/gitlab-runner-linux-amd64 \
        "$GITLAB_RUNNER" 295f0d264b540286e1d1ede2bd572f890269e2a4977c7a656a3f71280845bc2f
    chmod 700 "$GITLAB_RUNNER"
    bench_fetch https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.xz \
        "$root/node.tar.xz" e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
    tar -xf "$root/node.tar.xz" --strip-components=1 -C "$root/node"
    bench_module playwright 1.66.1 572dae9215ae554dcb8356ca57ca636766ca7968bf0acee666156c06dc2af1c2
    bench_module playwright-core 1.66.1 278b23535e0c0047aba3e773dc6733320afcc029d045664ee56b6e0d272ec743
    bench_module pngjs 7.0.0 c4b71873d48a692dd5eeb1dcb62185c7aafe40f2180c7cc7f30ec71e89a080be
    bench_module graphql 16.11.0 7e34f9274fdf64549b08d23ab7480afbe47add16974de698cd387a36b09db1f6
    export E8_GRAPHQL_MODULE=$NODE_PATH/graphql
    node -e 'require("playwright"); require("pngjs"); require(process.env.E8_GRAPHQL_MODULE)'

    # Read the fenced CE Redis dump with 7.2 without installing a persistent daemon.
    bench_fetch https://codeload.github.com/redis/redis/tar.gz/refs/tags/7.2.17 \
        "$root/redis.tar.gz" c4a315a3ab32d864624605a7faf70df906f05a186054bfb84997c78440660748
    tar -xf "$root/redis.tar.gz" --strip-components=1 -C "$root/redis"
    make -C "$root/redis/src" -j3 MALLOC=libc redis-server redis-cli > "$root/redis-build.log" 2>&1
    install -m 700 "$root/redis/src/"{redis-server,redis-cli} "$root/bin"

    bench_fetch "https://storage.googleapis.com/chrome-for-testing-public/$chrome/linux64/chromedriver-linux64.zip" \
        "$root/driver.zip" 98c73c3882ea75f7783d6e746ce5e9d03e81132a28c40394e68a52859acd9fa2
    unzip -qj "$root/driver.zip" chromedriver-linux64/chromedriver -d "$root/bin"
    [[ $("$CHROMIUM" --version) == "Google Chrome $chrome"* && $(chromedriver --version) == "ChromeDriver $chrome "* ]]
    RUNNER_TEMP="$root" QA_BROWSER=chrome bash deploy/prepare-ce-qa.sh native
    export CE_CHECKOUT=$root/paired-native/source BUNDLE_PATH=$root/paired-native/gems
    export PATH="$root/paired-native/ruby/bin:$PATH"
    export NATIVE_QA_RUBY=$root/paired-native/ruby/bin/ruby NATIVE_QA_BUNDLE=$root/paired-native/ruby/bin/bundle
}

bench_clients
unset -f bench_clients bench_module bench_fetch
