#!/usr/bin/env bash
# Run the actual reverse importer with isolated, local-only source and API fixtures.
set -euo pipefail
umask 077
root=$(mktemp -d "${TMPDIR:-/tmp}/e8-review.XXXXXXXX")
trap 'rm -rf -- "$root"' EXIT
cp tools/e8/reverse/reviews.sh "$root/reviews.sh"
echo 'echo "$1" >> estimate-actions' > "$root/estimates.sh"
echo '{"id":77}' > "$root/git.project"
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
              {uuid:"synthetic",author:(env.E8_TEST_MR_AUTHOR // "developer"),id:"synthetic",iid:1,
               source_branch:"topic",target_branch:"main",title:"Test",description:(if env.E8_NULL=="1" and ($sql|contains("description_is_null"))
                   then null else "" end),
               note:"Review",by:"owner",note_id:1}
              + (if $sql|contains("r.remove_source_branch") then {remove_source_branch:$remove} else {} end)
              + (if $sql|contains("r.squash") then {squash:$squash} else {} end)' ;;
        *) exit 1 ;;
    esac
}
role_of() { echo "$1"; }
project_id() { echo 77; }
api() {
    if [[ $2 != GET ]]; then echo "$2 $3" >> writes; fi
    if [[ ${BROKEN_GET:-} == "$2 $3" ]]; then
        echo "${GET_BODY:-[]}"
        return "${GET_STATUS:-18}"
    fi
    case "$2 $3" in
        'GET projects/77/merge_requests')
            if [[ -f stored ]]; then echo '[{}]'; else echo '[]'; fi ;;
        'POST projects/77/merge_requests')
            [[ ! -e stored ]]
            # CE uses the source project's default only when the preference is omitted.
            jq -ce --arg author "$1" 'if env.E8_NULL=="1" then select(has("description")|not) else . end
              | {description:null} + . + {id:123,iid:1,state:"opened",project_id:77,author:{username:$author},
              force_remove_source_branch:(if .remove_source_branch==null then true else .remove_source_branch end),
              squash:(if .squash==null then false else .squash end)}' | tee stored ;;
        'GET projects/77/merge_requests/1')
            [[ $1 == "${E8_TEST_MR_AUTHOR:-developer}" ]] || return 1
            cat stored ;;
        'GET projects/77/merge_requests/1/notes')
            [[ $1 == developer || $1 == "${E8_TEST_MR_AUTHOR:-}" ]] || return 1
            echo "$1" >> note-readers
            if [[ -f notes ]]; then cat notes; else echo '[]'; fi ;;
        'POST projects/77/merge_requests/1/notes')
            [[ $1 == owner && ! -e notes ]]
            jq -ce 'select(.body=="Review") | [. + {id:456,system:false,type:null,internal:false,author:{username:"owner"},
                project_id:77,noteable_type:"MergeRequest",noteable_id:123,noteable_iid:1}]' > notes
            if [[ ${INTERRUPT_AFTER_NOTE:-0} == 1 ]]; then return 75; fi ;;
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
# A partial transfer can print a valid empty array before curl fails.
# Neither that response nor a successful non-list means the MR is absent.
for fault in '18 []' '0 null' '0 {}'; do
    if BROKEN_GET='GET projects/77/merge_requests' GET_STATUS=${fault%% *} GET_BODY=${fault#* } \
        REMOVE=false SQUASH=false bash "$root/reviews.sh" import >/dev/null 2>&1; then
        echo "Accepted an invalid merge request list ($fault)" >&2
        exit 1
    fi
    [[ ! -s $root/writes && ! -e $root/review-map && ! -e $root/estimate-actions ]]
done
# An Owner opening the MR still needs an independent Developer read after restart.
for mode in import verify; do
    E8_TEST_MR_AUTHOR=owner REMOVE=false SQUASH=false bash "$root/reviews.sh" "$mode"
done
[[ $(<"$root/note-readers") == $'owner\nowner\ndeveloper' ]]

rm -f -- "$root/stored" "$root/review-map" "$root/notes" "$root/review-note-map" "$root/estimate-actions"
for mode in import verify; do
    E8_NULL=1 REMOVE=false SQUASH=false bash "$root/reviews.sh" "$mode"
done
jq -e 'has("description") and .description==null' "$root/stored" >/dev/null
for fault in 'del(.description)' '.description=""'; do
    jq "$fault" "$root/stored" > "$root/changed"
    mv "$root/changed" "$root/stored"
    if E8_NULL=1 REMOVE=false SQUASH=false bash "$root/reviews.sh" verify >/dev/null 2>&1; then exit 1; fi
done

for REMOVE in true false; do
    for SQUASH in true false; do
        export REMOVE SQUASH
        rm -f -- "$root/stored" "$root/review-map" "$root/estimate-actions"
        rm -f -- "$root/notes" "$root/review-note-map" "$root/writes"
        bash "$root/reviews.sh"
        jq -e --argjson r "$REMOVE" --argjson s "$SQUASH" \
            '.force_remove_source_branch==$r and .squash==$s and .description==""' "$root/stored" >/dev/null
        bash "$root/reviews.sh"
        bash "$root/reviews.sh" verify
        [[ $(<"$root/estimate-actions") == $'import\nimport' ]]
        [[ $(<"$root/writes") == $'POST projects/77/merge_requests\nPOST projects/77/merge_requests/1/notes' ]]
        jq -e '.=={source:1,target:456}' "$root/review-note-map" >/dev/null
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

# After restart the one non-system note must still belong to the mapped review.
cp "$root/good" "$root/stored"
cp "$root/review-note-map" "$root/note-mapping"
jq '. + [{id:457,system:true}]' "$root/notes" > "$root/good-notes"
cp "$root/good-notes" "$root/notes"
: > "$root/writes"
bash "$root/reviews.sh" verify
echo '{"id":78}' > "$root/git.project"
if bash "$root/reviews.sh" verify >/dev/null 2>&1; then exit 1; fi
echo '{"id":77}' > "$root/git.project"
for fault in 'empty' '[], .' '{"note":.[0]}'; do
    jq "$fault" "$root/good-notes" > "$root/notes"
    if bash "$root/reviews.sh" verify >/dev/null 2>&1; then
        echo "Accepted an invalid review note response ($fault)" >&2
        exit 1
    fi
done
for fault in '.[0].body="Changed"' '.[0].author.username="developer"' '.[0].id=458' \
    '.[0].project_id=78' '.[0].noteable_type="Issue"' '.[0].noteable_id=124' '.[0].noteable_iid=2' \
    '. + [.[0] | del(.system)]' '. + [.[0] | .system=null]' '. + [.[0] | .system="false"]' \
    '.[0].type="DiscussionNote"' '.[0].internal=true' 'del(.[0])' '. + [.[0]]'; do
    jq "$fault" "$root/good-notes" > "$root/notes"
    if bash "$root/reviews.sh" verify >/dev/null 2>&1; then
        echo "Accepted a changed review note during verification ($fault)" >&2
        exit 1
    fi
    cmp "$root/note-mapping" "$root/review-note-map"
done
cp "$root/good-notes" "$root/notes"
jq '.source=2' "$root/note-mapping" > "$root/review-note-map"
if bash "$root/reviews.sh" verify >/dev/null 2>&1; then exit 1; fi
[[ ! -s $root/writes && $(<"$root/estimate-actions") == $'import\nimport' ]]

# A mapped retry must not replace a missing note or adopt a different target ID.
cp "$root/note-mapping" "$root/review-note-map"
for fault in 'del(.[0])' '.[0].id=458'; do
    jq "$fault" "$root/good-notes" > "$root/notes"
    if bash "$root/reviews.sh" import >/dev/null 2>&1; then exit 1; fi
    cmp "$root/note-mapping" "$root/review-note-map"
    [[ ! -s $root/writes ]]
done

# The estimate receipt binds the MR before the first note is created.
jq '[. + {kind:"merge_requests",seconds:0}]' "$root/review-map" > "$root/estimate-receipt.json"
rm -f -- "$root/notes" "$root/review-note-map" "$root/stored" "$root/review-map"
: > "$root/estimate-actions"
if bash "$root/reviews.sh" import >/dev/null 2>&1; then
    echo 'Recreated a merge request already bound by the estimate receipt' >&2
    exit 1
fi
[[ ! -e $root/stored && ! -e $root/review-map && ! -s $root/writes && ! -s $root/estimate-actions ]]

# With the original MR and its map, a lost note POST response is recoverable.
cp "$root/good" "$root/stored"
cp "$root/mapping" "$root/review-map"
status=0
INTERRUPT_AFTER_NOTE=1 bash "$root/reviews.sh" import || status=$?
[[ $status == 75 && -s $root/notes && ! -e $root/review-note-map ]]
# Verification cannot repair the missing map, and a failed list cannot permit another POST.
if bash "$root/reviews.sh" verify >/dev/null 2>&1; then exit 1; fi
if BROKEN_GET='GET projects/77/merge_requests/1/notes' bash "$root/reviews.sh" import >/dev/null 2>&1; then
    echo 'Accepted a failed note lookup after a lost POST response' >&2
    exit 1
fi
[[ ! -e $root/review-note-map && $(<"$root/writes") == 'POST projects/77/merge_requests/1/notes' ]]
# A different kind of note with the same text must neither be adopted nor trigger another POST.
for fault in 'del(.[0].system)' '.[0].system=null' '.[0].system="false"' \
    '.[0].type="DiscussionNote"' '.[0].type="DiffNote"' '.[0].internal=true'; do
    body=$(jq -c "$fault" "$root/notes")
    if BROKEN_GET='GET projects/77/merge_requests/1/notes' GET_STATUS=0 GET_BODY="$body" \
        bash "$root/reviews.sh" import >/dev/null 2>&1; then
        echo "Accepted an unexpected note after a lost POST response ($fault)" >&2
        exit 1
    fi
    [[ ! -e $root/review-note-map && $(<"$root/writes") == 'POST projects/77/merge_requests/1/notes' ]]
done
bash "$root/reviews.sh" import
bash "$root/reviews.sh" verify
cmp "$root/note-mapping" "$root/review-note-map"
[[ $(<"$root/writes") == 'POST projects/77/merge_requests/1/notes' ]]

rm -f -- "$root/estimate-receipt.json"
# A completed import already bound this ID. A lost map must stop retries
# before any write, whether the target note still exists or was lost too.
jq -n --slurpfile mr "$root/review-map" --slurpfile note "$root/review-note-map" \
    '{version:1,review:$mr[0],note:$note[0]}' > "$root/relations.json"
rm -f -- "$root/review-note-map"
: > "$root/writes"
: > "$root/estimate-actions"
for state in missing present; do
    if [[ $state == missing ]]; then rm -f -- "$root/notes"; else cp "$root/good-notes" "$root/notes"; fi
    if bash "$root/reviews.sh" import >/dev/null 2>&1; then
        echo "Rebuilt a missing map after completed import ($state note)" >&2
        exit 1
    fi
    [[ ! -e $root/review-note-map && ! -s $root/writes && ! -s $root/estimate-actions ]]
done

# A queued delivery already records both IDs before relations.json is written.
rm -f -- "$root/relations.json" "$root/notes"
echo '{"mail":{"target_mr":123,"target_note":456}}' > "$root/queue-receipt"
if bash "$root/reviews.sh" import >/dev/null 2>&1; then
    echo 'Recreated a queued note after losing its mapping' >&2
    exit 1
fi
[[ ! -e $root/review-note-map && ! -s $root/writes && ! -s $root/estimate-actions ]]

# Even before the queue receipt, the note mapping rules out creating a new MR.
rm -f -- "$root/queue-receipt" "$root/review-map" "$root/stored"
cp "$root/note-mapping" "$root/review-note-map"
if bash "$root/reviews.sh" import >/dev/null 2>&1; then
    echo 'Recreated a merge request after losing its mapping' >&2
    exit 1
fi
[[ ! -e $root/review-map && ! -s $root/writes && ! -s $root/estimate-actions ]]
