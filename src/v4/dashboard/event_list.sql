SELECT e.*,a.api_id AS actor_id,coalesce(a.display_name,a.username) AS author,
    coalesce(p.display_name,p.name) AS project_name,n.name AS namespace
FROM activity e JOIN accounts a ON a.username=e.actor
JOIN forge_projects p ON p.api_id=e.project_number JOIN namespaces n ON n.id=p.namespace_id
WHERE ($4='all' OR e.kind=$4) AND ($6::date IS NULL OR (e.created_at AT TIME ZONE 'UTC')::date=$6)
ORDER BY e.created_at DESC,e.sequence DESC,e.action,e.project_number
LIMIT $5 OFFSET $7
