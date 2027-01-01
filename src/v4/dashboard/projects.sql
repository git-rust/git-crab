WITH visible AS MATERIALIZED (
    SELECT p.id, p.api_id, p.owner, p.name AS slug, p.display_name AS name, p.description, p.visibility,
        n.kind, p.owner = $1 AND n.kind = 'user' AS personal,
        greatest(p.direct_level,p.group_level) AS access_level,
        pr.archived OR pr.deletion_marked_at IS NOT NULL AS inactive,
        pr.created_at, pr.last_activity_at,
        (SELECT string_agg(a.name, ' / ' ORDER BY path.ord) FROM unnest(n.traversal_ids) WITH ORDINALITY path(id,ord)
            JOIN namespaces a ON a.id=path.id) AS namespace_name,
        EXISTS(SELECT FROM project_stars WHERE project_id=p.id AND username=$1) AS starred,
        (SELECT count(*) FROM project_stars WHERE project_id=p.id) AS star_count
    FROM forge_readable_projects($1) p
    JOIN namespaces n ON n.id=p.namespace_id
    JOIN forge_projects pr ON pr.id=p.id
), contributions AS (
    /* CONTRIBUTIONS */
), flags AS MATERIALIZED (
    SELECT visible.*, c.project_id IS NOT NULL AS contributed FROM visible
    LEFT JOIN contributions c ON c.project_id=visible.id
), matched AS MATERIALIZED (
    SELECT * FROM flags WHERE (strpos(lower(name),lower($3)) > 0 OR strpos(lower(slug),lower($3)) > 0)
    AND ($5::text IS NULL OR visibility=$5)
    AND ($6::int IS NULL OR access_level >= $6)
    AND ($7::text IS NULL OR owner=$7)
), filtered AS (
    SELECT * FROM matched WHERE CASE $2::text
        WHEN 'contributed' THEN contributed AND NOT inactive
        WHEN 'starred' THEN starred AND NOT inactive
        WHEN 'personal' THEN personal AND NOT inactive
        WHEN 'member' THEN access_level IS NOT NULL AND NOT inactive
        WHEN 'inactive' THEN access_level IS NOT NULL AND inactive
        WHEN 'explore-active' THEN visibility IN ('public','internal') AND NOT inactive
        WHEN 'explore-inactive' THEN visibility IN ('public','internal') AND inactive
    END
), page AS (
    SELECT *, row_number() OVER (ORDER BY /* ORDER */) AS position FROM filtered
    ORDER BY /* ORDER */ LIMIT 20 OFFSET $4
)
SELECT jsonb_build_object(
    'has_membership', EXISTS(SELECT FROM visible WHERE access_level IS NOT NULL),
    'counts', (SELECT jsonb_build_object(
       'contributed', count(*) FILTER (WHERE contributed AND NOT inactive),
       'starred', count(*) FILTER (WHERE starred AND NOT inactive),
       'personal', count(*) FILTER (WHERE personal AND NOT inactive),
       'member', count(*) FILTER (WHERE access_level IS NOT NULL AND NOT inactive),
       'inactive', count(*) FILTER (WHERE access_level IS NOT NULL AND inactive)) FROM matched),
    'total', (SELECT count(*) FROM filtered),
    'items', (SELECT coalesce(jsonb_agg(jsonb_build_object(
        'repo_id', id, 'id', api_id, 'path', owner||'/'||slug, 'name', name, 'namespace', namespace_name,
        'description', description, 'visibility', visibility, 'access_level', access_level,
        'created_at', created_at, 'last_activity_at', last_activity_at, 'starred', starred, 'star_count', star_count,
        'forks_count', (SELECT count(*) FROM project_forks f JOIN visible child ON child.id=f.project_id WHERE f.parent_id=p.id),
        'mr_count', (SELECT count(*) FROM reviews r WHERE r.project_id=p.id AND forge_merge_requests_available(p.id,$1)),
        'issue_count', (SELECT count(*) FROM forge_readable_issues($1,p.id) i WHERE NOT i.is_closed)
    ) ORDER BY position),'[]'::jsonb) FROM page p))
