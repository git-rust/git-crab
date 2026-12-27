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
touch migrations/0301_supported.sql
git add migrations
older=$(git write-tree)
touch migrations/0302_later.sql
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
    if [[ $status != 1 ]] || ! grep -q 'Unsupported SQLx migration 302' error; then
        echo "Expected schema 302 to stop before lab setup (status $status)" >&2
        exit 1
    fi
done
status=0
E8_FORGE_SHA=0000000000000000000000000000000000000000 bash "$driver/paired.sh" 2>error || status=$?
[[ $status == 42 ]]
grep -q 'Schema check deferred' error
