#!/usr/bin/env bash
# Convert Forge principals to a fresh CE instance, with new passwords and PATs.
source "$(dirname "$0")/env.sh"
source "$(dirname "$0")/slot.sh"
cd "$FBASE"
fresh=false
if [[ $# == 1 && $1 == --seed-pair ]]; then
    [[ ${E8_LAB_SLOT:-} == "$E7_LABEL" && ! -e version && -s admin.hdr ]]
    [[ $CE_REVERSE_URL == http://127.0.0.1:3457 ]]
    require_parked_slot
    [[ $(target_sql -c 'SELECT count(*) FROM projects') == 0 ]]
    if [[ ! -s users.json ]]; then
        fresh=true
        jq -n --arg key "e8$(openssl rand -hex 6)" '["owner","developer","reporter","outsider"] |
            map(($key+.) as $u|{name:$u,username:$u,email:($u+"@example.invalid")})' >users.json
    fi
    accounts=$(cat users.json)
else
    [[ $# == 0 ]]
    schema=$(source_sql -c 'SELECT max(version) FROM _sqlx_migrations WHERE success')
    check_schema_version "$schema"
    if [[ $schema == 387 || $schema == 395 ]]; then require_parked_slot; fi
    accounts=$(source_sql -c 'SELECT json_agg(json_build_object(
        $$username$$,username,$$name$$,coalesce(display_name, username),$$email$$,primary_email,
        $$admin$$,instance_admin,$$blocked$$,blocked,$$bot$$,resource_bot,$$external$$,external)) FROM accounts')
fi
jq -e 'length==4 and all(.[]; (.username|test("^[A-Za-z0-9_]+$")) and
    .email==(.username+"@example.invalid") and (.blocked or .bot or .admin or .external|not))' <<<"$accounts" >/dev/null
if [[ $# == 0 && ! -e version ]]; then
    [[ $(target_sql -c 'SELECT count(*) FROM projects') == 0 ]]
    fresh=true
fi
declare -A profiles
for role in owner developer reporter outsider; do
    profiles[$role]=$(jq -ce --arg role "$role" 'map(select(.username|endswith($role)))|select(length==1)|.[0]' <<<"$accounts")
    if [[ $fresh == true ]]; then [[ ! -e $role.id && ! -e $role.pat ]]; fi
done

# CE 19.6 stores regular users as type 0. Only the fixture root and the exact
# principals already provisioned by this run may exist before issuing a PAT.
check_users() {
    local role uid known ok
    known=$(for role in owner developer reporter outsider; do
        if [[ -s $role.id ]]; then
            uid=$(<"$role.id")
            [[ $uid =~ ^[1-9][0-9]*$ && -s $role.password ]] || exit 1
            jq -ce --argjson uid "$uid" '{id:$uid,username,email}' <<<"${profiles[$role]}" || exit 1
        else
            [[ ! -s $role.pat ]] || exit 1
        fi
    done | jq -sc '.')
    ok=$(target_sql -v known="$known" <<'SQL'
WITH expected AS (SELECT * FROM jsonb_to_recordset(:'known'::jsonb) u(id bigint,username text,email text)),
people AS (
    SELECT * FROM users WHERE (user_type=0 OR user_type IS NULL OR admin)
      AND (username IS DISTINCT FROM 'root' OR NOT admin)
)
SELECT EXISTS (SELECT FROM users WHERE username='root' AND admin AND user_type=0 AND state='active')
   AND NOT EXISTS (
       SELECT FROM people p FULL JOIN expected e ON p.id=e.id AND p.username=e.username AND p.email=e.email
       WHERE p.id IS NULL OR e.id IS NULL OR p.admin OR p.external IS NOT FALSE OR p.user_type IS DISTINCT FROM 0
         OR p.confirmed_at IS NULL OR p.state IS DISTINCT FROM 'active'
   );
SQL
    )
    [[ $ok == t ]] || { echo 'Unexpected account in disposable CE fixture.' >&2; exit 1; }
}
check_users
if [[ $# == 0 ]]; then
    if [[ $fresh == true ]]; then printf '%s\n' "1-$E7_LABEL" >version; fi
    [[ $(<version) == "1-$E7_LABEL" ]]
fi
for role in owner developer reporter outsider; do
    account=${profiles[$role]}
    username=$(jq -er .username <<<"$account")
    if [[ ! -s $role.password ]]; then openssl rand -hex 21 > "$role.password"; fi
    if [[ ! -s $role.id ]]; then
        [[ $(api admin GET "users?username=$username" | jq length) == 0 ]]
        jq --rawfile p "$role.password" '{username,name,email,password:($p|rtrimstr("\n")),skip_confirmation:true}' <<<"$account" |
          api admin POST users --json @- | jq -er '.id' > "$role.id"
        check_users
    fi
    uid=$(<"$role.id")
    if [[ ! -s $role.pat ]]; then
        jq -n --arg name "$E7_LABEL-recovery" --arg expires "$(date -u -d '+2days' +%F)" \
          '{name:$name,scopes:["api"],expires_at:$expires}' |
          api admin POST "users/$uid/personal_access_tokens" --json @- > "$role.pat"
    fi
    jq -er '"PRIVATE-TOKEN: "+.token' "$role.pat" > "$role.hdr"
    api "$role" GET user |jq -ce --arg r "$role" --arg name "$username" --argjson uid "$uid" \
        --slurpfile pat "$role.pat" --rawfile password "$role.password" \
        'select(.username==$name and .id==$uid and .state=="active") |
         {($r): {id,username,token:$pat[0].token,password:($password|rtrimstr("\n"))}}' > "$role.cred"
done
jq -se 'add|select(length==4)' owner.cred developer.cred reporter.cred outsider.cred > "$CE_REVERSE_CREDS"
if [[ $# == 1 ]]; then exit 0; fi
for kind in git registry ui ci; do
    project=$(source_sql -v path="$E7_LABEL-$kind" <<'SQL'
SELECT json_build_object('name',name,'display',coalesce(display_name,name),'uuid',id,'owner',owner,
    'description',description,'api_id',api_id,'visibility',visibility,'branch',default_branch)
FROM projects WHERE name=:'path' AND ready AND NOT archived AND deletion_marked_at IS NULL
SQL
    )
    path=$(jq -er --slurpfile users "$CE_REVERSE_CREDS" 'select(.visibility=="private" and
        .branch=="main" and .owner==$users[0].owner.username) | .owner+"/"+.name' <<<"$project")
    if [[ ! -s $kind.project ]]; then
        jq --arg schema "$schema" '
            {name:.display,path:.name,description,visibility,auto_devops_enabled:false,builds_access_level:"disabled"}
            + if $schema=="395" then {remove_source_branch_after_merge:true} else {} end' <<<"$project" |
            api owner POST projects --json @- > "$kind.project"
    fi
    id=$(jq -er '.id' "$kind.project")
    api owner GET "projects/$id" |jq -ce --arg path "$path" --argjson row "$project" \
      'select(.path_with_namespace==$path and .visibility=="private") |
       {($row.uuid):{id,path:$path,api_id:$row.api_id,namespace:.namespace.id,kind:$row.name}}' > "$kind.map"
done
jq -se --slurpfile users "$CE_REVERSE_CREDS" \
  '{version:1,projects:add,users:($users[0]|map({key:.username,value:.id})|from_entries)} |
   select((.projects|length)==4 and (.users|length)==4)' git.map registry.map ui.map ci.map > "$MAP"
