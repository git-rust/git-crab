#!/usr/bin/env bash
# Execute from the repository root with only the private, disposable endpoints.
source tools/e8/reverse/env.sh
bash tools/e8/require-ce.sh
printf '%s\n' '{"version":1,"complete":false,"reconciled":false}' >"$FBASE/proof.json"
base=tools/e8/reverse
registry=tools/e8/reverse-registry.sh
core() {
    local phase
    for phase in identities group access repos issues reviews activity; do
        bash "$base/$phase.sh"
        if [[ $phase == access && ${E8_INTERRUPT_AFTER_ACCESS:-0} == 1 ]]; then exit 75; fi
    done
    bash "$base/auxiliary.sh" wiki snippet upload board environment release integration
    bash "$base/queues.sh" import >"$FBASE/queues.json"
}
case "${1:-}" in
    prepare)
        [[ ! -e $FBASE/db && ! -e $FBASE/version ]]
        bash "$base/checkpoint.sh" restore
        ;;
    import)
        bash "$base/checkpoint.sh"
        started=$(date +%s%3N)
        core
        bash "$base/relations.sh"
        bash "$base/late-identity.sh" import
        bash "$base/fetches.sh" import
        bash tools/e8/reverse-ci.sh >"$FBASE/ci-import.json"
        bash "$registry" import >"$FBASE/pkg-import.json"
        bash "$base/sequences.sh"
        echo "$(( $(date +%s%3N) - started ))" >>"$FBASE/import-times.ms"
        ;;
    verify)
        bash "$base/checkpoint.sh"
        bash "$registry" start >&2
        bash "$base/restart.sh"
        bash tools/e8/reverse-ci.sh verify > "$FBASE/ci-read.json"
        bash "$registry" verify > "$FBASE/pkg-read.json"
        bash "$base/proof.sh"
        ;;
    rehearse)
        # Fresh fixture. Stop once after a committed phase, then import twice.
        bash "$0" prepare
        interrupted=0
        E8_INTERRUPT_AFTER_ACCESS=1 bash "$0" import || interrupted=$?
        [[ $interrupted == 75 ]]
        bash "$0" import
        cp "$MAP" "$FBASE/first.map"
        bash "$0" import
        cmp "$FBASE/first.map" "$MAP"
        jq -e '.retried' "$FBASE/ci-import.json" >/dev/null
        jq -e '.repeated' "$FBASE/pkg-import.json" >/dev/null
        bash "$0" verify
        ;;
    *) echo 'Usage: bash tools/e8/reverse/driver.sh prepare|import|verify|rehearse' >&2; exit 2 ;;
esac
