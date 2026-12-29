-- Only for the four projects on the disposable CE target. Retry and
-- post-restart verification may read the original mapping but never repair it.
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='5s';
LOCK TABLE public.project_daily_statistics IN SHARE ROW EXCLUSIVE MODE;
CREATE TEMP TABLE mapped_fetch_projects ON COMMIT DROP AS
SELECT s.uuid,p.id AS project_id
FROM jsonb_to_recordset(:'snapshot'::jsonb->'projects') s(uuid uuid,api_id bigint,namespace bigint,path text)
JOIN jsonb_array_elements(:'relations'::jsonb->'projects') m
    ON m->'source'=to_jsonb(s)-'api_id' AND (m->'target'->>'api_id')::bigint=s.api_id
    AND m->'target'->>'path'=s.path
JOIN public.projects p ON p.id=(m->'target'->>'id')::bigint
    AND p.namespace_id=(m->'target'->>'namespace')::bigint
    AND p.project_namespace_id=(m->'target'->>'project_namespace')::bigint
JOIN public.namespaces parent ON parent.id=p.namespace_id AND parent.type='User'
    AND parent.organization_id=p.organization_id
JOIN public.namespaces child ON child.id=p.project_namespace_id AND child.type='Project'
    AND child.parent_id=parent.id AND child.path=p.path AND child.organization_id=p.organization_id
JOIN public.routes r ON r.source_type='Project' AND r.source_id=p.id
    AND r.namespace_id=child.id AND r.path=parent.path||'/'||p.path AND r.path=s.path;
DO $$
BEGIN
    IF pg_typeof((SELECT fetch_count FROM public.project_daily_statistics LIMIT 0))<>'integer'::regtype
       OR pg_typeof((SELECT date FROM public.project_daily_statistics LIMIT 0))<>'date'::regtype
    THEN RAISE EXCEPTION 'Unexpected CE daily fetch column types'; END IF;
    IF (SELECT count(*) FROM public.projects)<>4 OR (SELECT count(*) FROM mapped_fetch_projects)<>4
       OR (SELECT count(DISTINCT uuid) FROM mapped_fetch_projects)<>4
       OR (SELECT count(DISTINCT project_id) FROM mapped_fetch_projects)<>4
    THEN RAISE EXCEPTION 'Unexpected CE project or namespace in daily fetch mapping'; END IF;
END $$;
CREATE TEMP TABLE expected_fetches (
    project_id bigint NOT NULL, date date NOT NULL CHECK (isfinite(date) AND date<=current_date),
    fetch_count bigint NOT NULL CHECK (fetch_count BETWEEN 1 AND 2147483647), PRIMARY KEY(project_id,date)
) ON COMMIT DROP;
INSERT INTO expected_fetches
SELECT m.project_id, f.day, f.fetches
FROM jsonb_to_recordset(:'snapshot'::jsonb->'counts') f(project_id uuid,day date,fetches bigint)
LEFT JOIN mapped_fetch_projects m ON m.uuid=f.project_id;
\if :initial
DO $$
BEGIN
    IF EXISTS (SELECT FROM public.project_daily_statistics)
    THEN RAISE EXCEPTION 'Daily fetch import requires an empty disposable target'; END IF;
END $$;
-- Let CE allocate IDs and select its own monthly partitions. An absent
-- partition aborts the transaction, including all earlier rows.
INSERT INTO public.project_daily_statistics(project_id,date,fetch_count)
    SELECT project_id,date,fetch_count::integer FROM expected_fetches ORDER BY project_id,date;
\endif
DO $$
DECLARE
    next_id numeric;
BEGIN
    IF EXISTS (SELECT FROM expected_fetches e FULL JOIN public.project_daily_statistics t USING (project_id,date)
               WHERE e.fetch_count IS DISTINCT FROM t.fetch_count)
       OR (SELECT count(*) FROM public.project_daily_statistics)<>(SELECT count(*) FROM expected_fetches)
    THEN RAISE EXCEPTION 'Daily fetch counts or dates diverged'; END IF;

    -- Rails addresses statistics by ID alone, despite the composite key.
    SELECT s.last_value::numeric+s.is_called::int INTO next_id
    FROM public.project_daily_statistics_id_seq s JOIN pg_sequence q
        ON q.seqrelid='public.project_daily_statistics_id_seq'::regclass
    WHERE q.seqincrement=1 AND q.seqcache=1 AND NOT q.seqcycle
        AND s.last_value::numeric+s.is_called::int<=q.seqmax;
    IF next_id IS NULL OR next_id<=coalesce((SELECT max(id) FROM public.project_daily_statistics),0)
       OR EXISTS (SELECT FROM public.project_daily_statistics GROUP BY id HAVING id<=0 OR count(*)>1)
    THEN RAISE EXCEPTION 'Invalid daily statistic ID or next sequence value'; END IF;
END $$;
SELECT id,project_id,date,fetch_count FROM public.project_daily_statistics ORDER BY project_id,date;
COMMIT;
