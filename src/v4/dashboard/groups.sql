WITH groups AS MATERIALIZED (
    SELECT n.id,n.name,n.full_path,n.parent_id,n.created_at,n.updated_at,n.visibility,
        (SELECT s.archived FROM namespace_settings s WHERE s.namespace_id=n.id) IS NOT FALSE AS self_archived,
        (SELECT string_agg(a.name,' / ' ORDER BY t.ord) FROM unnest(n.traversal_ids) WITH ORDINALITY t(id,ord)
          JOIN namespaces a ON a.id=t.id) AS full_name,forge_group_archived(n.id) AS archived,
        n.deletion_marked_at IS NOT NULL AS marked,forge_group_pending_deletion(n.id) AS pending_deletion,
        forge_group_archived(n.id) OR forge_group_pending_deletion(n.id) AS inactive,
        a.access_level, (SELECT count(*) FROM group_members m WHERE m.namespace_id=n.id AND (m.expires_at IS NULL OR m.expires_at>=current_date)) AS direct_members,
        (SELECT count(*) FROM forge_readable_projects($1) p WHERE p.namespace_id=n.id) AS project_count
    FROM namespaces n LEFT JOIN namespace_membership a ON a.namespace_id=n.id AND a.actor=$1
    WHERE n.kind='group' AND (CASE WHEN $2 THEN (n.visibility='public' OR (n.visibility='internal' AND forge_can_read_internal($1))) ELSE a.actor IS NOT NULL END)
), tree AS (
    SELECT g.*,(SELECT count(*) FROM groups child WHERE child.parent_id=g.id AND child.inactive=$3) AS subgroup_count,EXISTS(SELECT FROM groups child WHERE child.parent_id=g.id AND child.inactive=$3) AS children
    FROM groups g WHERE g.inactive=$3 AND (CASE
        WHEN $4::bigint IS NOT NULL THEN g.parent_id=$4
        WHEN $5<>'' THEN strpos(lower(g.name),lower($5))>0 OR strpos(lower(g.full_path),lower($5))>0
        ELSE NOT EXISTS(SELECT FROM groups p WHERE p.id=g.parent_id AND p.inactive=$3) END)
), items AS (
    SELECT *,row_number() OVER (ORDER BY /* ORDER */) AS position FROM tree ORDER BY /* ORDER */ LIMIT 20 OFFSET $6
)
SELECT jsonb_build_object('viewer',nullif($1,''),'active',(SELECT count(*) FROM groups WHERE NOT inactive),
    'inactive',(SELECT count(*) FROM groups WHERE inactive),'total',(SELECT count(*) FROM tree),
    'items',coalesce((SELECT jsonb_agg(to_jsonb(items)-'position' ORDER BY position) FROM items),'[]'::jsonb))
