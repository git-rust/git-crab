#!/usr/bin/env bash
# Check the same frozen QA bundle before any disposable identities exist.
set -euo pipefail
umask 077
[[ $# == 1 && ( $1 == native || $1 == design ) && $RUNNER_TEMP == /* ]]
probe="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/ce_qa_browser.rb"
root=$RUNNER_TEMP/paired-$1
browser=${QA_BROWSER-chrome}
case $browser in
    chrome) driver=chromedriver; driver_env=() ;;
    firefox) driver=geckodriver; driver_env=("SE_GECKODRIVER=$root/geckodriver") ;;
    *) exit 1 ;;
esac
echo "Checking Capybara reset with $browser"
if [[ ! -f $root/$driver || ! -x $root/$driver ]]; then
    echo 'Capybara reset: failed'
    exit 1
fi
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

status=0
(
    cd "$root/source/qa" || exit 1
    exec timeout --kill-after=5s 90s env -i PATH="$root/ruby/bin:$PATH" HOME="$work" TMPDIR="$work" \
        QA_BROWSER="$browser" "${driver_env[@]}" \
        LANG=C.UTF-8 NO_PROXY=127.0.0.1,localhost SE_OFFLINE=true SE_AVOID_STATS=true WEBDRIVER_HEADLESS=true \
        BUNDLE_FROZEN=true BUNDLE_PATH="$root/gems" BUNDLE_GEMFILE="$PWD/Gemfile" \
        "$root/ruby/bin/bundle" exec ruby "$probe"
) >/dev/null 2>&1 || status=$?

# Never forward browser, driver or Ruby output to the runner.
marker=
if [[ -f $work/reset-status ]]; then marker=$(<"$work/reset-status"); fi
case "$status:$marker" in
    0:passed) echo 'Capybara reset: passed'; exit 0 ;;
    42:invalid-argument) echo 'Capybara reset: invalid-argument' ;;
    124:*) echo 'Capybara reset: timeout' ;;
    *) echo 'Capybara reset: failed' ;;
esac
exit 1
