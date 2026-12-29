BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='5s';
LOCK TABLE project_daily_fetches IN SHARE ROW EXCLUSIVE MODE;
CREATE TEMP TABLE fetch_projects ON COMMIT DROP AS
SELECT p.id,p.api_id FROM jsonb_each_text(:'projects'::jsonb) expected
JOIN gitlab_repository_import_projects m ON m.source_id=expected.value::bigint AND m.source_instance=:'label'
JOIN projects p ON p.id=m.target_project AND p.api_id=m.source_id AND p.name=:'label'||'-'||expected.key
JOIN namespaces n ON n.id=p.namespace_id AND n.kind='user' AND n.personal_owner=p.owner AND n.full_path=p.owner
JOIN namespace_routes r ON r.project_id=p.id AND r.full_path=p.owner||'/'||p.name
WHERE p.ready AND p.owner=:'counts'::jsonb->>'owner' AND jsonb_typeof(:'counts'::jsonb->'counts')='array';
CREATE TEMP TABLE expected_fetches (
    project_id uuid NOT NULL, day date NOT NULL CHECK (isfinite(day) AND day<=current_date),
    fetches bigint NOT NULL CHECK (fetches BETWEEN 1 AND 2147483647), PRIMARY KEY (project_id,day)
) ON COMMIT DROP;
INSERT INTO expected_fetches
SELECT p.id,f.day,f.fetches FROM jsonb_to_recordset(:'counts'::jsonb->'counts') f(project_id bigint,day date,fetches bigint)
LEFT JOIN fetch_projects p ON p.api_id=f.project_id;
DO $$
BEGIN
    IF (SELECT count(*) FROM projects)<>4 OR (SELECT count(*) FROM fetch_projects)<>4
       OR (SELECT count(DISTINCT id) FROM fetch_projects)<>4
    THEN RAISE EXCEPTION 'Invalid GitCrab project mapping for CE fetches'; END IF;
END $$;
\if :initial
DO $$
BEGIN
    IF EXISTS (SELECT FROM project_daily_fetches)
    THEN RAISE EXCEPTION 'Expected an empty GitCrab daily fetch table'; END IF;
END $$;
INSERT INTO project_daily_fetches(project_id,day,fetches) TABLE expected_fetches;
\endif
DO $$
BEGIN
    IF EXISTS ((TABLE expected_fetches EXCEPT ALL TABLE project_daily_fetches)
        UNION ALL (TABLE project_daily_fetches EXCEPT ALL TABLE expected_fetches))
    THEN RAISE EXCEPTION 'GitCrab daily fetches differ from the CE checkpoint'; END IF;
END $$;
COMMIT;
