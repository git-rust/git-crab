-- All three source issues are open. A closed issue or stale closure metadata
-- must fail the post-restart comparison even if updated_at has not changed.
SELECT m.source, to_char(i.updated_at,'YYYY-MM-DD HH24:MI:SS.US')
FROM json_to_recordset(:'issues'::json) m(source bigint, target bigint, project_id bigint, iid bigint)
JOIN issues i ON i.id=m.target AND i.iid=m.iid AND i.project_id=m.project_id
WHERE i.state_id=1 AND i.closed_at IS NULL AND i.closed_by_id IS NULL
  AND NOT EXISTS (SELECT FROM resource_state_events e WHERE e.issue_id=i.id AND e.source_commit IS NOT NULL)
ORDER BY m.source;
