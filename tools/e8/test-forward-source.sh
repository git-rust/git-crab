#!/usr/bin/env bash
# Exercise the real forward preflight without a server or database.
set -euo pipefail
umask 077
driver=$(cd "$(dirname "$0")" && pwd)
root=$(mktemp -d "${TMPDIR:-/tmp}/e8-forward.XXXXXXXX")
trap 'rm -rf -- "$root"' EXIT
mkdir -p "$root/run/tools/e8" "$root/checkpoint/direct" "$root/bin"
cd "$root/run"
: > tools/e8/require-ce.sh
echo '{"origin":"e712345678-ce","projects":{"ci":1,"git":2,"registry":3,"ui":4},
       "marker":{"id":10,"project_id":4,"iid":1,"deleted":2},"work_item":3}' > manifest
sha256sum "$PWD/manifest" > "$root/checkpoint/SHA256SUMS"
cp "$root/checkpoint/SHA256SUMS" "$root/checkpoint/direct/"

# Allow only the preflight tools. The first staging command is a sentinel.
for tool in bash jq grep realpath sha256sum; do
    ln -s "$(type -P "$tool")" "$root/bin/$tool"
done
printf '#!/bin/bash\nexit 42\n' > "$root/bin/mkdir"
cat > "$root/bin/psql" <<'STUB'
#!/bin/bash
case "${!#}" in
    'SHOW transaction_read_only') check=mode; echo on ;;
    'SELECT max(version) FROM schema_migrations') check=schema; echo 20261112221109 ;;
    *'count(*) FROM merge_requests'*) check=profile; echo t ;;
    *'pg_postmaster_start_time()'*)
        check=restart
        case $FAIL_QUERY in
            disconnected) exit 2 ;;
            empty) exit 0 ;;
            unchanged) echo 1800000000000000 ;;
            earlier) echo 1799999999999999 ;;
            invalid) echo unexpected ;;
            *) echo 1800000000000001 ;;
        esac ;;
    'SHOW data_directory') check=directory; echo "$E8_OUTPUT/db" ;;
    *) exit 2 ;;
esac
if [[ $FAIL_QUERY == "$check" ]]; then exit 3; fi
STUB
chmod 700 "$root/bin/psql" "$root/bin/mkdir"
errors=0
for query in none mode schema profile; do
    status=0
    env -i PATH="$root/bin" E7_LABEL=e712345678 E8_OUTPUT="$root/staging" FORGE_BIN=unused \
        E8_SOURCE=unused E8_CHECKPOINT="$root/checkpoint" E8_MANIFEST="$PWD/manifest" \
        E7_CE_CREDS=unused FAIL_QUERY="$query" bash "$driver/forward.sh" import || status=$?
    expected=3
    if [[ $query == none ]]; then expected=42; fi
    if [[ $status != "$expected" ]]; then
        echo "Unexpected forward preflight status $status for $query (expected $expected)" >&2
        errors=1
    fi
done
# Stop at the first step after the restart proof, before any other target checks.
cp "$driver/forward-verify.sh" tools/e8/
echo 'exit 42' > tools/e8/snippet-sequence.sh
work=$root/staging
mkdir -p "$work/registries/forge"
cp manifest "$work/manifest.json"
touch "$work/prepared"
echo 10 > "$work/initial-server"
echo 11 > "$work/server.pid"
echo 12 > "$work/initial-registry"
echo 13 > "$work/registries/forge/registry.pid"
for query in none disconnected restart empty unchanged baseline directory earlier invalid malformed missing changed owner; do
    echo 1800000000000000 > "$work/initial-db"
    echo '{"owner":{"username":"owner"}}' > "$work/credentials.json"
    case $query in
        baseline) : > "$work/initial-db" ;;
        malformed) echo corrupt > "$work/initial-db" ;;
        owner) echo '{}' > "$work/credentials.json" ;;
    esac
    (cd "$work" && sha256sum manifest.json credentials.json > SHA256SUMS)
    if [[ $query != missing ]]; then (cd "$work" && sha256sum initial-db >> SHA256SUMS); fi
    if [[ $query == changed ]]; then echo 1799999999999999 > "$work/initial-db"; fi
    echo '{"complete":true}' > "$work/proof.json"
    status=0
    env -i PATH="$root/bin" E7_LABEL=e712345678 E8_OUTPUT="$work" FORGE_BIN=unused \
        FAIL_QUERY="$query" bash "$driver/forward.sh" verify || status=$?
    case $query in
        none) expected=42 ;;
        disconnected) expected=2 ;;
        restart|directory) expected=3 ;;
        *) expected=1 ;;
    esac
    if [[ $status != "$expected" ]]; then
        echo "Unexpected restart status $status for $query (expected $expected)" >&2
        errors=1
    elif [[ $query != none ]]; then
        jq -e '.complete==false and .failed=="restart"' "$work/proof.json" >/dev/null
    fi
done
exit "$errors"
