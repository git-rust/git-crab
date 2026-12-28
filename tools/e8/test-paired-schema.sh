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

# 312 through 314 have no SQLx files. The next unsupported migration adds daily fetch counts.
source tools/e8/reverse/schema.sh
for version in 312 313 314 321; do
    if check_schema_version "$version" 2>error; then exit 1; fi
    grep -Fxq "Unsupported SQLx migration $version" error
done

# Tree IDs let us test distinct candidate and driver histories without commits.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR
git init -q --object-format=sha1
# Mirror the real filenames up to 320, initially omitting just 315.
for file in "$driver"/../../migrations/[0-9][0-9][0-9][0-9]_*.sql; do
    name=${file##*/}
    if (( 10#${name%%_*} <= 320 )) && [[ $name != 0315_* ]]; then
        : > "migrations/$name"
    fi
done
git add migrations
sparse=$(git write-tree)
touch migrations/0315_pipeline_names.sql
git add migrations
older=$(git write-tree)
touch migrations/0321_later.sql
git add migrations
newer=$(git write-tree)
# A fresh lab requires a known build and a CI importer with read-only preflight.
export FORGE_BIN=$root/server
cat >"$FORGE_BIN" <<'SH'
#!/usr/bin/env bash
[[ $# == 2 && $1 == import-ci-history && $2 == --help ]] || exit 2
echo "  ${FLAG:---preflight}"
exit "${HELP_STATUS:-0}"
SH
chmod 700 "$FORGE_BIN"

for mode in '' --from-checkpoint; do
    args=()
    if [[ -n $mode ]]; then args+=("$mode"); fi
    status=0
    E8_FORGE_SHA=$older bash "$driver/paired.sh" "${args[@]}" || status=$?
    [[ $status == 42 ]]
    status=0
    E8_FORGE_SHA=$sparse bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    [[ $status == 1 ]]
    grep -q 'SQLx migration history does not match' error
    status=0
    E8_FORGE_SHA=$newer bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    if [[ $status != 1 ]] || ! grep -q 'Unsupported SQLx migration 321' error; then
        echo "Expected schema 321 to stop before lab setup (status $status)" >&2
        exit 1
    fi
done
status=0
E8_FORGE_SHA=0000000000000000000000000000000000000000 bash "$driver/paired.sh" 2>error || status=$?
[[ $status == 42 ]]
grep -q 'Schema check deferred' error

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
E8_FORGE_SHA=$sparse reject_candidate
E8_FORGE_SHA=$newer reject_candidate
E8_FORGE_SHA=0000000000000000000000000000000000000000 reject_candidate

# An in-place rebuild can replace the checked executable before launch.
# Both entry points must refuse a server without CI preflight before lab setup.
printf '%s\n' '#!/usr/bin/env bash' 'echo "  --dry-run"' > "$FORGE_BIN"
for mode in '' --from-checkpoint; do
    args=()
    if [[ -n $mode ]]; then args+=("$mode"); fi
    status=0
    bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    if [[ $status != 1 ]] || ! grep -Fq 'import-ci-history --preflight' error; then
        echo "Expected the changed server to stop before lab setup (status $status)" >&2
        exit 1
    fi
done

# A query can print the expected value before psql reports an error.
# Stop the real reverse scripts at the next read, before any target work.
cp "$driver"/reverse/{checkpoint,activity}.sh tools/e8/reverse/
mkdir -p checkpoint/direct
touch checkpoint/forge.tar checkpoint/direct/forge.sql
(cd checkpoint && sha256sum forge.tar > SHA256SUMS && cd direct && sha256sum forge.sql > SHA256SUMS)
sha256sum "$PWD/checkpoint/direct/forge.sql" "$PWD/checkpoint/forge.tar" > source.sha
cat > tools/e8/reverse/env.sh <<'STUB'
set -euo pipefail
FBASE=$PWD CHECKPOINT=$PWD/checkpoint E7_LABEL=e712345678
PGHOST=$PWD PGPORT=18559 PGUSER=bench PGDATABASE=postgres
source tools/e8/reverse/schema.sh
source_sql() {
    case $2 in
        'SHOW data_directory') check=directory; echo "$FBASE/db" ;;
        'SELECT max(version) FROM _sqlx_migrations WHERE success') check=schema; echo 311 ;;
        'SELECT count(*) FROM _sqlx_migrations WHERE NOT success') check=failed; echo 0 ;;
        *'FROM push_events e') check=pushes; echo '[]' ;;
        name=e712345678-git|*'FROM navigation_namespace_visits v') return 42 ;;
        *) return 2 ;;
    esac
    if [[ $FAIL_QUERY == "$check" ]]; then return 3; fi
}
STUB
errors=0
for test in checkpoint:none checkpoint:directory checkpoint:failed activity:none activity:schema; do
    status=0
    FAIL_QUERY=${test#*:} bash "tools/e8/reverse/${test%:*}.sh" || status=$?
    expected=3
    if [[ $test == *:none ]]; then expected=42; fi
    if [[ $status != "$expected" ]]; then
        echo "Unexpected status $status for $test (expected $expected)" >&2
        errors=1
    fi
done
exit "$errors"
