#!/usr/bin/env bash
# Run the actual reverse importer with isolated, local-only source and API fixtures.
set -euo pipefail
umask 077
root=$(mktemp -d "${TMPDIR:-/tmp}/e8-review.XXXXXXXX")
trap 'rm -rf -- "$root"' EXIT
cp tools/e8/reverse/reviews.sh "$root/reviews.sh"
echo 'echo "$1" >> estimate-actions' > "$root/estimates.sh"
cat > "$root/env.sh" <<'STUB'
set -euo pipefail
FBASE=$(dirname "$0")
source_sql() {
    case $2 in
        'SELECT count(*) FROM reviews'|'SELECT count(*) FROM review_comments')
            echo 1
            if [[ ${FAIL_COUNT:-} == "${2##* }" ]]; then return 3; fi ;;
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
reject_change() {
    for mode in import verify; do
        if bash "$root/reviews.sh" "$mode" >/dev/null 2>&1; then
            echo "Accepted a missing or inconsistent merge request during $mode" >&2
            exit 1
        fi
        cmp "$root/mapping" "$root/review-map"
    done
}
# A failed SQL read can still print the expected count. Stop before writing to the target.
for table in reviews review_comments; do
    if FAIL_COUNT=$table REMOVE=false SQUASH=false bash "$root/reviews.sh" >/dev/null; then
        echo "Accepted a failed $table count" >&2
        exit 1
    fi
    [[ ! -e $root/stored && ! -e $root/review-map && ! -e $root/estimate-actions ]]
done
for REMOVE in true false; do
    for SQUASH in true false; do
        export REMOVE SQUASH
        rm -f -- "$root/stored" "$root/review-map" "$root/estimate-actions"
        bash "$root/reviews.sh"
        jq -e --argjson r "$REMOVE" --argjson s "$SQUASH" \
            '.force_remove_source_branch==$r and .squash==$s and .description==""' "$root/stored" >/dev/null
        bash "$root/reviews.sh"
        bash "$root/reviews.sh" verify
        [[ $(<"$root/estimate-actions") == $'import\nimport' ]]
        cp "$root/review-map" "$root/mapping"
        mv "$root/stored" "$root/good"
        for field in force_remove_source_branch squash; do
            jq --arg field "$field" '.[$field] |= not' "$root/good" > "$root/stored"
            reject_change
        done
    done
done
for fault in '.id=124' '.project_id=42' 'del(.force_remove_source_branch)' '.squash=null' \
    'del(.description)' '.description=false' '.description=null' '.description="changed"'; do
    jq "$fault" "$root/good" > "$root/stored"
    reject_change
done
rm -f -- "$root/stored"
reject_change
[[ ! -e $root/stored ]]
[[ $(<"$root/estimate-actions") == $'import\nimport' ]]
