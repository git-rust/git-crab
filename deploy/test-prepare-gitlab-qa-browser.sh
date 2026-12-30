#!/usr/bin/env bash
# Exercise both archive checks and browser selection offline.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export PATH="$tmp:$PATH" GITHUB_PATH="$tmp/path" GITHUB_ENV="$tmp/env"
cat > "$tmp/uname" <<'STUB'
#!/bin/bash
case $1 in
    -s) echo Linux ;;
    -m) echo "${ARCH:-x86_64}" ;;
esac
STUB
cat > "$tmp/curl" <<'STUB'
#!/bin/bash
set -eu
url=${!#}
base=https://storage.googleapis.com/chrome-for-testing-public/138.0.7204.183/linux64
[[ $url == "$base/chrome-linux64.zip" || $url == "$base/chromedriver-linux64.zip" ]] || exit 1
echo "$url" > "${url##*/}"
STUB
cat > "$tmp/sha256sum" <<'STUB'
#!/bin/bash
set -eu
[[ $1 == --check ]] || exit 1
read -r digest file
[[ $digest =~ ^[0-9a-f]{64}$ && -s $file && $file != "${CORRUPT:-}" ]] || exit 1
echo "$file" >> verified
STUB
cat > "$tmp/unzip" <<'STUB'
#!/bin/bash
set -eu
[[ $(<verified) == $'chrome-linux64.zip\nchromedriver-linux64.zip' ]] || exit 1
mkdir "${2%.zip}"
case $2 in
    chrome-linux64.zip)
        printf '#!/bin/bash\necho Google Chrome for Testing 138.0.7204.183\n' > chrome-linux64/chrome
        chmod +x chrome-linux64/chrome ;;
    chromedriver-linux64.zip)
        printf '#!/bin/bash\necho ChromeDriver %s\n' "${DRIVER:-138.0.7204.183}" > chromedriver-linux64/chromedriver
        chmod +x chromedriver-linux64/chromedriver ;;
    *) exit 1 ;;
esac
STUB
chmod +x "$tmp"/*
prepare=deploy/prepare-gitlab-qa-browser.sh
run() {
    mkdir -p "$tmp/$1"
    RUNNER_TEMP="$tmp/$1" bash "$prepare"
}
run paired
bin="$tmp/paired/qa-browser/bin"
[[ $(<"$GITHUB_PATH") == "$bin" && $bin/chrome -ef $bin/google-chrome && -x $bin/chromedriver ]] || exit 1
grep -Fxq "SE_BROWSER_PATH=$bin/chrome" "$GITHUB_ENV"
grep -Fxq "CHROMEWEBDRIVER=$bin" "$GITHUB_ENV"
reject() {
    if run "$1" >/dev/null 2>&1; then echo "Unexpected success for $1" >&2; exit 1; fi
}
reject paired
ARCH=arm64 reject arm
CORRUPT=chrome-linux64.zip reject browser
CORRUPT=chromedriver-linux64.zip reject driver
DRIVER=138.0.7204.182 reject mismatch
[[ $(<"$GITHUB_PATH") == "$bin" && ! -d $tmp/driver/qa-browser/chrome-linux64 ]] || exit 1
echo 'Chrome for Testing bootstrap checks passed'
