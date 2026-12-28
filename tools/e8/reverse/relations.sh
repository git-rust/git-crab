#!/usr/bin/env bash
# Record generated CE IDs locally. Do not retain tokens or upload URLs here.
source "$(dirname "$0")/env.sh"
cd "$FBASE"
# Git probes use the project list. API probes also use the individual create
# responses. Require all four to describe the same projects as the combined map.
for kind in git registry ui ci; do
    jq -ers --arg name "$E7_LABEL-$kind" --slurpfile map "$MAP" --slurpfile created "$kind.project" '
        select(length==1 and (.[0]|length)==1 and ($created|length)==1 and
               ($map|length)==1 and $map[0].version==1 and ($map[0].projects|length)==4)
        | .[0] | to_entries[0] | .value as $p
        | select($map[0].projects[.key]==$p and $p.kind==$name and ($p.path|split("/")|last)==$name and
                 $p.id==$created[0].id and $p.path==$created[0].path_with_namespace and
                 $p.namespace==$created[0].namespace.id)
        | [.key,$p.id,$p.path] | @tsv' "$kind.map"
done | cmp - projects >&2
source_sql >links.source <<'SQL'
SELECT json_build_object(
 'users',(SELECT json_agg(json_build_object('name',a.username,'id',a.api_id,'namespace',n.id) ORDER BY a.api_id)
          FROM accounts a JOIN namespaces n ON n.personal_owner=a.username JOIN namespace_routes r
             ON r.namespace_id=n.id AND r.full_path=n.full_path WHERE n.kind='user'),
 'keys',(SELECT json_agg(json_build_object('name',username,'id',id,'api',api_id,'title',title) ORDER BY api_id) FROM ssh_keys),
 'projects',(SELECT json_agg(json_build_object('uuid',p.id,'path',r.full_path,'namespace',p.namespace_id,'api_id',p.api_id) ORDER BY p.api_id)
          FROM projects p JOIN namespace_routes r ON r.project_id=p.id AND r.full_path=p.owner||'/'||p.name),
 'release',(SELECT json_build_object('id',id,'api',api_id,'author',author,'project',project_id,'sha',commit_sha) FROM project_releases),
 'upload',(SELECT json_build_object('id',id,'owner',uploaded_by,'project',project_id) FROM project_uploads),
 'snippet',(SELECT json_build_object('id',id,'repo',repo_id,'project',project_id,'owner',owner) FROM snippets),
 'board',(SELECT json_build_object('id',id,'project',project_id,'name',name) FROM project_boards WHERE NOT hide_closed_list AND NOT hide_backlog_list),
 'environment',(SELECT json_build_object('id',id,'project',project_id,'name',name) FROM ci_environments),
 'opened',(SELECT json_build_object('id',id,'actor',actor,'review',review_id) FROM review_activity WHERE action='opened'),
 'version',(SELECT json_build_object('id',id,'review',review_id) FROM review_diff_versions)
);
SQL
review_head=$(source_sql -c 'SELECT head_commit_sha FROM review_diff_versions')
target_sql -v upload="$(jq -er .id upload.json)" -v sha="$review_head" >links.target <<'SQL'
SELECT json_build_object(
 'users',(SELECT json_object_agg(u.username,json_build_object('id',u.id,'namespace',n.id))
          FROM users u JOIN namespaces n ON n.owner_id=u.id AND n.type='User'),
 'keys',(SELECT json_object_agg(title,json_build_object('id',id,'user_id',user_id)) FROM keys),
 'projects',(SELECT json_object_agg(p.id,json_build_object('namespace',p.namespace_id,
             'own',p.project_namespace_id,'path',r.path))
          FROM projects p
          JOIN namespaces parent ON parent.id=p.namespace_id AND parent.type='User'
          JOIN namespaces child ON child.id=p.project_namespace_id AND child.type='Project'
              AND child.parent_id=parent.id AND child.path=p.path
              AND child.organization_id=p.organization_id AND child.visibility_level=p.visibility_level
          JOIN routes r ON r.source_type='Project' AND r.source_id=p.id
              AND r.namespace_id=child.id AND r.path=parent.path||'/'||p.path),
 'release',(SELECT json_build_object('id',id,'author',author_id,'project',project_id,'sha',sha) FROM releases),
 'upload',(SELECT json_build_object('id',id,'owner',uploaded_by_user_id,'project',project_id) FROM uploads WHERE id=:'upload' AND model_type='Project'),
 'board',(SELECT json_build_object('id',b.id,'project',b.project_id,'name',b.name) FROM boards b
          WHERE NOT b.hide_closed_list AND NOT b.hide_backlog_list AND
            (SELECT array_agg(list_type::int ORDER BY list_type) FROM lists WHERE board_id=b.id)=ARRAY[0,2]),
 'environment',(SELECT json_build_object('id',id,'project',project_id,'name',name) FROM environments),
 'opened',(SELECT json_build_object('id',id,'actor',author_id,'review',target_id) FROM events WHERE target_type='MergeRequest' AND action=1),
 'version',(SELECT json_build_object('id',id,'review',merge_request_id) FROM merge_request_diffs WHERE head_commit_sha=:'sha')
);
SQL
jq -ne --slurpfile map "$MAP" --slurpfile g group.map --slurpfile s links.source --slurpfile t links.target \
       --slurpfile mr review-map --slurpfile note review-note-map --slurpfile issues issue-map \
       --slurpfile upload upload.json --slurpfile snippet snippet.json '
  $s[0] as $a | ($t[0]+{snippet:($snippet[0]|{id,project:.project_id,owner:.author.id})}) as $b | $map[0] as $m |
  select($a.release.sha==$b.release.sha and $m.users[$a.release.author]==$b.release.author and
    $b.upload.id==$upload[0].id and $m.users[$a.upload.owner]==$b.upload.owner and
    $b.snippet.id==$snippet[0].id and $m.users[$a.snippet.owner]==$b.snippet.owner and
    $a.board.name==$b.board.name and $a.environment.name==$b.environment.name and
    $m.users[$a.opened.actor]==$b.opened.actor and
    all(("version","opened"); $a[.].review==$mr[0].source and $b[.].review==$mr[0].target) and
    all(("release","upload","snippet","board","environment"); $m.projects[$a[.].project].id==$b[.].project)) |
  {version:1,group:$g[0],review:$mr[0],note:$note[0],issues:$issues[0],
   users:[$a.users[] |select($m.users[.name]==$b.users[.name].id)|{source:.,target:$b.users[.name]}],
   keys:[$a.keys[] |select($m.users[.name]==$b.keys[.title].user_id)|{source:.,target:$b.keys[.title].id}],
   projects:[$a.projects[] | . as $row | $m.projects[.uuid] as $p | $b.projects[$p.id|tostring] as $q |
      select($p.path==$row.path and $p.api_id==$row.api_id and $p.namespace==$q.namespace and $q.path==$row.path and
        (($p|has("project_namespace")|not) or $p.project_namespace==$q.own) and
        any($a.users[]; .namespace==$row.namespace and $b.users[.name].namespace==$q.namespace)) |
      {source:($row|del(.api_id)),target:($p+{project_namespace:$q.own})}],
   linked:[("release","upload","snippet","board","environment","opened","version") as $k |
      {kind:$k,source:$a[$k],target:$b[$k]}]} |
  select((.users|length)==4 and (.projects|length)==4 and (.keys|length)==3 and (.issues|length)==3 and
      all(.linked[]; .source.id!=null and .target.id>0))' > relations.new
if [[ -f relations.json ]]; then cmp relations.new relations.json >&2; fi
mv relations.new relations.json
