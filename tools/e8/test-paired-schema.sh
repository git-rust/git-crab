#!/usr/bin/env bash
# Run the real driver only as far as the first lab prerequisite.
set -euo pipefail
umask 077
driver=$PWD/tools/e8
root=$(mktemp -d /tmp/e8-paired-schema.XXXXXXXX)
trap 'rm -rf -- "$root"' EXIT
cd "$root"
mkdir -p tools/e8/reverse migrations
cp "$driver/reverse/schema.sh" tools/e8/reverse/
: > tools/e8/exchange.sh
echo 'exit 42' > tools/e8/require-ce.sh

# Tree IDs let us test distinct candidate and driver histories without commits.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR
git init -q --object-format=sha1
touch migrations/0302_supported.sql
git add migrations
older=$(git write-tree)
touch migrations/0303_later.sql
git add migrations
newer=$(git write-tree)
for mode in '' --from-checkpoint; do
    args=()
    if [[ -n $mode ]]; then args+=("$mode"); fi
    status=0
    E8_FORGE_SHA=$older bash "$driver/paired.sh" "${args[@]}" || status=$?
    [[ $status == 42 ]]
    status=0
    E8_FORGE_SHA=$newer bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    if [[ $status != 1 ]] || ! grep -q 'Unsupported SQLx migration 303' error; then
        echo "Expected schema 303 to stop before lab setup (status $status)" >&2
        exit 1
    fi
done
status=0
E8_FORGE_SHA=0000000000000000000000000000000000000000 bash "$driver/paired.sh" 2>error || status=$?
[[ $status == 42 ]]
grep -q 'Schema check deferred' error

# A fresh lab requires a known build and a CI importer with read-only preflight.
export FORGE_BIN=$root/server
cat >"$FORGE_BIN" <<'SH'
#!/usr/bin/env bash
[[ $# == 2 && $1 == import-ci-history && $2 == --help ]] || exit 2
echo "  ${FLAG:---preflight}"
exit "${HELP_STATUS:-0}"
SH
chmod 700 "$FORGE_BIN"
export E8_FORGE_SHA=$older
bash "$driver/paired.sh" --check-candidate
reject_candidate() {
    local status=0
    bash "$driver/paired.sh" --check-candidate 2>error || status=$?
    [[ $status == 1 ]]
}
FLAG=--preflight-other reject_candidate
FLAG=--dry-run reject_candidate
HELP_STATUS=1 reject_candidate
E8_FORGE_SHA=$newer reject_candidate
E8_FORGE_SHA=0000000000000000000000000000000000000000 reject_candidate
