#!/usr/bin/env bash
# Exercise the Forge loopback receiver in the same order as warm-up and round A.
set -euo pipefail
umask 077
source tools/e8/exchange.sh
export E7_RUN
E7_RUN=$(mktemp -d /tmp/e8-hooks.XXXXXXXX)
trap 'rm -rf -- "$E7_RUN"' EXIT
export E7_SIDE=forge E7_ROOT=$E7_RUN/forge E8_PAIRED=1 E8_REPLAY=0
E8_CHECKPOINT=$E7_RUN/checkpoint
mkdir -p "$E7_ROOT" "$E8_CHECKPOINT"/{ce,fence}
touch "$E8_CHECKPOINT"/{ce.tar,ce-registry.tar,forge.tar,ce/issues,fence/queues,fence/watermark}

check_binding() (
    cd "$E8_CHECKPOINT" || exit 1
    mkdir direct
    echo ce > direct/ce.sql
    echo forge > direct/forge.sql
    (cd direct && sha256sum ce.sql forge.sql > SHA256SUMS)
    jq -n --rawfile hashes SHA256SUMS --arg ce "$(sha256sum <direct/ce.sql)" \
        --arg forge "$(sha256sum <direct/forge.sql)" '
        .exchange.checkpoint.sha256=($hashes|split("\n")|map(select(length>0)|split("  "))|
            map({key:.[1],value:.[0]})|from_entries) |
        .exchange.ce_to_forge.direct.source_sha256=$ce[:64] |
        .exchange.forge_to_ce.direct.source_sha256=$forge[:64]' > A.json
    # Conversion logs and reader output live alongside the sealed inputs.
    mkdir reader
    touch conversion.log partial.json reader/temp.tar
    e8_verify_checkpoint "$PWD" A.json
    cp SHA256SUMS original
    cp direct/SHA256SUMS direct/original
    local file
    for file in ce/artifact-locks.json ./extra.tar forge-deliveries.json; do
        [[ ! -e $file ]] || continue
        touch "$file"
        if e8_verify_checkpoint "$PWD" A.json 2>/dev/null; then
            echo "Accepted a new unsealed input $file" >&2
            exit 1
        fi
        mv "$file" reader/
    done
    shopt -s nullglob
    for file in ./ce.tar ./forge.tar fence/queues direct/ce.sql direct/forge.sql forge-deliveries.json; do
        [[ -f $file ]] || continue
        mv "$file" saved
        # A stale copy can have a self-consistent manifest but different Redis counters.
        echo changed > "$file"
        sha256sum ./*.tar ce/* fence/{queues,watermark} forge-*.json > SHA256SUMS
        (cd direct && sha256sum ce.sql forge.sql > SHA256SUMS)
        if e8_verify_checkpoint "$PWD" A.json 2>/dev/null; then
            echo "Accepted a replacement $file with refreshed digests" >&2
            exit 1
        fi
        mv saved "$file"
        cp original SHA256SUMS
        cp direct/original direct/SHA256SUMS
    done
    grep -v '  ./ce.tar$' original > SHA256SUMS
    if e8_verify_checkpoint "$PWD" A.json >/dev/null 2>&1; then exit 1; fi
    cat original original > SHA256SUMS
    if e8_verify_checkpoint "$PWD" A.json >/dev/null 2>&1; then exit 1; fi
    cp original SHA256SUMS
    echo changed > ./ce.tar
    if e8_verify_checkpoint "$PWD" A.json >/dev/null 2>&1; then exit 1; fi
)

receive() {
    local kind=$1 project=$2 key=$3 body=$4 digest change
    source tools/e8/receiver.sh
    curl -qfsS --noproxy '*' --max-time 5 http://127.0.0.1:39623/issue --data-binary "$body" \
        -H "X-Gitlab-Event: ${kind^} Hook" -H "Idempotency-Key: $key" -H "webhook-id: $key" >/dev/null
    wait "$listener"
    digest=$(printf %s "$body" | sha256sum)
    jq -n --arg key "$key" --arg kind "$kind" --argjson data "$body" '
        [{request_headers:{"Idempotency-Key":$key,"webhook-id":$key},trigger:($kind+"_hooks"),
          response_status:"200",request_data:($data|del(.text))}]' > "$E7_ROOT/event"
    jq '.[0].request_headers["Idempotency-Key"]="different"' "$E7_ROOT/event" > "$E7_ROOT/response"
    if e8_record_delivery "$kind" "$project"; then echo 'Accepted a mismatched key' >&2; exit 1; fi
    local -a changes=('.object_kind="other"')
    if [[ $kind == issue ]]; then
        changes+=('.object_attributes.action="close"' '.object_attributes.title="Another"'
                  '.object_attributes.iid=2' '.object_attributes.project_id=13')
    else
        changes+=('.before=("b"*40)' '.ref="refs/heads/another"' '.project_id=11')
    fi
    for change in "${changes[@]}"; do
        jq ".[0].request_data |= ($change)" "$E7_ROOT/event" > "$E7_ROOT/response"
        if e8_record_delivery "$kind" "$project"; then
            echo "Accepted a mismatched $kind journal at $change" >&2
            exit 1
        fi
    done
    cp "$E7_ROOT/event" "$E7_ROOT/response"
    if e8_record_delivery "$kind" 100; then echo 'Accepted a mismatched project' >&2; exit 1; fi
    e8_record_delivery "$kind" "$project"
    jq -e --arg digest "${digest%% *}" '.payload_sha256==$digest and
        (keys==["commit_sha","journal_sha256","object_id","object_kind","payload_sha256","project_id","source_id"])' \
        "$E7_ROOT/$kind.delivery" >/dev/null
}

receive push 13 11111111-1111-4111-8111-111111111111 \
    '{"ref":"refs/heads/e8-proof-a","before":"0000000000000000000000000000000000000000", "after":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","project_id":13,"project":{"id":13},"object_kind":"push","text":"café"}'
receive issue 11 22222222-2222-4222-8222-222222222222 \
    '{"object_attributes":{"id":7,"iid":1,"project_id":11,"action":"open","title":"Issue"},"project":{"id":11},"object_kind":"issue","text":"private fixture"}'
journal=$(jq -cS '.[0].request_data' "$E7_ROOT/response" | sha256sum)
e8_hash_checkpoint
(
    cd "$E8_CHECKPOINT"
    sha256sum --quiet -c SHA256SUMS
    grep -Eq '^[0-9a-f]{64}  forge-deliveries.json$' SHA256SUMS
    jq -e --arg digest "${journal%% *}" '.[0].journal_sha256==$digest and .[1].journal_sha256==null' \
        forge-deliveries.json >/dev/null
    jq -e 'map([.object_kind,.object_id,.project_id,.commit_sha])==
        [["issue_hooks",7,11,null],["push_hooks",13,13,("a"*40)]]' forge-deliveries.json >/dev/null
)
check_binding
E8_PAIRED=0
E8_CHECKPOINT=$E7_RUN/unpaired
mkdir -p "$E8_CHECKPOINT"/{ce,fence}
touch "$E8_CHECKPOINT"/{ce.tar,ce-registry.tar,forge.tar,ce/issues,fence/queues,fence/watermark}
e8_hash_checkpoint
[[ ! -e $E8_CHECKPOINT/forge-deliveries.json ]]
(cd "$E8_CHECKPOINT" && sha256sum --quiet -c SHA256SUMS)
check_binding
echo 'Verified both private webhook receipts and the unpaired checkpoint format.'
