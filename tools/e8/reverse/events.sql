-- Restore the event history directly. Replaying state-changing requests would
-- notify users and submit fresh webhook jobs for the original transitions.
BEGIN;
CREATE TEMP TABLE issue_map ON COMMIT DROP AS
SELECT * FROM json_to_recordset(:'issues'::json)
 AS mapped(target bigint, source bigint, project_id bigint, iid bigint, created_at timestamptz,
           updated_at timestamptz, last_iid bigint, retry boolean);
CREATE TEMP TABLE imported_events ON COMMIT DROP AS
SELECT m.target AS issue_id, i.namespace_id, u.id AS user_id,
       CASE e.state WHEN 'closed' THEN 2 WHEN 'reopened' THEN 5 END AS state,
       -- CE records event instants as timestamptz. Issue rows below use UTC wall time.
       e.created_at, e.position
FROM ROWS FROM (json_to_recordset(:'events'::json)
   AS (issue_id bigint,author text,state text,created_at timestamptz))
   WITH ORDINALITY AS e(issue_id,author,state,created_at,position)
JOIN issue_map m ON m.source=e.issue_id JOIN issues i ON i.id=m.target
JOIN users u ON u.username=e.author;
LOCK TABLE resource_state_events IN SHARE ROW EXCLUSIVE MODE;
-- The transition history and timestamps commit together. Even if the process
-- stopped before recording relations.json, a retry must only verify the times.
UPDATE issues i SET created_at=m.created_at AT TIME ZONE 'UTC', updated_at=m.updated_at AT TIME ZONE 'UTC'
FROM issue_map m WHERE i.id=m.target
    AND NOT EXISTS (SELECT FROM issue_map WHERE retry)
    AND NOT EXISTS (SELECT FROM resource_state_events WHERE issue_id IN (SELECT target FROM issue_map));
INSERT INTO resource_state_events(issue_id,namespace_id,user_id,state,created_at)
-- The input array follows the original event IDs, including ties and backdated events.
SELECT e.issue_id,e.namespace_id,e.user_id,e.state,e.created_at FROM imported_events e WHERE NOT EXISTS (
   SELECT FROM resource_state_events a WHERE a.issue_id=e.issue_id AND a.created_at=e.created_at
) ORDER BY e.position;
DO $$
BEGIN
   IF (SELECT count(*) FROM issue_map)<>3 OR
      (SELECT count(DISTINCT i.id) FROM issues i JOIN issue_map m ON m.target=i.id
       WHERE isfinite(m.created_at) AND isfinite(m.updated_at)
         AND i.created_at=m.created_at AT TIME ZONE 'UTC'
         AND i.updated_at=m.updated_at AT TIME ZONE 'UTC')<>3
   THEN RAISE EXCEPTION 'Divergent issue timestamps'; END IF;
   IF EXISTS (SELECT FROM resource_state_events WHERE issue_id IN (SELECT target FROM issue_map)
              AND source_commit IS NOT NULL)
   THEN RAISE EXCEPTION 'Unexpected commit on a manual issue transition'; END IF;
   IF (SELECT count(*) FROM imported_events)<>44 OR EXISTS (
      (SELECT issue_id,namespace_id,user_id,state,created_at FROM resource_state_events WHERE issue_id IN (SELECT target FROM issue_map)
       EXCEPT ALL SELECT issue_id,namespace_id,user_id,state,created_at FROM imported_events)
      UNION ALL
      (SELECT issue_id,namespace_id,user_id,state,created_at FROM imported_events EXCEPT ALL
       SELECT issue_id,namespace_id,user_id,state,created_at FROM resource_state_events WHERE issue_id IN (SELECT target FROM issue_map))
   ) THEN RAISE EXCEPTION 'Divergent issue history'; END IF;
END $$;
-- Preserve the time of the source edit on the native CE system note.
WITH changed AS (
    UPDATE notes n SET created_at=(:'edit'::json->>'created_at')::timestamptz AT TIME ZONE 'UTC',
                       updated_at=(:'edit'::json->>'created_at')::timestamptz AT TIME ZONE 'UTC'
    FROM issue_map i JOIN issues t ON t.id=i.target
    WHERE i.source=(:'edit'::json->>'issue')::bigint AND n.noteable_type='Issue'
        AND n.noteable_id=i.target AND n.system AND n.author_id=t.author_id
        AND n.created_at IS DISTINCT FROM (:'edit'::json->>'created_at')::timestamptz AT TIME ZONE 'UTC'
        AND EXISTS(SELECT FROM system_note_metadata s WHERE s.note_id=n.id AND s.action='title')
    RETURNING n.id,n.created_at
)
UPDATE system_note_metadata s SET created_at=n.created_at,updated_at=n.created_at
FROM changed n WHERE s.note_id=n.id;
-- Deleted issues still reserve their IID. Never recycle their links.
UPDATE internal_ids s SET last_value=greatest(s.last_value,m.last_iid)
FROM issue_map m JOIN issues i ON i.id=m.target
WHERE s.usage=0 AND s.namespace_id=i.namespace_id;
COMMIT;
