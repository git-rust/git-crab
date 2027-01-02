-- Scope every candidate, including the counts used by the row expanders, to
-- the same visible group and project relations used by GitCrab's API.
WITH visible_groups AS MATERIALIZED (
    SELECT n.id,n.name,n.path,n.full_path,n.parent_id,n.created_at,n.updated_at,
        (SELECT d.description FROM namespace_details d WHERE d.namespace_id=n.id) AS description,n.visibility,
        (SELECT s.archived FROM namespace_settings s WHERE s.namespace_id=n.id) IS NOT FALSE AS is_self_archived,
        forge_group_archived(n.id) AS archived,
        n.deletion_marked_at IS NOT NULL AS is_self_deletion_scheduled,
        forge_group_pending_deletion(n.id) AS marked_for_deletion,
        (n.deletion_marked_at AT TIME ZONE 'UTC')::date + forge_deletion_days() AS permanent_deletion_date,
        a.access_level AS permission_integer,
        (SELECT string_agg(p.name,' / ' ORDER BY k.ordinality)
          FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
          JOIN namespaces p ON p.id=k.id) AS full_name
    /* VISIBLE GROUPS */
    AND n.kind='group' AND $2=ANY(n.traversal_ids)
), visible_projects AS MATERIALIZED (
    SELECT p.api_id AS id,p.display_name AS name,p.name AS path,p.owner||'/'||p.name AS full_path,
        p.namespace_id AS parent_id,pr.created_at,pr.updated_at,p.description,p.visibility,
        pr.archived AS is_self_archived,(pr.archived OR g.archived) AS archived,
        pr.deletion_marked_at IS NOT NULL AS is_self_deletion_scheduled,
        pr.deletion_marked_at IS NOT NULL OR g.marked_for_deletion AS marked_for_deletion,
        (pr.deletion_marked_at AT TIME ZONE 'UTC')::date + forge_deletion_days() AS permanent_deletion_date,
        greatest(p.direct_level,p.group_level) AS permission_integer,
        g.full_name||' / '||p.display_name AS full_name,pr.last_activity_at,
        (SELECT count(*) FROM project_stars WHERE project_id=p.id) AS star_count
    FROM forge_visible_projects($1) p JOIN forge_projects pr ON pr.id=p.id
    JOIN visible_groups g ON g.id=p.namespace_id
), children AS (
    SELECT g.*,NULL::timestamptz AS last_activity_at,0::bigint AS star_count,'group' AS type,
        (SELECT count(*) FROM visible_groups s WHERE s.parent_id=g.id AND (s.archived OR s.marked_for_deletion)=$4) AS subgroup_count,
        (SELECT count(*) FROM visible_projects p WHERE p.parent_id=g.id AND (p.archived OR p.marked_for_deletion)=$4) AS project_count,
        (SELECT count(*) FROM group_members m WHERE m.namespace_id=g.id AND forge_membership_active(m.expires_at)) AS group_members_count
    FROM visible_groups g
    UNION ALL
    SELECT p.*,'project',0,0,0 FROM visible_projects p
), filtered AS (
    SELECT * FROM children c WHERE (archived OR marked_for_deletion)=$4
    AND (($5='' AND parent_id=$3 AND EXISTS(SELECT FROM visible_groups WHERE id=$3))
        OR ($5<>'' AND $3=$2 AND NOT (type='group' AND id=$2)
            AND (strpos(lower(name),lower($5))>0 OR strpos(lower(path),lower($5))>0)))
), page AS (
    SELECT *,row_number() OVER (ORDER BY /* ORDER */) AS position FROM filtered ORDER BY /* ORDER */ LIMIT 20 OFFSET $6
)
SELECT (SELECT count(*) FROM filtered),coalesce(jsonb_agg(to_jsonb(page)-'position' ORDER BY position),'[]'::jsonb) FROM page
