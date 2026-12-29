-- Compare two frozen GitCrab snapshots. Run in one transaction on a private
-- fixture after checking the SQLx history. This does not authorize CE replay.
\set ON_ERROR_STOP on
SET LOCAL search_path = pg_catalog, public, pg_temp;
SET LOCAL timezone = 'UTC';
SET LOCAL datestyle = 'ISO, YMD';

DO $$
BEGIN
    -- The API reserves its next trigger ID from this sequence before insertion.
    IF NOT EXISTS (
        SELECT FROM ci_pipeline_triggers_id_seq s
        JOIN pg_sequence q ON q.seqrelid='ci_pipeline_triggers_id_seq'::regclass
        WHERE q.seqincrement=1 AND q.seqcache=1 AND NOT q.seqcycle
          AND s.last_value::numeric+s.is_called::int BETWEEN 1 AND q.seqmax
    ) THEN RAISE EXCEPTION '385 invalid or exhausted trigger sequence'; END IF;
    IF EXISTS (
        SELECT FROM ci_pipeline_triggers_id_seq
        WHERE last_value-(NOT is_called)::int < (SELECT max(id) FROM ci_pipeline_triggers)
    ) THEN RAISE EXCEPTION '385 trigger sequence behind assigned IDs'; END IF;
    IF EXISTS (
        SELECT FROM ci_pipeline_triggers t
        LEFT JOIN projects p ON p.id=t.project_id
        LEFT JOIN accounts a ON a.username=t.owner
        WHERE p.id IS NULL OR a.api_id IS NULL
    ) THEN RAISE EXCEPTION '385 missing trigger project or owner'; END IF;
    IF EXISTS (
        SELECT FROM ci_pipelines p
        LEFT JOIN projects j ON j.id=p.project_id
        LEFT JOIN ci_pipeline_triggers t ON (t.project_id,t.id)=(p.project_id,p.trigger_id)
        WHERE j.id IS NULL OR (p.trigger_id IS NOT NULL AND (t.id IS NULL OR p.source<>'trigger'))
    ) THEN RAISE EXCEPTION '385 invalid pipeline project or trigger'; END IF;

    IF EXISTS (
        SELECT FROM (VALUES
            ('public.namespaces'::regclass,'shared_runners_enabled','true'),
            ('public.namespaces'::regclass,'allow_descendants_override_disabled_shared_runners','false'),
            ('public.projects'::regclass,'shared_runners_enabled','true')
        ) expected(rel,field,setting)
        LEFT JOIN pg_attribute a ON a.attrelid=rel AND a.attname=field AND a.attnotnull
            AND a.atttypid='boolean'::regtype AND NOT a.attisdropped
        LEFT JOIN pg_attrdef d ON d.adrelid=rel AND d.adnum=a.attnum
        WHERE pg_get_expr(d.adbin,d.adrelid) IS DISTINCT FROM setting
    ) THEN RAISE EXCEPTION '386-387 invalid runner default'; END IF;
    IF EXISTS (
        SELECT FROM namespaces n LEFT JOIN namespaces parent ON parent.id=n.parent_id
        LEFT JOIN accounts a ON a.username=n.personal_owner
        WHERE (n.parent_id IS NOT NULL AND parent.kind IS DISTINCT FROM 'group')
            OR (n.kind='user' AND (a.api_id IS NULL OR n.path<>n.personal_owner))
            OR n.traversal_ids IS DISTINCT FROM array_append(parent.traversal_ids,n.id)
            OR n.full_path IS DISTINCT FROM concat_ws('/',parent.full_path,n.path)
    ) THEN RAISE EXCEPTION '386 invalid namespace ancestry'; END IF;
    -- A disabled child can retain an earlier override flag after a cascade.
    -- New enables depend on its immediate parent, not the topmost group.
    IF EXISTS (
        SELECT FROM namespaces n LEFT JOIN namespaces parent ON parent.id=n.parent_id
        WHERE n.shared_runners_enabled AND (n.allow_descendants_override_disabled_shared_runners
            OR (NOT parent.shared_runners_enabled AND NOT parent.allow_descendants_override_disabled_shared_runners))
    ) THEN RAISE EXCEPTION '386 forbidden group enable'; END IF;
    IF EXISTS (
        SELECT FROM projects p LEFT JOIN namespaces n ON n.id=p.namespace_id AND n.full_path=p.owner
        WHERE n.id IS NULL OR (p.shared_runners_enabled AND NOT n.shared_runners_enabled
            AND NOT n.allow_descendants_override_disabled_shared_runners)
    ) THEN RAISE EXCEPTION '387 invalid project namespace or forbidden enable'; END IF;
END $$;

-- Only aggregate counts and digests leave PostgreSQL. Never select trigger
-- credentials. Null trigger IDs cannot distinguish older runs from deletions.
WITH records(kind,identity,payload) AS (
    SELECT '385.triggers',t.id::text,jsonb_build_array(t.id,t.project_id,a.api_id,t.last_used,
        coalesce((SELECT p.created_at FROM ci_pipelines p
                  WHERE (p.project_id,p.trigger_id)=(t.project_id,t.id) ORDER BY p.id DESC LIMIT 1),t.last_used))
    FROM ci_pipeline_triggers t JOIN accounts a ON a.username=t.owner
    UNION ALL
    -- Deleted triggers still reserve IDs. Keep this marker in the digest,
    -- even on an empty table, without adding it to count(identity).
    SELECT '385.triggers',NULL::text,jsonb_build_array('reserved_through',last_value-(NOT is_called)::int)
    FROM ci_pipeline_triggers_id_seq
    UNION ALL
    SELECT '385.pipelines',id::text,jsonb_build_array(id,iid,project_id,source,trigger_id,created_at)
    FROM ci_pipelines
    UNION ALL
    SELECT '386.namespaces',id::text,jsonb_build_array(id,kind,parent_id,full_path,traversal_ids,
        personal_owner,shared_runners_enabled,allow_descendants_override_disabled_shared_runners)
    FROM namespaces
    UNION ALL
    SELECT '387.projects',id::text,jsonb_build_array(id,api_id,namespace_id,owner,name,
        shared_runners_enabled,updated_at)
    FROM projects
)
SELECT kind,count(identity),encode(sha256(convert_to(
    coalesce(jsonb_agg(payload ORDER BY identity COLLATE "C") FILTER (WHERE payload IS NOT NULL),'[]')::text,
    'UTF8')),'hex')
FROM (VALUES ('385.triggers'),('385.pipelines'),('386.namespaces'),('387.projects')) kinds(kind)
LEFT JOIN records USING(kind)
GROUP BY kind ORDER BY kind COLLATE "C";
