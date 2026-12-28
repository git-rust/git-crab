#!/usr/bin/env bash
# Inspect inherited objects without a write. Each check runs in its own shell
# so an early HTTP failure cannot hide differences in the other stores.
set -euo pipefail
umask 077
source tools/e8/exchange.sh
: "${E7_ROOT:?}" "${E7_CREDS:?}" "${E7_LABEL:?}"
source_json=$E7_ROOT/source.json
response=$E7_ROOT/response
git=$(<"$E7_ROOT/git/id")
registry=$(<"$E7_ROOT/registry/project")
ui=$(jq -er '.id' "$E7_ROOT/ui.json")
issue=$(jq -er .work_item "$source_json")
marker=$(jq -er .marker.iid "$source_json")
get() { e8_api 200 "$1" GET "$2"; }
check() { jq -e "$@" "$response" >/dev/null; }

# Converted targets can remap global IDs. Use the target observed before enrollment.
verify_marker_edit() {
    check --slurpfile a "$source_json" --slurpfile target "$E7_ROOT/marker.json" '
        .title==$a[0].origin and .description=="Updated after transfer"
        and ({id,iid,project_id}==($target[0].marker|{id,iid,project_id}))'
}

verify_guide() {
    get reporter "$git/wikis/Guide"
    check '.slug=="Guide" and .title=="Guide" and .content=="Review steps" and .format=="markdown"'
}

verify_issue_cleanup() {
    local state
    get owner "$ui/labels"
    check '.==[]'
    for state in pending done; do
        get owner "todos?project_id=$ui&type=Issue&state=$state"
        check '.==[]'
    done
}

verify_membership() {
    local id suffix
    get owner "$git"
    check '.shared_with_groups==[] and .visibility=="private" and .pages_access_level=="private"'
    for id in "$git" "$registry"; do
        get owner "$id/members"
        check --slurpfile c "$E7_CREDS" '
          ([.[] | [.username,.access_level]]|sort)==
          ([[$c[0].owner.username,50],[$c[0].developer.username,30],[$c[0].reporter.username,20]]|sort)'
        e8_api 404 outsider GET "$id"
    done
    get owner "$git/repository/branches/main"
    e8_api 404 outsider GET "$git/repository/branches/main"
    for suffix in "$@"; do
        e8_api 404 owner GET "$git/repository/branches/$E7_LABEL-granted$suffix"
        e8_api 404 owner GET "$git/repository/branches/$E7_LABEL-denied$suffix"
        local home
        for home in "$(jq -er .owner.username "$E7_CREDS")" "$E7_LABEL-team$suffix/grants"; do
            e8_api 404 owner GET "$(jq -nr --arg p "$home/$E7_LABEL-move$suffix" '$p|@uri')"
        done
    done
}

verify_ci_settings() {
    local resource round
    for resource in variables triggers; do
        get owner "$git/$resource"
        check '.==[]'
        e8_api 404 outsider GET "$git/$resource"
    done
    for round in "$@"; do
        e8_api 404 owner GET "$git/variables/E8_CHECK_$round"
    done
}

verify_release() {
    local tag=$1 round=$2
    get reporter "$git/releases/$tag"
    check --arg tag "$tag" --slurpfile a "$source_json" '
        .tag_name==$tag and .description=="First" and .commit.id==$a[0].git.main and .assets.links==[]'
    get owner "$git/releases/$tag/assets/links"
    check '.==[]'
    e8_api 404 owner GET "$git/releases/$tag/downloads/bin/check-$round.bin"
}

verify_environments() {
    get reporter "$git/environments"
    check --argjson names "$1" 'map(.name) | sort == $names'
    check 'all(.[]; .state=="available")'
}

verify_no_schedules() {
    get owner "$git/pipeline_schedules"
    check '.==[]'
    e8_api 404 outsider GET "$git/pipeline_schedules"
}

verify_pending_group() {
    local name="$E7_LABEL-team$1" id marked= role
    if [[ -z $1 ]]; then
        case "$E7_SIDE" in
            ce)
                id=$(jq -er .target "$FBASE/group.map")
                marked=$(jq -er .marked_on "$FBASE/group.map") ;;
            forge)
                id=$(jq -er .id "$E8_OUTPUT/ce/group")
                marked=$(jq -er .marked_on "$E8_OUTPUT/ce/group") ;;
            *) return 1 ;;
        esac
        [[ $marked =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]
    else
        e8_api 200 owner GET groups --get --data-urlencode "search=$name"
        id=$(jq -er --arg name "$name" '
            map(select(.full_path==($name+"-deletion_scheduled-"+(.id|tostring))))
            | select(length==1) | .[0].id' "$response")
    fi
    [[ $id =~ ^[1-9][0-9]*$ ]]
    get owner "groups/$id"
    check --arg name "$name" --argjson id "$id" --arg marked "$marked" '
        .id==$id and .full_path==($name+"-deletion_scheduled-"+($id|tostring))
        and .parent_id==null and .visibility=="private"
        and (.marked_for_deletion_on | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$"))
        and ($marked=="" or .marked_for_deletion_on==$marked)'
    get owner "groups/$id/members/all"
    check --slurpfile c "$E7_CREDS" 'length==1 and .[0].id==$c[0].owner.id
        and .[0].username==$c[0].owner.username and .[0].access_level==50 and .[0].expires_at==null'
    for role in outsider developer reporter; do
        e8_api 404 "$role" GET "groups/$id"
    done
}

case "$1" in
    projects)
        owner=$(jq -er .owner.username "$E7_CREDS")
        for name in git registry ui ci; do
            get owner "$owner%2F$E7_LABEL-$name"
            check --arg path "$owner/$E7_LABEL-$name" '.path_with_namespace==$path and .visibility=="private"'
            id=$(jq -er .id "$response")
            e8_api 404 outsider GET "$id"
        done ;;
    issues)
        verify_issue_cleanup
        get owner "$ui/issues"
        check --slurpfile a "$source_json" --slurpfile target "$E7_ROOT/marker.json" 'length==2 and
            any(.[]; .iid==$a[0].work_item and .title==$a[0].ui.title and .description==$a[0].ui.description and .state==$a[0].ui.state)
            and any(.[]; .iid==$a[0].marker.iid and .title==$a[0].origin and (.id|type=="number" and .>0 and .==floor)
                and has("description") and (.description==null or .description=="")
                and ({id,iid,project_id}==($target[0].marker|{id,iid,project_id})))'
        get owner "$ui/issues/$issue/resource_state_events?per_page=100"
        check 'length==44 and ([.[].id]|unique|length)==44' ;;
    wiki) verify_guide ;;
    snippets)
        get owner "$git/snippets"
        id=$(jq -er 'map(select(.title=="Example" and .visibility=="private")) | select(length==1) | .[0].id' "$response")
        get owner "$git/snippets/$id/raw"
        printf 'example' | cmp - "$response"
        printf '%s\n' "$id" > "$E7_ROOT/inherited-snippet" ;;
    boards)
        get owner "$ui/boards"
        check 'any(.[]; .name=="Delivery")' ;;
    merge_request)
        get developer "$git/merge_requests"
        iid=$(jq -er 'map(select(.title=="Review" and .source_branch=="feature-01" and .target_branch=="main"))
                       | select(length==1) | .[0].iid' "$response")
        get developer "$git/merge_requests/$iid/notes"
        check 'map(select(.body=="Please review" and .system==false)) | length==1' ;;
    release) verify_release v1 A ;;
    membership)
        bash tools/e7/git.sh revoked-read
        verify_membership ""
        verify_pending_group "" ;;
    protected_ref)
        get developer "$git/repository/branches/feature-02"
        check '.protected and .can_push==false' ;;
    environment) verify_environments '["staging"]' ;;
    ci_schedules)
        jq -e '.supplemental.ci_schedules.passed==true' "$source_json" >/dev/null
        verify_no_schedules ;;
    lfs)
        get reporter "$registry/repository/branches/main"
        check --slurpfile a "$source_json" '.commit.id==$a[0].supplemental.lfs.commit'
        get reporter "$registry/repository/files/payload.bin/raw?ref=main&lfs=true"
        [[ $(sha256sum < "$response" | cut -d' ' -f1) == "$(jq -er .supplemental.lfs.content_sha256 "$source_json")" ]] ;;
    ci_settings) verify_ci_settings A ;;
    notifications)
        get owner "$ui/issues/$issue"
        check '.subscribed==false' ;;
    integration)
        get owner "$ui/integrations/external-wiki"
        check '.active and .properties.external_wiki_url=="http://127.0.0.1:39623/help"' ;;
    delivery)
        get owner "$git/hooks"
        id=$(jq -er 'select(length==1) | .[0] | select(.issues_events and .url=="http://127.0.0.1:39623/issue") | .id' "$response")
        get owner "$git/hooks/$id/events"
        check --arg title "$E7_LABEL-delivery" 'length==1 and .[0].response_status=="200" and
            .[0].request_data.object_attributes.title==$title'
        printf '%s\n' "$id" > "$E7_ROOT/inherited-hook" ;;
    fresh)
        [[ $E8_REPLAY == 1 ]]
        jq -e --arg label "$E7_LABEL" '.passed and .run_id==$label' "$E7_RUN/admitted.json" >/dev/null
        e8_api 201 owner POST "$ui/issues" --json '{"title":"Disposable after exchange"}'
        next=$(jq -er --slurpfile a "$source_json" '.iid | select(.>$a[0].marker.deleted)' "$response")
        for _ in 1 2; do
            e8_api 200 owner PUT "$ui/issues/$next" --json '{"title":"Round B retry"}'
            check '.title=="Round B retry"'
        done
        e8_api 404 outsider PUT "$ui/issues/$next" --json '{"title":"Denied"}'
        get owner "$ui/issues"
        check --argjson iid "$next" 'length==3 and ([.[] | select(.iid==$iid and .title=="Round B retry")]|length)==1'
        printf '%s\n' "$next" > "$E7_ROOT/disposable" ;;
    post_restart)
        verify_guide
        verify_release v1 A
        verify_release v2 B
        verify_environments '["staging","staging-b"]'
        verify_issue_cleanup
        verify_no_schedules
        bash tools/e7/git.sh revoked-durable
        verify_membership "" -b
        verify_pending_group ""
        verify_ci_settings A B
        verify_pending_group -b
        e8_api 404 owner GET "$ui/issues/$(<"$E7_ROOT/new-deletion")"
        e8_api 404 owner GET "$ui/issues/$(jq -er .marker.deleted "$source_json")"
        get owner "$git/hooks"
        id=$(jq -er 'select(length==1)|.[0]|select(.issues_events)|.id' "$response")
        get owner "$git/hooks/$id/events"
        check --arg title "$E7_LABEL-delivery-b" 'length==1 and .[0].response_status=="200"
            and .[0].request_data.object_attributes.title==$title' ;;
    edit|durable)
        # Update the opposite origin's marker without replacing its identifying title.
        [[ $E8_REPLAY == 1 && -s $E7_RUN/admitted.json ]]
        jq -e --arg label "$E7_LABEL" '.passed and .run_id==$label' "$E7_RUN/admitted.json" >/dev/null
        id=$(<"$E7_ROOT/inherited-snippet")
        [[ $id =~ ^[1-9][0-9]*$ ]]
        if [[ $1 == edit ]]; then
            e8_api 404 outsider DELETE "$git/snippets/$id"
            get owner "$git/snippets/$id/raw"
            printf 'example' | cmp - "$response"
            e8_api 204 owner DELETE "$git/snippets/$id"
            e8_api 200 owner PUT "$ui/issues/$marker" --json '{"description":"Updated after transfer"}'
            verify_marker_edit
        fi
        e8_api 404 owner GET "$git/snippets/$id"
        get owner "$ui/issues/$marker"
        verify_marker_edit ;;
    *) exit 2 ;;
esac
