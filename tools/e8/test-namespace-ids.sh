#!/usr/bin/env bash
# Check namespace reads against the IDs saved by the local workload clients.
set -euo pipefail
umask 077
source tools/e8/exchange.sh
E7_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/e8-namespaces.XXXXXXXX")
trap 'rm -rf -- "$E7_ROOT"' EXIT
E7_CREDS=$E7_ROOT/creds
E7_LABEL=e712345678
echo '{"owner":{"username":"owner"}}' > "$E7_CREDS"
mkdir "$E7_ROOT"/{ci,git,registry}
echo 21 > "$E7_ROOT/git/id"
echo 22 > "$E7_ROOT/registry/project"
echo 23 > "$E7_ROOT/ci/project"
echo '{"id":24}' > "$E7_ROOT/ui.json"
echo '{"marker":{"id":91,"iid":2,"project_id":24,"deleted":3,"retried":true}}' > "$E7_ROOT/marker.json"
e8_restored_ids | jq -e '.=={projects:{git:21,registry:22,ci:23,ui:24},marker:{id:91,iid:2,project_id:24}}' >/dev/null

e8_api() {
    [[ $1 == 200 && $2 == owner && $3 == GET ]] || return 1
    if [[ $4 == groups ]]; then
        [[ $5 == --get && $6 == --data-urlencode && $7 == "search=$E7_LABEL-team" ]] || return 1
        echo '[{"id":18,"visibility":"private","parent_id":null,"full_path":"e712345678-team-deletion_scheduled-18"}]' > "$E7_ROOT/response"
        return
    fi
    local key=${4##*-}
    [[ $4 == "owner%2F$E7_LABEL-$key" ]] || return 1
    jq -n --arg key "$key" --arg path "owner/$E7_LABEL-$key" --arg changed "$changed" '
      {id:{git:21,registry:22,ci:23,ui:24}[$key],path_with_namespace:$path,visibility:"private",
       namespace:{id:17,kind:"user",full_path:"owner"}}
      | if $changed==$key then .id=42 else . end' > "$E7_ROOT/response"
}

changed=
e8_namespace_ids | jq -e '.=={owner:17,pending_group:18}' >/dev/null
for changed in git registry ci ui; do
    if e8_namespace_ids >/dev/null; then
        echo "Accepted a different project at the $changed path" >&2
        exit 1
    fi
done
