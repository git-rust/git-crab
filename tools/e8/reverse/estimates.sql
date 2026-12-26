-- The CE time_estimate API would create time_tracking notes absent from the source.
-- Restore only the aggregate on a fresh mapping. A retry only verifies existing values.
BEGIN;
CREATE TEMP TABLE estimate_map ON COMMIT DROP AS
SELECT m.*, :'retry'::boolean AS retry, t.created_at, t.updated_at
FROM json_to_recordset(:'mapped'::json) m(kind text,target bigint,project_id bigint,iid integer,seconds integer)
JOIN (
    SELECT 'issues' AS kind,id,project_id,iid,created_at,updated_at FROM issues
    UNION ALL
    SELECT 'merge_requests',id,target_project_id,iid,created_at,updated_at
    FROM merge_requests WHERE source_project_id=target_project_id
) t ON (t.kind,t.id,t.project_id,t.iid)=(m.kind,m.target,m.project_id,m.iid);
DO $$
BEGIN
    IF (SELECT count(*) FROM estimate_map)<>4
       OR (SELECT count(DISTINCT target) FROM estimate_map WHERE kind='issues')<>3
       OR (SELECT count(*) FROM estimate_map WHERE kind='merge_requests')<>1
       OR EXISTS (SELECT FROM estimate_map WHERE seconds IS NULL OR seconds<0 OR retry IS NULL)
       OR EXISTS (SELECT FROM timelogs)
    THEN RAISE EXCEPTION 'Invalid estimate mapping or unsupported timelogs'; END IF;

    IF NOT EXISTS (SELECT FROM estimate_map WHERE retry) THEN
        -- Lock both sets before checking defaults. Accept no partially populated targets.
        PERFORM FROM issues i JOIN estimate_map m ON m.kind='issues' AND i.id=m.target FOR UPDATE OF i;
        PERFORM FROM merge_requests r JOIN estimate_map m ON m.kind='merge_requests' AND r.id=m.target FOR UPDATE OF r;
        IF EXISTS (SELECT FROM issues i JOIN estimate_map m ON m.kind='issues' AND i.id=m.target
                   WHERE i.time_estimate IS DISTINCT FROM 0)
           OR EXISTS (SELECT FROM merge_requests r JOIN estimate_map m ON m.kind='merge_requests' AND r.id=m.target
                      WHERE r.time_estimate IS DISTINCT FROM 0)
           OR EXISTS (SELECT FROM notes n JOIN estimate_map m ON m.kind='merge_requests' AND n.noteable_id=m.target
                      WHERE n.noteable_type='MergeRequest' AND NOT n.system)
        THEN RAISE EXCEPTION 'Existing estimate or review comment. Restart with a fresh disposable target.'; END IF;
        UPDATE issues i SET time_estimate=m.seconds
        FROM estimate_map m WHERE m.kind='issues' AND i.id=m.target
          AND i.project_id=m.project_id AND i.iid=m.iid AND i.time_estimate=0 AND m.seconds>0;
        UPDATE merge_requests r SET time_estimate=m.seconds
        FROM estimate_map m WHERE m.kind='merge_requests' AND r.id=m.target
          AND r.source_project_id=m.project_id AND r.target_project_id=m.project_id
          AND r.iid=m.iid AND r.time_estimate=0 AND m.seconds>0;
    END IF;
    IF EXISTS (
        SELECT FROM estimate_map m LEFT JOIN (
            SELECT 'issues' AS kind,id,project_id,iid,time_estimate,created_at,updated_at FROM issues
            UNION ALL
            SELECT 'merge_requests',id,target_project_id,iid,time_estimate,created_at,updated_at
            FROM merge_requests WHERE source_project_id=target_project_id
        ) t ON (t.kind,t.id,t.project_id,t.iid)=(m.kind,m.target,m.project_id,m.iid)
        WHERE t.id IS NULL OR (t.time_estimate,t.created_at,t.updated_at)
            IS DISTINCT FROM (m.seconds,m.created_at,m.updated_at)
    ) THEN RAISE EXCEPTION 'Divergent estimate or timestamp'; END IF;
END $$;
COMMIT;
