#!/usr/bin/env bash
# Run the real driver only as far as the first lab prerequisite.
set -euo pipefail
umask 077
driver=$PWD/tools/e8
root=$(mktemp -d /tmp/e8-paired-schema.XXXXXXXX)
trap 'rm -rf -- "$root"' EXIT
export E8_LAB=$root/lab
mkdir -p "$root/driver" "$E8_LAB/a/results" "$E8_LAB/checkpoint"
cd "$root/driver"
mkdir -p tools/e8/reverse migrations
cp "$driver"/reverse/{schema,early-state,late-state}.sh tools/e8/reverse/
cp "$driver/exchange.sh" tools/e8/
echo 'exit 42' > tools/e8/require-ce.sh

# 312 through 314 have no SQLx files. The next unsupported migration adds daily fetch counts.
source tools/e8/reverse/schema.sh
for version in 312 313 314 321 {383..386} {388..394} 396; do
    if check_schema_version "$version" 2>error; then exit 1; fi
    grep -Fxq "Unsupported SQLx migration $version" error
    grep -Fq '284-311 or 315-320' error
done
# The driver and the restored ledger can lose the same file. Check the
# known migration sequence separately from the supported replay boundary.
printf '%s\n' "$driver"/../../migrations/*.sql | awk -F/ '{print $NF+0}' >complete
[[ $(wc -l <complete) == 343 ]]
check_sqlx_prefix 395 <complete
for change in '/^321$/d' '/^363$/d' 's/^328$/329/' 's/^374$/375/' 's/^386$/385/' '/^387$/d' \
    '/^388$/d' '/^392$/d' 's/^394$/393/' '/^394$/d' '/^395$/d'; do
    sed "$change" complete >incomplete
    if check_sqlx_prefix 395 <incomplete 2>error; then
        echo "Accepted an incomplete or substituted SQLx history ($change)" >&2
        exit 1
    fi
done
# Keep every migration and both subsequences in order but move 315 before 311.
awk '$1==311 {next} {print} $1==315 {print 311}' complete >reordered
if check_sqlx_prefix "$(tail -n1 complete)" <reordered 2>error; then
    echo 'Accepted SQLx migration 315 before 311' >&2
    exit 1
fi
grep -Fxq 'Expected 285 migrations through 311, found 284.' error
if check_schema_version '' 2>error; then exit 1; fi
grep -Fxq 'No valid SQLx migration version found.' error

# Model a restored ledger that agrees with the checkout even after a substitution.
check_pinned_history() (
    local version=$1 count=$2 file=$3
    source_sql() {
        LC_ALL=C sha384sum migrations/*.sql | awk -F '[ /]+' '{print $3+0, $1}'
    }
    [[ $(check_sqlx_history migrations "$version") -eq $count ]]
    printf '\n' >>"$file"
    if check_sqlx_history migrations "$version" 2>error; then exit 1; fi
    grep -Fxq "Unexpected SQLx $version checksums" error
)

# Use tree IDs for candidate histories and a separate commit for the driver.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR
git init -q --object-format=sha1
for file in "$driver"/../../migrations/*.sql; do
    name=${file##*/}
    if (( 10#${name%%_*} <= 387 )); then cp "$file" migrations/; fi
done
git add migrations
pinned=$(git write-tree)
check_candidate_schema "$pinned" --require-local
check_pinned_history 387 336 migrations/0387_project_shared_runners.sql
git add migrations
if check_candidate_schema "$(git write-tree)" --require-local 2>error; then exit 1; fi
grep -Fxq 'Unexpected SQLx 387 migration tree' error
touch migrations/0388_future.sql
git add migrations
if check_candidate_schema "$(git write-tree)" --require-local 2>error; then exit 1; fi
grep -Fxq 'Unsupported SQLx migration 388' error
git rm -q -rf -- migrations
mkdir migrations
# Mirror the real filenames up to 320, initially omitting just 315.
for file in "$driver"/../../migrations/[0-9][0-9][0-9][0-9]_*.sql; do
    name=${file##*/}
    if (( 10#${name%%_*} <= 320 )) && [[ $name != 0315_* ]]; then
        : > "migrations/$name"
    fi
done
# The original 320 tree also lacked 311 and 316-319.
git add migrations ':!migrations/031[1-9]_*'
legacy=$(git write-tree)
if check_candidate_schema "$legacy" --require-local 2>error; then exit 1; fi
grep -Fxq 'Expected 285 migrations through 311, found 284.' error
grep -Fxq 'Expected SQLx migration 315, found 320.' error
git add migrations
sparse=$(git write-tree)
touch migrations/0315_pipeline_names.sql
git add migrations
older=$(git write-tree)
# The count and highest version can match despite a missing migration.
mv migrations/0094_*.sql migrations/0095_unexpected.sql
git add migrations
substituted=$(git write-tree)
if check_candidate_schema "$substituted" --require-local 2>error; then
    echo 'Accepted a tree with migration 95 in place of 94' >&2
    exit 1
fi
grep -Fxq 'Expected SQLx migration 94, found 95.' error
git restore --source="$older" --staged --worktree -- migrations
touch migrations/0321_later.sql
git add migrations
newer=$(git write-tree)
# Exercise the current full prefix, including the gap at 393, in both modes.
git restore --source="$pinned" --staged --worktree -- migrations
cp "$driver"/../../migrations/*.sql migrations/
git add migrations
current=$(git write-tree)
check_candidate_schema "$current" --require-local
check_pinned_history 395 343 migrations/0395_ci_job_retry_remaining.sql
git add migrations
altered=$(git write-tree)
if check_candidate_schema "$altered" --require-local 2>error; then exit 1; fi
grep -Fxq 'Unexpected SQLx 395 migration tree' error
git restore --source="$current" --staged --worktree -- migrations
touch migrations/0396_future.sql
git add migrations
future=$(git write-tree)
git restore --source="$current" --staged --worktree -- migrations
git -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false commit -qm driver
saved=$E8_LAB/a/results/input.json

# A fresh lab requires a known build and a CI importer with read-only preflight.
unset APPROVED_REVISION APPROVED_BINARY_SHA256 E8_CAPACITY
export FORGE_BIN=$root/server
cat >"$FORGE_BIN" <<'SH'
#!/usr/bin/env bash
[[ $# == 2 && $1 == import-ci-history && $2 == --help ]] || exit 2
echo probe > invoked
echo "  ${FLAG:---preflight}"
echo "  ${PRESERVE:---preserve-source-ids}"
if [[ ${REBUILD:-} == 1 ]]; then echo '# rebuilt' >> "$0"; fi
exit "${HELP_STATUS:-0}"
SH
chmod 700 "$FORGE_BIN"
digest=$(sha256sum < "$FORGE_BIN" | cut -d' ' -f1)
record_server() {
    jq -n --arg driver "$(git rev-parse HEAD)" --arg revision "$1" --arg digest "$2" \
        '{environment:{driver_revision:$driver,forge:{revision:$revision,sha256:$digest}}}' > "$saved"
}
for mode in '' --from-checkpoint; do
    args=()
    if [[ -n $mode ]]; then args+=("$mode"); fi
    for revision in "$older" "$pinned" "$current"; do
        record_server "$revision" "$digest"
        status=0
        E8_FORGE_SHA=$revision bash "$driver/paired.sh" "${args[@]}" || status=$?
        [[ $status == 42 ]]
    done
    status=0
    E8_FORGE_SHA=$sparse bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    [[ $status == 1 ]]
    grep -Fxq 'Expected SQLx migration 315, found 316.' error
    grep -Fq 'SQLx migration history does not match the supported GitCrab schema through 320' error
    status=0
    E8_FORGE_SHA=$newer bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    if [[ $status != 1 ]] || ! grep -q 'Unsupported SQLx migration 321' error; then
        echo "Expected schema 321 to stop before lab setup (status $status)" >&2
        exit 1
    fi
    status=0
    E8_FORGE_SHA=$altered bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    [[ $status == 1 ]]
    grep -Fxq 'Unexpected SQLx 395 migration tree' error
    status=0
    E8_FORGE_SHA=$future bash "$driver/paired.sh" "${args[@]}" 2>error || status=$?
    [[ $status == 1 ]]
    grep -Fxq 'Unsupported SQLx migration 396' error
done
status=0
E8_FORGE_SHA=0000000000000000000000000000000000000000 bash "$driver/paired.sh" 2>error || status=$?
[[ $status == 42 ]]
grep -q 'Schema check deferred' error

for revision in "$older" "$pinned" "$current"; do
    E8_FORGE_SHA=$revision bash "$driver/paired.sh" --check-candidate
done
export E8_FORGE_SHA=$older
record_server "$older" "$digest"
cat > tools/e8/capacity_sample.py <<'PYTHON'
import sys
assert sys.argv[1:] == ['--check-host']
sys.exit(43)
PYTHON
for mode in --check-candidate fresh --from-checkpoint; do
    args=()
    if [[ $mode != fresh ]]; then args+=("$mode"); fi
    status=0
    if [[ $mode == fresh ]]; then
        APPROVED_REVISION=$older APPROVED_BINARY_SHA256=$digest E8_CAPACITY=1 bash "$driver/paired.sh" || status=$?
    else
        E8_CAPACITY=1 bash "$driver/paired.sh" "${args[@]}" || status=$?
    fi
    [[ $status == 43 ]]
done
reject_before_cli() {
    local status=0
    : > invoked
    bash "$driver/paired.sh" "$@" 2>error || status=$?
    [[ $status == 1 && ! -s invoked ]]
    grep -Fq 'server build' error
}
E8_CAPACITY=1 reject_before_cli
APPROVED_REVISION=$older reject_before_cli --check-candidate
APPROVED_BINARY_SHA256=$digest reject_before_cli
APPROVED_REVISION=$pinned APPROVED_BINARY_SHA256=$digest reject_before_cli --check-candidate
APPROVED_REVISION=$older APPROVED_BINARY_SHA256='' reject_before_cli --from-checkpoint
E8_FORGE_SHA=$pinned reject_before_cli --from-checkpoint
cp "$FORGE_BIN" original-server
echo '# replaced' >> "$FORGE_BIN"
APPROVED_REVISION=$older APPROVED_BINARY_SHA256=$digest reject_before_cli --check-candidate
APPROVED_REVISION=$older APPROVED_BINARY_SHA256=$digest reject_before_cli
reject_before_cli --from-checkpoint
cp original-server "$FORGE_BIN"
reject_candidate() {
    local status=0
    bash "$driver/paired.sh" --check-candidate 2>error || status=$?
    [[ $status == 1 ]]
}
FLAG=--preflight-other reject_candidate
FLAG=--dry-run reject_candidate
PRESERVE=--preserve-source-ids-other reject_candidate
HELP_STATUS=1 reject_candidate
REBUILD=1 reject_candidate
grep -Fq 'server build' error
cp original-server "$FORGE_BIN"
E8_FORGE_SHA=$sparse reject_candidate
E8_FORGE_SHA=$newer reject_candidate
E8_FORGE_SHA=$altered reject_candidate
grep -Fxq 'Unexpected SQLx 395 migration tree' error
E8_FORGE_SHA=$future reject_candidate
grep -Fxq 'Unsupported SQLx migration 396' error
E8_FORGE_SHA=0000000000000000000000000000000000000000 reject_candidate
grep -Fq 'Candidate migrations unavailable locally. Fetch the server revision' error

# A valid server revision cannot substitute for the driver that ran A.
cp "$saved" original
: > tools/e8/bridge.sh
echo 'e8_check_ui_clients() { exit 42; }' > tools/e8/replay.sh
for input in "{\"environment\":{\"driver_revision\":\"$older\"}}" '{}' "$(cat original original)"; do
    printf '%s\n' "$input" > "$saved"
    status=0
    bash "$driver/paired.sh" --from-checkpoint 2>error || status=$?
    if [[ $status != 1 ]] || ! grep -Fq 'driver revision' error; then
        echo "Expected a driver mismatch to stop before lab setup (status $status)" >&2
        exit 1
    fi

    # A direct restart must also reject the driver before checking clients.
    status=0
    E7_RUN=$E8_LAB/b E8_A=$saved E8_OUTPUT=$E8_LAB/converted FBASE=$E8_LAB/reverse \
        bash "$driver/resume.sh" 2>error || status=$?
    if [[ $status != 1 || -e $E8_LAB/b ]] || ! grep -Fq 'driver revision' error; then
        echo "Expected a driver mismatch to stop round B before client checks (status $status)" >&2
        exit 1
    fi
done
mv original "$saved"

# A direct resume must reject a different build before even checking clients.
# The matching build reaches the UI client stub and stops there.
check_resume_build() {
    local expected=$1 status=0
    E7_RUN=$E8_LAB/b E8_A=$saved E8_OUTPUT=$E8_LAB/converted FBASE=$E8_LAB/reverse \
        bash "$driver/resume.sh" 2>error || status=$?
    [[ $status == "$expected" && ! -e $E8_LAB/b ]]
    if [[ $expected == 1 ]]; then grep -Fq 'server build' error; fi
}
check_resume_build 42
E8_FORGE_SHA=$current check_resume_build 1
echo '# replaced before resume' >> "$FORGE_BIN"
check_resume_build 1
cp original-server "$FORGE_BIN"

# A stale receipt must stop the run before round A or a checkpoint conversion.
cp "$driver/reverse/slot.sh" tools/e8/reverse/
: > tools/e8/require-ce.sh
(
    export E7_CE_CONTAINER=model E8_DISPOSABLE_CE_ID
    E8_DISPOSABLE_CE_ID=$(printf '%064d' 1)
    export E7_CE_CREDS=model E8_CI_EXE=$FORGE_BIN E8_EXE=$FORGE_BIN E7_EXE=$FORGE_BIN
    export E8_FORGE_SHA=$pinned PGOPTIONS=unexpected
    record_server "$pinned" "$digest"
    unset E8_CHECKPOINT E8_LAB_SLOT
    export PATH=$root:$PATH
    cat > "$root/docker" <<'STUB'
#!/usr/bin/env bash
case "$*" in
    'inspect -f {{.Id}} model') echo "$E8_DISPOSABLE_CE_ID" ;;
    "port $E8_DISPOSABLE_CE_ID 8080/tcp") echo 127.0.0.1:3457 ;;
    *' cat /var/opt/gitlab/'*'/db.oid') printf 'gitlabhq_production|1\nregistry|2\n' ;;
    *' test -f /var/opt/gitlab/'*'/db.oid') exit 0 ;;
    *'SELECT count(*) FROM projects') echo 0 ;;
    *' FROM pg_database'*)
        [[ ! -v PGOPTIONS ]] || exit 1
        printf 'gitlabhq_production|1\nregistry|%s\n' "${PARKED:-3}" ;;
    *) exit 2 ;;
esac
STUB
    chmod 700 "$root/docker"
    if E8_LAB=$root/fresh E8_LAB_SLOT=e712345678 bash "$driver/paired.sh" 2>error; then exit 1; fi
    [[ ! -e $root/fresh ]]
    grep -Fxq 'Missing or mismatched parked CE databases.' error
    if bash "$driver/paired.sh" --from-checkpoint 2>error; then exit 1; fi
    grep -Fxq 'Missing or mismatched parked CE databases.' error
    [[ ! -e $E8_LAB/reverse ]]
    if E8_LAB=$root/fresh E8_LAB_SLOT=e712345678 PARKED=2 REBUILD=1 \
        APPROVED_REVISION=$pinned APPROVED_BINARY_SHA256=$digest bash "$driver/paired.sh" 2>error; then exit 1; fi
    grep -Fq 'server build' error
    [[ ! -e $root/fresh ]]
)

# An in-place rebuild can replace the checked executable before launch.
# Both entry points must refuse a server without CI preflight before lab setup.
printf '%s\n' '#!/usr/bin/env bash' 'echo "  --dry-run"' > "$FORGE_BIN"
record_server "$older" "$(sha256sum < "$FORGE_BIN" | cut -d' ' -f1)"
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
