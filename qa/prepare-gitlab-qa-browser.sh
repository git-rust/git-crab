#!/usr/bin/env bash
# Match the browser milestone from the pinned GitLab QA Dockerfile.
set -euo pipefail
umask 077
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
    echo 'Chrome for Testing requires a Linux x86_64 QA runner.' >&2
    exit 1
fi
[[ $RUNNER_TEMP == /* && $RUNNER_TEMP != *[$'\n\r:']* ]] || exit 1
root=$RUNNER_TEMP/qa-browser
mkdir -m 700 -- "$root"
cd -- "$root"

# https://googlechromelabs.github.io/chrome-for-testing/138.0.7204.183.json
version=138.0.7204.183
fetch() {
    local file=$1-linux64.zip
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 240 -O \
        "https://storage.googleapis.com/chrome-for-testing-public/$version/linux64/$file"
    printf '%s  %s\n' "$2" "$file" | sha256sum --check
}
fetch chrome 085393c89646c06141c7f2eb2d8a4620a5bc86b2df897ca3d1b256e8b222175a
fetch chromedriver 7b5e09e535063fb49237aa0dd465e9f914b23517a7379fb6de28c918f833a62d
for file in chrome-linux64.zip chromedriver-linux64.zip; do
    unzip -q "$file"
    unlink "$file"
done
mkdir bin
ln -s ../chrome-linux64/chrome bin/chrome
ln -s chrome bin/google-chrome
ln -s ../chromedriver-linux64/chromedriver bin/chromedriver
browser=$(bin/google-chrome --version)
driver=$(bin/chromedriver --version)
[[ $browser =~ ^Google\ Chrome(\ for\ Testing)?\ ([0-9]+(\.[0-9]+){3})[[:space:]]*$ ]] || exit 1
[[ ${BASH_REMATCH[2]} == "$version" ]] || exit 1
[[ $driver =~ ^ChromeDriver\ ([0-9]+(\.[0-9]+){3})([[:space:]]|$) ]] || exit 1
[[ ${BASH_REMATCH[1]} == "$version" ]] || exit 1

if [[ -n ${GITHUB_PATH:-} ]]; then printf '%s\n' "$root/bin" >> "$GITHUB_PATH"; fi
if [[ -n ${GITHUB_ENV:-} ]]; then
    {
        printf 'SE_BROWSER_PATH=%s\nCHROME_BIN=%s\n' "$root/bin/chrome" "$root/bin/chrome"
        printf 'CHROMEWEBDRIVER=%s\nSE_OFFLINE=true\nSE_AVOID_STATS=true\n' "$root/bin"
    } >> "$GITHUB_ENV"
fi
printf 'Chrome for Testing and ChromeDriver %s installed in %s\n' "$version" "$root/bin"
