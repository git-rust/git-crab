#!/usr/bin/env bash
# Dependency phase only. Never run this script inside the live CE lab.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
[[ $# == 1 && ( $1 == native || $1 == design ) ]]
[[ $RUNNER_TEMP == /* && $GITHUB_REF == refs/heads/main && $GITHUB_EVENT_NAME == workflow_dispatch ]]
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" && -z $(git status --porcelain) ]]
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
ruby_version=$(<"$version_file")
ruby_version=${ruby_version#ruby-}
bundler=$(awk '/^BUNDLED WITH$/ {getline; print $1}' source/qa/Gemfile.lock)
if [[ -z $bundler ]]; then
    bundler=$(awk '/^BUNDLED WITH$/ {getline; print $1}' source/Gemfile.lock)
fi
[[ $ruby_version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
archive=ruby-$ruby_version.tar.xz
fetch=(curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 180)
"${fetch[@]}" https://cache.ruby-lang.org/pub/ruby/index.txt -o ruby-index
checksum=$(awk -v file="$archive" '{
    n=split($1,path,"/")
    if (path[n] == file)
        for (i=2; i<=NF; i++) if (length($i)==64 && $i ~ /^[[:xdigit:]]+$/) print $i
}' ruby-index)
[[ $checksum =~ ^[0-9a-f]{64}$ ]]
"${fetch[@]}" "https://cache.ruby-lang.org/pub/ruby/${ruby_version%.*}/$archive" -o "$archive"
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
if [[ -n $bundler ]]; then
    [[ $bundler =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
    gem install --no-document --clear-sources --source https://rubygems.org bundler --version "$bundler"
else
    # If neither lock prescribes Bundler, use the copy from the verified Ruby release.
    bundler=$(ruby -rbundler -e 'print Bundler::VERSION')
fi
gem install --no-document --clear-sources --source https://rubygems.org json_schemer --version 2.4.0
ruby -e 'gem "json_schemer", "=2.4.0"; require "json_schemer"'
cd source/qa
export BUNDLE_FROZEN=true BUNDLE_PATH="$root/gems" BUNDLE_GEMFILE="$PWD/Gemfile"
bundle "_${bundler}_" install --jobs 3 --retry 2
bundle check
[[ $(bundle --version) == "Bundler version $bundler" ]]
[[ -z $(git status --porcelain --untracked-files=no) ]]
# Use the hosted runner's Chrome and ChromeDriver. Never let Selenium
# download a driver after any disposable credentials have been created.
if ! command -v chromedriver >/dev/null && [[ -x ${CHROMEWEBDRIVER:-}/chromedriver ]]; then
    ln -s "$CHROMEWEBDRIVER/chromedriver" "$root/ruby/bin/chromedriver"
fi
chrome=$(google-chrome --version | grep -oE '[0-9]+(\.[0-9]+){3}')
driver=$(chromedriver --version | grep -oE '^[^ ]+ [0-9]+(\.[0-9]+){3}' | cut -d' ' -f2)
[[ ${chrome%%.*} == "${driver%%.*}" ]]
printf 'Ruby %s, Bundler %s, Chrome %s, ChromeDriver %s\n' "$ruby_version" "$bundler" "$chrome" "$driver"
sha256sum Gemfile.lock
