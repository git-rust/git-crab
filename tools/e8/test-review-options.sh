#!/usr/bin/env bash
# Run the actual reverse importer with isolated, local-only source and API fixtures.
set -euo pipefail
umask 077
root=$(mktemp -d "${TMPDIR:-/tmp}/e8-review.XXXXXXXX")
trap 'rm -rf -- "$root"' EXIT
cp tools/e8/reverse/reviews.sh "$root/reviews.sh"
: > "$root/estimates.sh"
cat > "$root/env.sh" <<'STUB'
set -euo pipefail
FBASE=$(dirname "$0")
source_sql() {
    case $2 in
        'SELECT count(*) FROM reviews'|'SELECT count(*) FROM review_comments')
            echo 1 ;;
        *'FROM reviews r JOIN review_comments n'*)
            jq -cn --argjson remove "$REMOVE" --argjson squash "$SQUASH" --arg sql "$2" '
              {uuid:"synthetic",author:"developer",id:"synthetic",iid:1,
               source_branch:"topic",target_branch:"main",title:"Test",description:"",
               note:"Review",by:"owner",note_id:1}
              + (if $sql|contains("r.remove_source_branch") then {remove_source_branch:$remove} else {} end)
              + (if $sql|contains("r.squash") then {squash:$squash} else {} end)' ;;
        *) exit 1 ;;
    esac
}
role_of() { echo "$1"; }
project_id() { echo 77; }
api() {
    case "$2 $3" in
        'GET projects/77/merge_requests')
            if [[ -f stored ]]; then echo '[{}]'; else echo '[]'; fi ;;
        'POST projects/77/merge_requests')
            [[ ! -e stored ]]
            # CE uses the source project's default only when the preference is omitted.
            jq -ce '. + {id:123,iid:1,state:"opened",project_id:77,author:{username:"developer"},
              force_remove_source_branch:(if .remove_source_branch==null then true else .remove_source_branch end),
              squash:(if .squash==null then false else .squash end)}' | tee stored ;;
        'GET projects/77/merge_requests/1')
            cat stored ;;
        'GET projects/77/merge_requests/1/notes')
            echo '[{"id":456,"system":false,"body":"Review","author":{"username":"owner"}}]' ;;
        *) exit 1 ;;
    esac
}
STUB
for REMOVE in true false; do
    for SQUASH in true false; do
        export REMOVE SQUASH
        rm -f -- "$root/stored"
        bash "$root/reviews.sh"
        jq -e --argjson r "$REMOVE" --argjson s "$SQUASH" \
            '.force_remove_source_branch==$r and .squash==$s' "$root/stored" >/dev/null
        bash "$root/reviews.sh"
        for field in force_remove_source_branch squash; do
            jq --arg field "$field" '.[$field] |= not' "$root/stored" >"$root/altered"
            mv "$root/stored" "$root/good"
            mv "$root/altered" "$root/stored"
            if bash "$root/reviews.sh"; then
                echo "Retry silently accepted a changed MR preference" >&2
                exit 1
            fi
            mv "$root/good" "$root/stored"
        done
    done
done
