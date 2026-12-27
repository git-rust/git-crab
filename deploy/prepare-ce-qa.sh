#!/usr/bin/env bash
# Dependency phase only. Never run this script inside the live CE lab.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
[[ $# == 1 && ( $1 == native || $1 == design ) ]]
[[ $RUNNER_TEMP == /* && $GITHUB_REF == refs/heads/main && $GITHUB_EVENT_NAME == workflow_dispatch ]]
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" && -z $(git status --porcelain) ]]
browser=${QA_BROWSER-chrome}
case $browser in
    chrome) driver=chromedriver; directory=${CHROMEWEBDRIVER:-} ;;
    firefox) driver=geckodriver; directory=${GECKOWEBDRIVER:-} ;;
    *) exit 1 ;;
esac
root=$RUNNER_TEMP/paired-$1
mkdir -m 700 "$root"
pin=1d622aeef067af01274e9569ac3760c8c15c7e1d
export GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1
git init -q "$root/source"
upstream=(git -C "$root/source")
"${upstream[@]}" remote add origin https://gitlab.com/gitlab-org/gitlab-foss.git
# The browser driver makes its own local clones. Fetch all objects for the
# one revision so no later checkout needs an upstream connection.
"${upstream[@]}" fetch -q --depth=1 --no-tags origin "$pin"
if [[ $1 == native ]]; then
    "${upstream[@]}" sparse-checkout set qa config gems lib spec/fixtures/api/schemas
fi
"${upstream[@]}" checkout -q --detach "$pin"
"${upstream[@]}" remote remove origin
[[ $("${upstream[@]}" rev-parse HEAD) == "$pin" ]]
if [[ $1 == native ]]; then
    git submodule update --init --depth 1 -- tools/ce
    [[ $(git -C tools/ce rev-parse HEAD) == "$(git rev-parse HEAD:tools/ce)" ]]
    test -s tools/ce/api/schemas.rb
    test -s tools/ce/qa/qa_metadata.rb
else
    npm install --prefix "$root" --ignore-scripts --no-audit --no-fund --save-exact graphql@16.11.0
fi

# Use the release matching the pinned checkout and verify its official
# checksum before unpacking it. No third-party Ruby setup action or cache.
cd "$root"
version_file=source/.ruby-version
if [[ -f source/qa/.ruby-version ]]; then version_file=source/qa/.ruby-version; fi
ruby_version=3.4.10
checksum=6f32ad662baafc228d12030dbcd284f83b034dd4337b300dc84ac74d11a1eb68
bundler=4.0.19
upstream_ruby=$(<"$version_file")
[[ ${upstream_ruby#ruby-} == "$ruby_version" ]]
[[ $(awk '/^BUNDLED WITH$/ {getline; print $1}' source/qa/Gemfile.lock) == "$bundler" ]]
archive=ruby-$ruby_version.tar.xz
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
[[ $(ruby -e 'print RUBY_VERSION') == "$ruby_version" ]]
gem install --no-document --clear-sources --source https://rubygems.org bundler --version "$bundler"
gem install --no-document --clear-sources --source https://rubygems.org json_schemer --version 2.4.0
ruby -e 'gem "json_schemer", "=2.4.0"; require "json_schemer"'
cd source/qa
export BUNDLE_FROZEN=true BUNDLE_PATH="$root/gems" BUNDLE_GEMFILE="$PWD/Gemfile"
bundle "_${bundler}_" install --jobs 3 --retry 2
bundle check
# Bundler 4 reports only the version number for --version.
installed_bundler=$(bundle --version)
if [[ $installed_bundler != "$bundler" ]]; then
    printf 'Expected Bundler %s from the pinned QA lockfile.\n' "$bundler" >&2
    exit 1
fi
[[ -z $(git status --porcelain --untracked-files=no) ]]
# Record the verified driver for this profile. Only Firefox sets a service path.
path=$(type -P "$driver" || true)
if [[ -z $path && $directory == /* ]]; then path=$directory/$driver; fi
[[ $path == /* && -f $path && -x $path ]]
ln -s "$path" "$root/$driver"
if [[ $browser == chrome ]]; then
    # Keep ChromeDriver on PATH for Selenium Manager in offline mode.
    if ! command -v chromedriver >/dev/null; then
        ln -s "$path" "$root/ruby/bin/chromedriver"
    fi
    info=$(google-chrome --version 2>/dev/null)
    [[ $info =~ ^Google\ Chrome\ ([0-9]+(\.[0-9]+){3})[[:space:]]*$ ]]
    chrome=${BASH_REMATCH[1]}
    info=$(chromedriver --version 2>/dev/null)
    [[ $info =~ ^ChromeDriver\ ([0-9]+(\.[0-9]+){3})([[:space:]]|$) ]]
    version=${BASH_REMATCH[1]}
    [[ ${chrome%%.*} == "${version%%.*}" ]]
    printf 'Ruby %s, Bundler %s, Chrome %s, ChromeDriver %s\n' "$ruby_version" "$bundler" "$chrome" "$version"
else
    firefox=$(firefox --version 2>/dev/null)
    [[ $firefox =~ ^Mozilla\ Firefox\ ([0-9]+(\.[0-9]+){1,3})$ ]]
    version=${BASH_REMATCH[1]}
    gecko=$("$root/$driver" --version 2>/dev/null)
    [[ $gecko =~ ^geckodriver\ ([0-9]+\.[0-9]+\.[0-9]+)([[:space:]]|$) ]]
    printf 'Ruby %s, Bundler %s, Firefox %s, geckodriver %s\n' "$ruby_version" "$bundler" "$version" "${BASH_REMATCH[1]}"
fi
sha256sum Gemfile.lock
