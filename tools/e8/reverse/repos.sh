#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
workers=$(realpath "$(dirname "$0")/push-workers.jq")
cd "$FBASE"
as_git owner
limit=$(api admin GET application/settings | jq -er '.git_push_pipeline_limit | select(type=="number" and .>=0 and .==floor)')

wait_for_push() {
    local id=$1 project=$2 created=$3
    # A protected default branch can appear while another ref's pipeline
    # worker is still running. Keep CI off until the entire push has drained.
    for _ in {1..60}; do
        if docker exec "$CE_REVERSE_CONTAINER" bash -o pipefail -c '
            tail -n 6000 /var/log/gitlab/sidekiq/current | awk /CreatePipelineWorker/
        ' | jq -Rne --rawfile refs "$id.refs" --arg project "$project" --arg created "$created" \
                --argjson limit "$limit" -f "$workers" >/dev/null; then
            return 0
        fi
        sleep 1
    done
    echo "Cannot confirm completion of CE push workers for project $id" >&2
    return 1
}

jq -r '.projects | to_entries[] | [.key,.value.id,.value.path] | @tsv' "$MAP" > projects
verified=0
# target_sql uses docker exec -i. Keep the manifest off stdin or the
# first database check can consume every remaining project.
while read -r -u 3 uuid id project; do
    src=$FBASE/repos/$uuid.git
    url=$CE_REVERSE_URL/$project.git
    test -d "$src"
    git --git-dir="$src" fsck --full --no-dangling >&2
    git --git-dir="$src" for-each-ref --format='%(objectname)%09%(refname)' refs/heads refs/tags > "$id.refs"
    if [[ -s $id.refs ]]; then
        # The recovery branch and tag tips are immutable. Never force-push over a changed target.
        dst=$FBASE/mirror-$id
        if [[ ! -d $dst ]]; then
            git -c protocol.file.allow=always clone --bare -q --no-local "$src" "$dst"
            git -C "$dst" remote set-url origin "$url"
        fi
        if [[ $project == "$LFS_USER/$E7_LABEL-registry" ]]; then
            digest=$(git -C "$dst" show main:payload.bin | awk '/^oid sha256:/ {print substr($2,8)}')
            [[ $digest =~ ^[0-9a-f]{64}$ ]]
            payload=$src/forge-lfs/${digest:0:2}/${digest:2}
            [[ $(sha256sum < "$payload" |cut -d' ' -f1) == "$digest" ]]
            install -Dm600 "$payload" "$dst/lfs/objects/${digest:0:2}/${digest:2:2}/$digest"
            git -C "$dst" lfs push origin --object-id "$digest" >&2
        fi
        if [[ ! -s $id.applied ]]; then
            created=$(api owner GET "projects/$id" | jq -er 'select(.builds_access_level=="disabled") | .created_at | strings')
            # v2 ls-refs sends an upload-pack POST counted by CE as a fetch.
            [[ -z $(git -c protocol.version=0 ls-remote --refs "$url" 'refs/heads/*' 'refs/tags/*') ]] ||
                git -c protocol.version=0 ls-remote --refs "$url" 'refs/heads/*' 'refs/tags/*' | cmp - "$id.refs" >&2
            git -C "$dst" push --quiet --atomic origin 'refs/heads/*:refs/heads/*' 'refs/tags/*:refs/tags/*' >&2
            wait_for_push "$id" "$project" "$created"
            [[ $(target_sql -c 'SELECT NOT EXISTS (SELECT FROM p_ci_pipelines) AND NOT EXISTS (SELECT FROM p_ci_builds)') == t ]]
            sha256sum "$id.refs" > "$id.applied"
        fi
        sha256sum --check --status "$id.applied"
        git -c protocol.version=0 ls-remote --refs "$url" 'refs/heads/*' 'refs/tags/*' | cmp - "$id.refs" >&2
        jq -e 'has("main") and all(.[]; .push_access_level==40 and .merge_access_level==40 and .allow_force_push==false)' \
            "$src/forge-protected-branches.json" >/dev/null
        # CE's post-receive worker creates the default rule. A competing POST
        # can succeed at the same time and leave two identical main rules.
        for _ in {1..60}; do
            api owner GET "projects/$id/protected_branches" > "$id.protected"
            if jq -e 'any(.[]; .name=="main")' "$id.protected" >/dev/null; then break; fi
            sleep 1
        done
        jq -e '[.[]|select(.name=="main")]|length==1' "$id.protected" >/dev/null || {
            echo "Missing or duplicate CE default branch protection for project $id" >&2
            exit 1
        }
        while read -r branch; do
            if ! jq -e --arg b "$branch" 'any(.[];.name==$b)' "$id.protected" >/dev/null; then
                jq -n --arg name "$branch" '{name:$name,push_access_level:40,merge_access_level:40}' |
                    api owner POST "projects/$id/protected_branches" --json @- >/dev/null
            fi
        done < <(jq -r 'keys[]|select(.!="main")' "$src/forge-protected-branches.json")
        api owner GET "projects/$id/protected_branches" |jq -e --slurpfile rules "$src/forge-protected-branches.json" \
          '(map(.name)|sort)==($rules[0]|keys) and all(.[];
            (.push_access_levels|map(.access_level))==[40] and (.merge_access_levels|map(.access_level))==[40]
            and .allow_force_push==false)' >/dev/null
    else
        api owner GET "projects/$id" |jq -e '.empty_repo' >/dev/null
    fi
    if ! api owner GET "projects/$id" |jq -e '.builds_access_level=="enabled"' >/dev/null; then
        api owner PUT "projects/$id" --json '{"builds_access_level":"enabled"}' |jq -e '.builds_access_level=="enabled"' >/dev/null
    fi
    echo "$id Git and protected refs matched" >&2
    ((verified+=1))
done 3< projects </dev/null
[[ $verified == "$(jq '.projects | length' "$MAP")" ]]
