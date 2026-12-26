#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
source "$(dirname "$0")/../revoke-record.sh"
source "$(dirname "$0")/../callouts.sh"
grants_filter=$(realpath "$(dirname "$0")/project-grants.jq")
cd "$FBASE"
restore_revoked ce target_sql revoked-pat
restore_callouts ce target_sql callouts
# Restore direct CE grants as imported, never assign access to make a probe pass.
source_sql -F $'\t' -c "SELECT project_id,username,CASE role WHEN 'writer' THEN 30 WHEN 'reader' THEN 20 ELSE 0 END
    FROM members WHERE expires_at IS NULL ORDER BY 1,2" > members
[[ $(wc -l <members) == 4 && $(source_sql -c 'SELECT count(*) FROM members') == 4 ]]
while read -r uuid name level; do
    project=$(project_id "$uuid")
    member=$(jq -er --arg name "$name" '.users[$name]' "$MAP")
    [[ $level == 30 || $level == 20 ]]
    if ! api owner GET "projects/$project/members" | jq -e --argjson m "$member" 'any(.[];.id==$m)' >/dev/null; then
        api owner POST "projects/$project/members" --json "{\"user_id\":$member,\"access_level\":$level}" >/dev/null
    fi
done < members
source_sql -F $'\t' -c 'SELECT api_id,actor,greatest(direct_level,group_level) FROM project_membership ORDER BY api_id,actor COLLATE "C"' > source.grants
jq -r '.projects | .[] | [.id,.api_id] | @tsv' "$MAP" | while read -r id api_id; do
    api owner GET "projects/$id/members/all?per_page=100" | jq -er --arg id "$api_id" -f "$grants_filter"
done | LC_ALL=C sort > target.grants
cmp source.grants target.grants >&2
[[ $(wc -l <target.grants) == 8 ]]
source_sql -c "SELECT json_build_object('username',username,'title',title,'key',public_key,'fingerprint',fingerprint)
    FROM ssh_keys WHERE NOT deploy AND expires_at IS NULL AND usage_type='auth_and_signing'" > keys
[[ $(wc -l <keys) == 3 && $(source_sql -c 'SELECT count(*) FROM ssh_keys') == 3 ]]
while read -r key; do
    role=$(role_of "$(jq -er .username <<<"$key")")
    if ! api "$role" GET user/keys |jq -e --argjson k "$key" 'any(.[]; .title==$k.title)' >/dev/null; then
        jq '{title,key}' <<<"$key" | api "$role" POST user/keys --json @- >/dev/null
    fi
    api "$role" GET user/keys | jq -er --argjson k "$key" '.[]|select(.title==$k.title)|.key' > "$role.pub"
    [[ $(ssh-keygen -lf "$role.pub" -E sha256 | awk '{print $2}') == "$(jq -er .fingerprint <<<"$key")" ]]
done < keys
