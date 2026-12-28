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
for tool in bash jq realpath sha256sum; do
    ln -s "$(type -P "$tool")" "$root/bin/$tool"
done
printf '#!/bin/bash\nexit 42\n' > "$root/bin/mkdir"
cat > "$root/bin/psql" <<'STUB'
#!/bin/bash
case "${!#}" in
    'SHOW transaction_read_only') check=mode; echo on ;;
    'SELECT max(version) FROM schema_migrations') check=schema; echo 20261112221109 ;;
    *'count(*) FROM merge_requests'*) check=profile; echo t ;;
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
exit "$errors"
