\set ON_ERROR_STOP on
\if :{?pipeline_id}
\else
  \set pipeline_id ''
\endif
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;

-- A full export starts from pipelines. Reject rows that the nested joins
-- would otherwise drop. A single pipeline cannot account for unrelated rows.
SELECT nullif(:'pipeline_id', '') IS NULL AS full_project
\gset
\if :full_project
SELECT EXISTS (
    SELECT FROM p_ci_builds b
    WHERE b.project_id = :'project_id'::bigint AND NOT EXISTS (
        SELECT FROM p_ci_pipelines p
        WHERE p.project_id = b.project_id AND p.partition_id = b.partition_id AND p.id = b.commit_id
    )
) AS unlinked_ci_job, EXISTS (
    SELECT FROM p_ci_job_artifacts a
    WHERE a.project_id = :'project_id'::bigint AND NOT EXISTS (
        SELECT FROM p_ci_builds b
        WHERE b.project_id = a.project_id AND b.partition_id = a.partition_id AND b.id = a.job_id
    )
) AS unlinked_ci_artifact
\gset
\if :unlinked_ci_job
DO $$ BEGIN RAISE EXCEPTION 'unlinked_ci_job'; END $$;
\endif
\if :unlinked_ci_artifact
DO $$ BEGIN RAISE EXCEPTION 'unlinked_ci_artifact'; END $$;
\endif
\endif

-- A build may outlive its definition instance. If one exists, require exactly
-- one same-project definition in the job's partition before writing any rows.
SELECT EXISTS (
    SELECT FROM p_ci_builds b
    WHERE b.project_id = :'project_id'::bigint AND b.type = 'Ci::Build'
        AND (nullif(:'pipeline_id', '') IS NULL OR b.commit_id = nullif(:'pipeline_id', '')::bigint)
        AND EXISTS (
            SELECT FROM p_ci_job_definition_instances i
            LEFT JOIN p_ci_job_definitions d ON d.partition_id = i.partition_id AND d.id = i.job_definition_id
                AND d.project_id = i.project_id AND i.project_id = b.project_id
            WHERE i.partition_id = b.partition_id AND i.job_id = b.id
            HAVING count(*) > 1 OR bool_or(d.id IS NULL
                OR jsonb_typeof(d.config) IS DISTINCT FROM 'object'
                OR jsonb_typeof(coalesce(d.config->'tag_list', '[]'::jsonb)) <> 'array'
                OR jsonb_path_exists(d.config, '$.tag_list[*] ? (@.type() != "string")'))
        )
) AS invalid_ci_job_definition
\gset
\if :invalid_ci_job_definition
DO $$ BEGIN RAISE EXCEPTION 'invalid_ci_job_definition'; END $$;
\endif

SELECT CASE WHEN ancestry.parent IS NULL THEN snapshot.entry
    ELSE (snapshot.entry::jsonb || jsonb_build_object('parent', ancestry.parent))::json END
FROM p_ci_pipelines p
LEFT JOIN LATERAL (
    SELECT jsonb_build_object(
        'partition_id', e.source_partition_id,
        'id', e.source_pipeline_id,
        'bridge_id', e.source_job_id
    ) AS parent
    FROM ci_sources_pipelines e
    WHERE p.source = 12 AND e.project_id = p.project_id AND e.source_project_id = p.project_id
        AND e.partition_id = p.partition_id AND e.pipeline_id = p.id
) ancestry ON true
CROSS JOIN LATERAL (
    SELECT jsonb_agg(jsonb_build_object(
        'id', b.id,
        'user_id', b.user_id,
        'runner_id', b.runner_id,
        'type', b.type,
        'name', b.name,
        'stage', s.name,
        'stage_index', b.stage_idx,
        'status', b.status,
        'ref', b.ref,
        'tag', b.tag,
        'when', b.when,
        'retried', b.retried,
        'allow_failure', b.allow_failure,
        'failure_reason', b.failure_reason,
        'created_at', b.created_at AT TIME ZONE 'UTC',
        'queued_at', b.queued_at AT TIME ZONE 'UTC',
        'started_at', b.started_at AT TIME ZONE 'UTC',
        'finished_at', b.finished_at AT TIME ZONE 'UTC',
        'erased_at', b.erased_at AT TIME ZONE 'UTC',
        'artifacts_expire_at', b.artifacts_expire_at AT TIME ZONE 'UTC',
        'artifacts', coalesce(artifacts.entries, '[]'::jsonb)
    ) || CASE WHEN b.type = 'Ci::Build' THEN jsonb_build_object('tag_list', coalesce((
        SELECT d.config->'tag_list'
        FROM p_ci_job_definition_instances i
        JOIN p_ci_job_definitions d ON d.project_id = i.project_id AND d.partition_id = i.partition_id
            AND d.id = i.job_definition_id
        WHERE i.project_id = b.project_id AND i.partition_id = b.partition_id AND i.job_id = b.id
    ), '[]'::jsonb)) ELSE coalesce(bridge.trigger, '{}'::jsonb) END ORDER BY b.id) AS entries
    FROM p_ci_builds b
    LEFT JOIN p_ci_stages s ON s.partition_id = b.partition_id
        AND s.id = b.stage_id AND s.project_id = b.project_id AND s.pipeline_id = p.id
    LEFT JOIN LATERAL (
        SELECT jsonb_build_object('trigger', jsonb_build_object('include', local.path)) AS trigger
        FROM p_ci_job_definition_instances i
        JOIN p_ci_job_definitions d ON d.project_id = i.project_id AND d.partition_id = i.partition_id
            AND d.id = i.job_definition_id
        CROSS JOIN LATERAL (
            SELECT d.config #> '{options,trigger,include,0}' AS path
        ) local
        WHERE b.type = 'Ci::Bridge' AND i.project_id = b.project_id
            AND i.partition_id = b.partition_id AND i.job_id = b.id
            AND jsonb_typeof(local.path->'local') = 'string'
            AND local.path = jsonb_build_object('local', local.path->'local')
            AND d.config #> '{options,trigger,include}' = jsonb_build_array(local.path)
            -- Keep the bridge job, but omit its trigger when import would lose
            -- a strategy or forwarding override. CE treats null flags as defaults.
            AND jsonb_strip_nulls(d.config #> '{options,trigger}') <@ jsonb_build_object(
                'include', jsonb_build_array(local.path),
                'forward', '{"yaml_variables":true,"pipeline_variables":false}'::jsonb
            )
    ) bridge ON true
    CROSS JOIN LATERAL (
        SELECT jsonb_agg(jsonb_build_object(
            'id', a.id,
            'type', a.file_type,
            'format', a.file_format,
            'location', a.file_location,
            'path', a.file_final_path,
            'store', a.file_store,
            'filename', a.file,
            'size', a.size,
            'sha256', CASE WHEN octet_length(a.file_sha256) = 64
                THEN encode(a.file_sha256, 'escape')
                ELSE encode(a.file_sha256, 'hex') END,
            'accessibility', a.accessibility,
            'locked', a.locked,
            'created_at', a.created_at,
            'expires_at', a.expire_at
        ) ORDER BY a.id) AS entries
        FROM p_ci_job_artifacts a
        WHERE a.project_id = b.project_id AND a.partition_id = b.partition_id AND a.job_id = b.id
    ) artifacts
    WHERE b.project_id = p.project_id AND b.partition_id = p.partition_id AND b.commit_id = p.id
) jobs
CROSS JOIN LATERAL (
    SELECT json_build_object(
        'project_id', p.project_id,
        'partition_id', p.partition_id,
        'id', p.id,
        'iid', p.iid,
        'source', p.source,
        'user_id', p.user_id,
        'status', p.status,
        'sha', p.sha,
        'before_sha', p.before_sha,
        'ref', p.ref,
        'tag', p.tag,
        'protected', p.protected,
        'pipeline_schedule_id', p.pipeline_schedule_id,
        'trigger_id', p.trigger_id,
        'merge_request_id', p.merge_request_id,
        'created_at', p.created_at AT TIME ZONE 'UTC',
        'updated_at', p.updated_at AT TIME ZONE 'UTC',
        'started_at', p.started_at AT TIME ZONE 'UTC',
        'finished_at', p.finished_at AT TIME ZONE 'UTC',
        'jobs', coalesce(jobs.entries, '[]'::jsonb)
    ) AS entry
) snapshot
WHERE p.project_id = :'project_id'::bigint
  AND (nullif(:'pipeline_id', '') IS NULL OR p.id = nullif(:'pipeline_id', '')::bigint)
ORDER BY p.id, p.partition_id;

COMMIT;
