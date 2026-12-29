#!/usr/bin/env bash
# The A instance must be a fresh, isolated CE lab created by reverse/fixture.sh.
# All outputs are private. The source stays fenced even on a failed transfer.
set -euo pipefail
umask 077
source tools/e8/exchange.sh
source tools/e8/reverse/schema.sh
check_recorded_server() {
    jq -es --arg revision "$E8_FORGE_SHA" --arg digest "$server_sha256" '
      length==1 and (.[0].environment.forge | .revision==$revision and .sha256==$digest)' "$E8_A" >/dev/null || {
        echo 'The server build differs from round A.' >&2
        return 1
    }
}
check_unchanged_server() {
    local digest
    digest=$(sha256sum < "$FORGE_BIN") || return 1
    [[ ${digest%% *} == "$server_sha256" ]] || {
        echo 'The server build changed after preflight.' >&2
        return 1
    }
}
# A rebuild can replace the server between the initial check and either run.
check_prerequisites() {
    local ci_help flag
    server_sha256=$(sha256sum < "${FORGE_BIN:?}" | cut -d' ' -f1) || return 1
    if [[ -v APPROVED_REVISION || -v APPROVED_BINARY_SHA256 || ( $1 == fresh && ${E8_CAPACITY:-0} == 1 ) ]]; then
        [[ ${APPROVED_REVISION:-} == "$E8_FORGE_SHA" && ${APPROVED_BINARY_SHA256:-} == "$server_sha256" ]] || {
            echo 'The server build must match both APPROVED_REVISION and APPROVED_BINARY_SHA256.' >&2
            return 1
        }
    fi
    if [[ $1 == --from-checkpoint ]]; then check_recorded_server || return 1; fi
    ci_help=$("$FORGE_BIN" import-ci-history --help) || return 1
    for flag in --preflight --preserve-source-ids; do
        grep -Eq "^[[:space:]]*$flag([[:space:]]|$)" <<<"$ci_help" || {
            echo "Paired conversion requires import-ci-history $flag" >&2
            return 1
        }
    done
    if [[ ${E8_CAPACITY:-0} == 1 ]]; then
        python3 -B tools/e8/capacity_sample.py --check-host
    fi
}

if [[ ${1:-} == --check-candidate ]]; then
    [[ $# == 1 ]] || exit 2
    check_candidate_schema "${E8_FORGE_SHA:?}" --require-local
    check_prerequisites "$1"
    check_unchanged_server
    exit 0
fi
check_candidate_schema "${E8_FORGE_SHA:?}"
if (( $# == 0 )); then check_prerequisites fresh; fi
: "${E8_LAB:?fresh private directory outside the repository}"
[[ $E8_LAB =~ ^/[a-zA-Z0-9._/-]+$ && ! -L $E8_LAB && ${#E8_LAB} -lt 65 ]]
[[ $(realpath -m "$E8_LAB")/ != "$PWD/"* ]]
export E7_RUN=$E8_LAB/a E8_CHECKPOINT=${E8_CHECKPOINT:-$E8_LAB/checkpoint} E8_PAIRED=1
[[ $E8_CHECKPOINT =~ ^/[a-zA-Z0-9._/-]+$ && ! -L $E8_CHECKPOINT ]]
export E8_A=$E7_RUN/results/input.json CHECKPOINT=$E8_CHECKPOINT E8_MANIFEST=$E7_RUN/ce/manifest.json
if (( $# )); then
    [[ $# == 1 && $1 == --from-checkpoint ]]
    [[ -O $E8_LAB && -O $E8_CHECKPOINT && $(stat -c %a "$E8_LAB") == 700 ]]
    e8_check_driver_revision "$E8_A"
    check_prerequisites "$1"
fi
bash tools/e8/require-ce.sh
: "${E7_CE_CONTAINER:?}" "${E8_DISPOSABLE_CE_ID:?}"
: "${E7_CE_CREDS:?four confirmed fixture users}" "${E8_CI_EXE:?}" "${E8_EXE:?}"
[[ $E8_DISPOSABLE_CE_ID =~ ^[0-9a-f]{64}$ ]]
[[ $(docker inspect -f '{{.Id}}' "$E7_CE_CONTAINER") == "$E8_DISPOSABLE_CE_ID" ]]
[[ -x $E8_CI_EXE && -x $E8_EXE && -x $FORGE_BIN && -x $E7_EXE ]]
export CE_REVERSE_CONTAINER=$E8_DISPOSABLE_CE_ID CE_REVERSE_URL=http://127.0.0.1:3457
export E8_OUTPUT=$E8_LAB/converted FBASE=$E8_LAB/reverse E8_CE_HTTP_PORT=3457
unset E8_TRACE_SUPPLEMENT E8_REPLAY PGOPTIONS E8_PAIR_ID
source tools/e8/reverse/slot.sh
# The checkpoint path keeps PostgreSQL online with all CE writers fenced.
target_sql() {
    docker exec "$CE_REVERSE_CONTAINER" gitlab-psql -XqAt -v ON_ERROR_STOP=1 -d gitlabhq_production "$@"
}
require_parked_slot
if [[ $# == 0 ]]; then
    [[ ! -e $E8_LAB && ! -e $E8_CHECKPOINT ]]
    projects=$(target_sql -c 'SELECT count(*) FROM projects')
    [[ $projects == 0 ]]
    check_unchanged_server
    mkdir -m 700 "$E8_LAB"
    echo "Private paired run in $E8_LAB"

    # A alone is intentionally nonzero. Continue only on a complete, fenced A.
    # A checkpoint restart must never join two different recovery intervals.
    attempt=$(< /proc/sys/kernel/random/uuid)
    export E8_PAIR_ID=${attempt//-/}
    status=0
    bash tools/e7/run.sh exchange || status=$?
    [[ $status == 1 ]]
    e8_check_driver_revision "$E8_A"
else
    [[ ! -e $E8_OUTPUT && ! -e $FBASE && ! -e $E8_LAB/b && ! -e $E8_CHECKPOINT/reader ]]
    [[ $(docker exec "$E8_DISPOSABLE_CE_ID" gitlab-ctl status | awk -F'[: ]+' '/^run:/{print $2}' || true) == postgresql ]]
fi
e8_check_ui_clients "$E8_A"
e8_check_transport_clients "$E8_A"
check_unchanged_server
check_recorded_server
jq -e '.error=="" and .rounds.B==null and .rounds.A!=null and
    ([.exchange.ce_to_forge,.exchange.forge_to_ce] | all(.direct |
        .restore=="passed" and .passed==false and .compatible==false and .projects==4)) and
    (.exchange.ce_to_forge.direct | .startup=="blocked before SQLx migration" and
        .projects_id=="bigint" and .sqlx_migrations_absent==true and
        .error=="incompatible schema: projects.id is bigint, GitCrab requires UUID") and
    .exchange.forge_to_ce.direct.sqlstate=="42P07"' "$E8_A" >/dev/null
E7_LABEL=$(jq -er .run_id "$E8_A")
export E7_LABEL
[[ $E7_LABEL =~ ^e7[a-f0-9]{8}$ ]]
e8_verify_checkpoint "$CHECKPOINT" "$E8_A"
export PGHOST=$FBASE PGPORT=18559 PGUSER=bench PGDATABASE=postgres
export CE_REVERSE_CREDS=$FBASE/creds.json E8_SLOT=b
mkdir -m700 "$FBASE"

convert_ce() (
    local reader=$CHECKPOINT/reader
    mkdir -m700 "$reader"
    initdb --locale=C.UTF-8 -D "$reader/db" -U bench > "$reader/init.log"
    pg_ctl -D "$reader/db" -l "$reader/log" -o "-h '' -k $reader -p 18555" -w start
    trap 'pg_ctl -D "$reader/db" -m fast -w stop' EXIT
    psql -Xq -h "$reader" -p 18555 -U bench -d postgres -v ON_ERROR_STOP=1 \
        -f "$E8_CHECKPOINT/direct/ce.sql" > "$reader/restore.log"
    psql -Xq -h "$reader" -p 18555 -U bench -d postgres -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE observer LOGIN;
GRANT pg_read_all_data TO observer;
ALTER ROLE observer SET default_transaction_read_only=on;
SQL
    export E8_SOURCE="postgresql://observer@localhost/postgres?host=$reader&port=18555"
    bash tools/e8/forward.sh import
)
forward_target() {
    convert_ce
    bash tools/e8/forward.sh start
    bash tools/e8/forward.sh verify > "$E8_LAB/forward.json"
    bash tools/e8/forward.sh replay-stop
}
reverse_target() {
    bash tools/e8/reverse/fixture.sh --rotate-synthetic
    bash tools/e8/reverse/driver.sh rehearse > "$E8_LAB/reverse.log"
    pg_ctl -D "$FBASE/db" -m fast -w stop
}
started=$(e8_clock_ms)
forward_target > "$E8_LAB/forward.log" 2>&1 &
left=$!
reverse_target > "$E8_LAB/ce.log" 2>&1 &
right=$!
failed=0
wait "$left" || failed=1
wait "$right" || failed=1
(( failed == 0 ))
finished=$(e8_clock_ms)
E8_CONVERSION_MS=$((finished - started))
export E8_CONVERSION_MS
echo "$E8_CONVERSION_MS" > "$E8_LAB/transfer.ms"
for dir in "$FBASE" "$E8_OUTPUT"; do
    jq -e '.complete and .reconciled and .restarted and .original_isolated' "$dir/proof.json" >/dev/null
done
e8_verify_checkpoint "$CHECKPOINT" "$E8_A"
unset E8_PAIRED PGHOST PGPORT PGUSER PGDATABASE E7_CE_CREDS E8_MANIFEST E8_CHECKPOINT
export E7_RUN=$E8_LAB/b
bash tools/e8/resume.sh
