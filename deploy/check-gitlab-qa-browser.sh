#!/usr/bin/env bash
# Probe the same headless driver and locked QA bundle used by the shard.
set -euo pipefail
umask 077
[[ $# == 1 && $1 == /* && -d $1 ]] || exit 1
root=$(cd -P -- "$1" && pwd)
probe="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/ce_qa_browser.rb"
browser=${QA_BROWSER:-chrome}
path=$root/ruby/bin:$root:$PATH
case $browser in
    chrome)
        driver=$root/chromedriver
        if [[ -L $driver ]]; then driver=$(readlink "$driver"); fi
        [[ $driver == /*/chromedriver && -f $driver && -x $driver ]] || exit 1
        bin=${driver%/*}
        chrome=$bin/chrome
        if [[ ${GITHUB_ACTIONS:-} == true ]]; then
            [[ $driver == "$RUNNER_TEMP/qa-browser/bin/chromedriver" ]] || exit 1
        elif [[ ! -x $chrome ]]; then
            chrome=$(type -P google-chrome || type -P chromium || type -P chromium-browser)
        fi
        [[ -f $chrome && -x $chrome ]] || exit 1
        info=$("$driver" --version 2>/dev/null)
        [[ $info =~ ^ChromeDriver\ ([0-9]+(\.[0-9]+){3})([[:space:]]|$) ]] || exit 1
        version=${BASH_REMATCH[1]}
        [[ ${GITHUB_ACTIONS:-} != true || $version == 138.* ]] || exit 1
        driver_env=("GITLAB_E2E_CHROME_VERSION=$version" "SE_BROWSER_PATH=$chrome" "CHROME_BIN=$chrome")
        path=$root/ruby/bin:$bin:$root:$PATH
        ;;
    firefox)
        [[ -f $root/geckodriver && -x $root/geckodriver ]] || exit 1
        driver_env=("SE_GECKODRIVER=$root/geckodriver")
        ;;
    *) exit 1 ;;
esac
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
status=0
(
    cd "$root/source/qa" || exit 1
    exec timeout --kill-after=5s 90s env -i PATH="$path" HOME="$work" TMPDIR="$work" \
        QA_BROWSER="$browser" "${driver_env[@]}" LANG=C.UTF-8 NO_PROXY=127.0.0.1,localhost \
        SE_OFFLINE=true SE_AVOID_STATS=true WEBDRIVER_HEADLESS=true \
        BUNDLE_FROZEN=true BUNDLE_PATH="$root/gems" BUNDLE_GEMFILE="$PWD/Gemfile" \
        "$root/ruby/bin/bundle" exec ruby "$probe"
) >/dev/null 2>&1 || status=$?
marker=
if [[ -f $work/reset-status ]]; then marker=$(<"$work/reset-status"); fi
case "$status:$marker" in
    0:passed) echo "Capybara reset passed with $browser"; exit 0 ;;
    42:invalid-argument) echo 'Capybara reset failed with an invalid argument' ;;
    43:wrong-version) echo 'WebDriver did not use the prepared Chrome and ChromeDriver versions' ;;
    124:*) echo 'Capybara reset timed out' ;;
    *) echo 'Capybara reset failed' ;;
esac
exit 1
