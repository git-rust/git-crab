-- Keep effective access and the direct grant distinct. When several ancestors
-- grant a role, use the longest-lived grant at the highest level.
WITH grants AS (
    SELECT p.actor,p.direct_level AS level,true AS direct,
           m.expires_at,coalesce(m.created_at,project.created_at) AS granted,
           NULL::bigint AS ancestor,m.created_by_id
    FROM project_membership p JOIN forge_projects project ON project.id=p.id
    LEFT JOIN members m ON m.project_id=p.id AND m.username=p.actor
        AND forge_membership_active(m.expires_at) AND forge_project_member_level(m.role)=p.direct_level
    WHERE p.id=$1 AND p.direct_level IS NOT NULL
    UNION ALL
    SELECT m.username,m.access_level,($1 IS NULL AND m.namespace_id=n.id),
           m.expires_at,m.created_at,m.namespace_id,NULL
    FROM namespaces n JOIN group_members m ON m.namespace_id=ANY(n.traversal_ids)
    WHERE n.id=$2 AND n.kind='group' AND forge_membership_active(m.expires_at)
), eligible AS (
    SELECT g.*,max(level) FILTER (WHERE NOT direct) OVER (PARTITION BY actor) AS inherited
    FROM grants g
), effective AS (
    SELECT DISTINCT ON (actor) * FROM eligible
    WHERE ($3::bool IS NULL OR direct=$3)
    ORDER BY actor,level DESC,expires_at DESC NULLS FIRST,direct DESC,ancestor
), rows AS (
    SELECT a.api_id AS id,a.username,coalesce(a.display_name,a.username) AS name,
           EXISTS(SELECT FROM account_avatars WHERE username=a.username) AS has_avatar,
           creator.username AS creator_username,coalesce(creator.display_name,creator.username) AS creator_name,
           a.created_at,a.blocked,e.granted,e.level,e.direct,e.inherited,e.expires_at,
           e.direct AND e.level=50 AND ($1 IS NOT NULL OR (n.parent_id IS NULL AND
               NOT EXISTS(SELECT FROM group_members m WHERE m.namespace_id=$2 AND m.username<>a.username
                          AND m.access_level=50 AND m.expires_at IS NULL))) AS last_owner,
           CASE WHEN NOT e.direct THEN n.full_path END AS source,
           CASE WHEN NOT e.direct THEN n.name END AS source_name,
           CASE WHEN $4 OR a.username=$5 THEN t.id IS NOT NULL END AS two_factor,
           CASE WHEN $4 THEN (SELECT max(s.created_at)::date FROM browser_sessions s WHERE s.username=a.username) END AS last_sign_in,
           CASE WHEN $4 THEN (
               SELECT max(v.visited_at)::date FROM navigation_namespace_visits v
               JOIN forge_projects p ON p.id=v.project_id JOIN namespaces ns ON ns.id=p.namespace_id
               WHERE v.username=a.username AND (p.id=$1 OR ($1 IS NULL AND $2=ANY(ns.traversal_ids)))
           ) END AS last_activity
    FROM effective e JOIN accounts a ON a.username=e.actor
    LEFT JOIN accounts creator ON creator.api_id=e.created_by_id AND NOT creator.blocked AND NOT creator.resource_bot
    LEFT JOIN account_totp t ON a.api_id=t.id
    LEFT JOIN namespaces n ON n.id=e.ancestor AND (n.visibility='public' OR
        (n.visibility='internal' AND forge_can_read_internal($5)) OR
        EXISTS(SELECT FROM namespace_membership h WHERE h.namespace_id=n.id AND h.actor=$5))
    WHERE ($6='' OR strpos(lower(a.username),lower($6))>0 OR strpos(lower(a.display_name),lower($6))>0)
      AND ($7::int IS NULL OR e.level=$7)
      AND ($8::bool IS NULL OR ($4 AND (t.id IS NOT NULL)=$8))
)
SELECT *, count(*) OVER () AS total FROM rows ORDER BY /* ORDER */, id LIMIT $9 OFFSET $10
