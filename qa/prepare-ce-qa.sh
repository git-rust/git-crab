#!/usr/bin/env bash
# Dependency phase only. Never run this script inside the live CE lab.

checkout_qa() {
    local pin=1d622aeef067af01274e9569ac3760c8c15c7e1d
    local upstream
    export GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1
    git init -q "$root/source"
    upstream=(git -C "$root/source")
    "${upstream[@]}" remote add origin https://gitlab.com/gitlab-org/gitlab-foss.git
    if [[ $profile == e2e ]]; then
        "${upstream[@]}" fetch -q --depth=1 --no-tags --filter=blob:none origin "$pin"
    else
        # Paired drivers clone locally after upstream access is disabled.
        "${upstream[@]}" fetch -q --depth=1 --no-tags origin "$pin"
    fi
    if [[ $profile != design ]]; then
        "${upstream[@]}" sparse-checkout set qa config gems lib spec/fixtures/api/schemas
    fi
    "${upstream[@]}" checkout -q --detach "$pin"
    "${upstream[@]}" remote remove origin
    [[ $("${upstream[@]}" rev-parse HEAD) == "$pin" ]] || exit 1
}

build_qa_ruby() {
    local checksum=6f32ad662baafc228d12030dbcd284f83b034dd4337b300dc84ac74d11a1eb68
    local archive=ruby-$ruby_version.tar.xz
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 180 \
        "https://cache.ruby-lang.org/pub/ruby/${ruby_version%.*}/$archive" -o "$archive"
    printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check
    tar -xf "$archive"
    (
        cd "ruby-$ruby_version"
        ./configure --prefix="$root/ruby" --disable-install-doc --disable-yjit
        make -j 3
        make install
    ) > build.log 2>&1
    export PATH="$root/ruby/bin:$PATH"
    [[ $(ruby -e 'print RUBY_VERSION') == "$ruby_version" ]] || exit 1
    gem install --no-document --clear-sources --source https://rubygems.org bundler --version "$bundler"
}

prepare_qa_bundle() {
    local version_file=source/.ruby-version upstream_ruby installed_bundler changes
    cd "$root"
    if [[ -f source/qa/.ruby-version ]]; then version_file=source/qa/.ruby-version; fi
    upstream_ruby=$(<"$version_file")
    [[ ${upstream_ruby#ruby-} == "$ruby_version" ]] || exit 1
    [[ $(awk '/^BUNDLED WITH$/ {getline; print $1}' source/qa/Gemfile.lock) == "$bundler" ]] || exit 1

    if [[ $profile == e2e && $(ruby -e 'print RUBY_VERSION' 2>/dev/null) == "$ruby_version" &&
          $(bundle --version 2>/dev/null) == "$bundler" ]]; then
        mkdir -p "$root/ruby/bin"
        ln -s "$(type -P ruby)" "$root/ruby/bin/ruby"
        ln -s "$(type -P bundle)" "$root/ruby/bin/bundle"
        export PATH="$root/ruby/bin:$PATH"
    else
        build_qa_ruby
    fi
    if [[ $profile != e2e ]]; then
        gem install --no-document --clear-sources --source https://rubygems.org json_schemer --version 2.4.0
        ruby -e 'gem "json_schemer", "=2.4.0"; require "json_schemer"'
    fi
    cd source/qa
    export BUNDLE_FROZEN=true BUNDLE_PATH="$root/gems" BUNDLE_GEMFILE="$PWD/Gemfile"
    if [[ $profile != e2e ]] || ! bundle check >/dev/null 2>&1; then
        bundle "_${bundler}_" install --jobs 3 --retry 2
        bundle check
    fi
    # Bundler 4 reports only the version number for --version.
    installed_bundler=$(bundle --version)
    if [[ $installed_bundler != "$bundler" ]]; then
        printf 'Expected Bundler %s from the pinned QA lockfile.\n' "$bundler" >&2
        exit 1
    fi
    changes=$(git status --porcelain --untracked-files=no)
    [[ -z $changes ]] || exit 1
}

prepare_qa_driver() {
    local path info chrome version firefox gecko
    # Record the verified driver for this profile. Only Firefox sets a service path.
    path=$(type -P "$driver" || true)
    if [[ -z $path && $directory == /* ]]; then path=$directory/$driver; fi
    [[ $path == /* && -f $path && -x $path ]] || exit 1
    ln -s "$path" "$root/$driver"
    if [[ $browser == chrome ]]; then
        # Keep ChromeDriver on PATH for Selenium Manager in offline mode.
        if ! command -v chromedriver >/dev/null; then
            ln -s "$path" "$root/ruby/bin/chromedriver"
        fi
        if [[ $profile == e2e ]] && ! type -P google-chrome >/dev/null; then
            local chromium
            chromium=$(type -P chromium || type -P chromium-browser)
            info=$("$chromium" --version 2>/dev/null)
            [[ $info =~ ^Chromium\ ([0-9]+(\.[0-9]+){3})([[:space:]]|$) ]] || exit 1
        else
            info=$(google-chrome --version 2>/dev/null)
            [[ $info =~ ^Google\ Chrome\ ([0-9]+(\.[0-9]+){3})[[:space:]]*$ ]] ||
                [[ $profile == e2e && $info =~ ^Google\ Chrome\ for\ Testing\ ([0-9]+(\.[0-9]+){3})[[:space:]]*$ ]] || exit 1
        fi
        chrome=${BASH_REMATCH[1]}
        info=$(chromedriver --version 2>/dev/null)
        [[ $info =~ ^ChromeDriver\ ([0-9]+(\.[0-9]+){3})([[:space:]]|$) ]] || exit 1
        version=${BASH_REMATCH[1]}
        [[ ${chrome%%.*} == "${version%%.*}" ]] || exit 1
        printf 'Ruby %s, Bundler %s, Chrome %s, ChromeDriver %s\n' "$ruby_version" "$bundler" "$chrome" "$version"
    else
        firefox=$(firefox --version 2>/dev/null)
        [[ $firefox =~ ^Mozilla\ Firefox\ ([0-9]+(\.[0-9]+){1,3})$ ]] || exit 1
        version=${BASH_REMATCH[1]}
        gecko=$("$root/$driver" --version 2>/dev/null)
        [[ $gecko =~ ^geckodriver\ ([0-9]+\.[0-9]+\.[0-9]+)([[:space:]]|$) ]] || exit 1
        printf 'Ruby %s, Bundler %s, Firefox %s, geckodriver %s\n' "$ruby_version" "$bundler" "$version" "${BASH_REMATCH[1]}"
    fi
}

prepare_qa() {
    local profile=$1 root=$2 ruby_version=3.4.10 bundler=4.0.19
    local browser=${QA_BROWSER-chrome} driver directory
    case $browser in
        chrome) driver=chromedriver; directory=${CHROMEWEBDRIVER:-} ;;
        firefox) driver=geckodriver; directory=${GECKOWEBDRIVER:-} ;;
        *) exit 1 ;;
    esac
    checkout_qa
    if [[ $profile == native ]]; then
        git submodule update --init --depth 1 -- tools/ce
        local expected actual
        actual=$(git -C tools/ce rev-parse HEAD)
        expected=$(git rev-parse HEAD:tools/ce)
        [[ $actual == "$expected" ]] || exit 1
        test -s tools/ce/api/schemas.rb
        test -s tools/ce/qa/qa_metadata.rb
    elif [[ $profile == design ]]; then
        npm install --prefix "$root" --ignore-scripts --no-audit --no-fund --save-exact graphql@16.11.0
    fi
    prepare_qa_bundle
    prepare_qa_driver
    sha256sum Gemfile.lock
}

# Sourcing exposes only the preparation functions to the standalone E2E runner.
if [[ ${BASH_SOURCE[0]} != "$0" ]]; then return 0; fi
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
[[ $# == 1 && ( $1 == native || $1 == design ) ]] || exit 1
[[ $RUNNER_TEMP == /* && $GITHUB_REF == refs/heads/main && $GITHUB_EVENT_NAME == workflow_dispatch ]] || exit 1
head=$(git rev-parse HEAD)
changes=$(git status --porcelain)
[[ $head == "$GITHUB_SHA" && -z $changes ]] || exit 1
root=$RUNNER_TEMP/paired-$1
mkdir -m 700 "$root"
prepare_qa "$1" "$root"
