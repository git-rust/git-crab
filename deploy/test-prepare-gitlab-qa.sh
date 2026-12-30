#!/usr/bin/env bash
# Exercise the dependency bootstrap without reaching GitLab or RubyGems.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export TEST_ROOT="$tmp" QA_BROWSER=chrome
cat > "$tmp/git" <<'GIT'
#!/bin/bash
case "$*" in
    init*) mkdir -p "$3/qa"
           echo ruby-3.4.10 > "$3/.ruby-version"
           echo fixture > "$3/qa/Gemfile"
           printf 'BUNDLED WITH\n   %s\n' "${LOCK_VERSION:-4.0.19}" > "$3/qa/Gemfile.lock" ;;
    *rev-parse*) echo "${SOURCE_SHA:-1d622aeef067af01274e9569ac3760c8c15c7e1d}" ;;
    *status*) echo "${DIRTY:-}" ;;
esac
GIT
cat > "$tmp/bundle" <<'BUNDLE'
#!/bin/bash
set -eu
if [[ $1 == --version ]]; then echo 4.0.19; exit; fi
[[ $BUNDLE_FROZEN == true && $BUNDLE_GEMFILE == "$PWD/Gemfile" ]] || exit 1
[[ $BUNDLE_PATH == "${PWD%/source/qa}/gems" ]] || exit 1
case "$*" in
    check) [[ -f $BUNDLE_PATH/ready ]] ;;
    "_4.0.19_ install --jobs 3 --retry 2")
        mkdir -p "$BUNDLE_PATH"
        touch "$BUNDLE_PATH/ready"
        echo install >> "$TEST_ROOT/installs" ;;
    *) exit 2 ;;
esac
BUNDLE
for command in curl gem make npm; do
    printf '#!/bin/bash\nexit 2\n' > "$tmp/$command"
done
printf '#!/bin/bash\necho 3.4.10\n' > "$tmp/ruby"
printf '#!/bin/bash\necho Chromium 145.0.0.0 built on Debian\n' > "$tmp/chromium"
printf '#!/bin/bash\necho ChromeDriver 145.0.0.1\n' > "$tmp/chromedriver"
printf '#!/bin/bash\necho Mozilla Firefox 161.0\n' > "$tmp/firefox"
printf '#!/bin/bash\necho geckodriver 0.37.1\n' > "$tmp/geckodriver"
chmod +x "$tmp"/*
for command in bash dirname mkdir awk ln sha256sum touch chmod rm; do
    ln -s "$(type -P "$command")" "$tmp/$command"
done
export PATH="$tmp"

prepare=deploy/prepare-gitlab-qa.sh
QA_BROWSER=chrome bash "$prepare" "$tmp/cold"
[[ -x $tmp/cold/ruby/bin/ruby && -x $tmp/cold/ruby/bin/bundle ]] || exit 1
[[ -x $tmp/cold/chromedriver && -s $tmp/cold/source/qa/Gemfile.lock ]] || exit 1
[[ -f $tmp/cold/gems/ready ]] || exit 1
mkdir -p "$tmp/warm/gems"
touch "$tmp/warm/gems/ready"
QA_BROWSER=firefox bash "$prepare" "$tmp/warm"
[[ -x $tmp/warm/geckodriver && ! -e $tmp/warm/chromedriver ]] || exit 1
[[ $(<"$tmp/installs") == install ]] || exit 1
printf '#!/bin/bash\necho Google Chrome for Testing 138.0.7204.183\n' > "$tmp/google-chrome"
printf '#!/bin/bash\necho ChromeDriver 138.0.7204.183\n' > "$tmp/chromedriver"
chmod +x "$tmp/google-chrome"
QA_BROWSER=chrome bash "$prepare" "$tmp/testing"
[[ $tmp/testing/chromedriver -ef $tmp/chromedriver ]] || exit 1

reject() {
    if bash "$@" >/dev/null 2>&1; then
        echo "Unexpected success for $*" >&2
        exit 1
    fi
}
reject "$prepare" "$tmp/cold"
reject "$prepare" "$PWD"
mkdir "$tmp/linked"
ln -s "$tmp/warm/gems" "$tmp/linked/gems"
reject "$prepare" "$tmp/linked"
QA_BROWSER=unknown reject "$prepare" "$tmp/browser"
LOCK_VERSION=4.0.18 reject "$prepare" "$tmp/lock"
SOURCE_SHA=wrong reject "$prepare" "$tmp/revision"
DIRTY=Gemfile.lock reject "$prepare" "$tmp/changed"
export RUNNER_TEMP="$tmp" GITHUB_SHA=1d622aeef067af01274e9569ac3760c8c15c7e1d
export GITHUB_REF=refs/heads/main GITHUB_EVENT_NAME=workflow_dispatch
reject deploy/prepare-ce-qa.sh e2e
for profile in native design; do
    GITHUB_EVENT_NAME=pull_request reject deploy/prepare-ce-qa.sh "$profile"
    GITHUB_REF=refs/heads/topic reject deploy/prepare-ce-qa.sh "$profile"
    GITHUB_SHA=wrong reject deploy/prepare-ce-qa.sh "$profile"
    DIRTY=tracked reject deploy/prepare-ce-qa.sh "$profile"
    [[ ! -e $tmp/paired-$profile ]] || exit 1
done
echo 'QA bootstrap checks passed'
