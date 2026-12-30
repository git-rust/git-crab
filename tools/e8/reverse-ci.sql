-- Read immutable job bytes, never runner credentials or variables.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
DO $$
DECLARE
    schema_version bigint := (SELECT max(version) FROM public._sqlx_migrations WHERE success);
BEGIN
    IF schema_version >= 394 OR EXISTS (SELECT FROM pg_attribute
        WHERE attrelid='public.ci_jobs'::regclass AND attname='services' AND NOT attisdropped) THEN
        IF EXISTS (SELECT FROM public.ci_jobs WHERE services IS DISTINCT FROM '[]'::jsonb) THEN
            RAISE EXCEPTION 'Cannot replay SQLx 394 CI job services';
        END IF;
    END IF;
    IF schema_version >= 395 OR EXISTS (SELECT FROM pg_attribute
        WHERE attrelid='public.ci_jobs'::regclass AND attname='retry_remaining' AND NOT attisdropped) THEN
        IF EXISTS (SELECT FROM public.ci_jobs WHERE retry_remaining IS DISTINCT FROM 0) THEN
            RAISE EXCEPTION 'Cannot replay SQLx 395 CI job retry_remaining';
        END IF;
    END IF;
END $$;

SELECT json_build_object(
    'version', 1,
    'pipelines', (SELECT count(*) FROM ci_pipelines),
    'jobs', (SELECT count(*) FROM ci_jobs),
    'archives', (SELECT count(*) FROM ci_job_artifacts),
    'unsupported', (
        NOT EXISTS (SELECT FROM ci_artifact_settings
                    WHERE singleton AND keep_latest_artifact AND default_artifacts_expire_in = '30 days')
        OR EXISTS (
            SELECT FROM ci_pipeline_counters c
            FULL JOIN (SELECT project_id, max(iid) AS last_iid FROM ci_pipelines GROUP BY project_id) actual
              USING (project_id)
            WHERE c.last_iid IS DISTINCT FROM actual.last_iid
        )
        OR EXISTS (SELECT FROM ci_pipeline_variables)
        OR EXISTS (SELECT FROM ci_pipeline_schedules)
        OR EXISTS (SELECT FROM ci_pipeline_schedule_variables)
        OR EXISTS (SELECT FROM ci_project_runners)
        OR EXISTS (SELECT FROM ci_manual_job_variables)
        OR EXISTS (SELECT FROM ci_job_dotenv_reports)
    ),
    'history', json_agg(json_build_object(
        'project', p.project_id, 'path', r.owner || '/' || r.name, 'actor', p.actor,
        'id', p.id, 'iid', p.iid, 'ref', p.branch, 'sha', p.sha, 'before_sha', p.before_sha,
        'source', p.source, 'status', p.status, 'tag', p.tag, 'protected', p.protected_ref,
        'created_at', p.created_at, 'updated_at', p.updated_at, 'keep_latest', p.keep_latest_artifact,
        'builds', builds.rows
    ) ORDER BY p.id)
)
FROM ci_pipelines p
JOIN projects r ON r.id = p.project_id
CROSS JOIN LATERAL (
    SELECT json_agg(json_build_object(
        'id', j.id, 'name', j.name, 'stage', j.stage, 'index', j.stage_index,
        'status', j.status, 'when', j.run_when, 'script', j.script, 'tags', j.tags,
        'paths', j.artifact_paths, 'access', j.artifact_access,
        'created_at', j.created_at, 'queued_at', j.pending_at,
        'started_at', j.started_at, 'finished_at', j.finished_at,
        'trace', encode(j.trace,'base64'), 'trace_digest', encode(sha256(j.trace),'hex'),
        'archive', CASE WHEN a.job_id IS NOT NULL THEN json_build_object(
            'type', a.file_type, 'filename', a.filename, 'created_at', a.created_at,
            'expires_at', a.expires_at, 'digest', encode(a.digest,'hex'), 'data', encode(a.data,'base64')
        ) END
    ) ORDER BY j.stage_index, j.id) AS rows
    FROM ci_jobs j
    LEFT JOIN ci_job_artifacts a ON a.job_id = j.id
    WHERE j.pipeline_id = p.id AND NOT j.retried AND NOT j.manual_job AND NOT j.allow_failure
      AND j.image IS NULL AND j.environment IS NULL AND j.downstream_pipeline_id IS NULL
      AND j.yaml_variables = '{}' AND cardinality(j.after_script) = 0
      AND j.needs IS NULL AND j.dependencies IS NULL AND j.artifact_access = 0
) builds;
COMMIT;
