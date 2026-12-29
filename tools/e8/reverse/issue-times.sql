-- All three source issues are open. A closed issue or stale closure metadata
-- must fail the post-restart comparison even if updated_at has not changed.
WITH mapped AS (
    SELECT * FROM json_to_recordset(:'issues'::json) m(source bigint, target bigint, project_id bigint, iid bigint)
), history AS (
    SELECT encode(sha256(convert_to(jsonb_agg(
        jsonb_build_array(m.source, u.username, CASE e.state WHEN 2 THEN 'closed' WHEN 5 THEN 'reopened' END,
                          (extract(epoch FROM e.created_at)*1000000)::bigint)
        ORDER BY m.source,e.id)::text, 'UTF8')), 'hex') AS digest
    FROM mapped m JOIN issues i ON i.id=m.target
    JOIN resource_state_events e ON e.issue_id=i.id
    LEFT JOIN users u ON u.id=e.user_id
    HAVING count(*)=44 AND bool_and(e.namespace_id IS NOT DISTINCT FROM i.namespace_id)
)
SELECT m.source, to_char(i.updated_at,'YYYY-MM-DD HH24:MI:SS.US')
FROM mapped m
JOIN issues i ON i.id=m.target AND i.iid=m.iid AND i.project_id=m.project_id
WHERE (SELECT digest FROM history)=:'transition_digest'
  AND i.state_id=1 AND i.closed_at IS NULL AND i.closed_by_id IS NULL
  AND NOT EXISTS (SELECT FROM resource_state_events e WHERE e.issue_id=i.id AND e.source_commit IS NOT NULL)
ORDER BY m.source;
