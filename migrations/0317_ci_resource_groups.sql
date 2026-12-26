CREATE TABLE ci_resource_groups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    key text NOT NULL CHECK (char_length(key) BETWEEN 1 AND 255),
    process_mode text NOT NULL DEFAULT 'unordered'
        CHECK (process_mode IN ('unordered','oldest_first','newest_first','newest_ready_first')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id,key)
);
ALTER TABLE ci_jobs ADD COLUMN resource_group_id bigint REFERENCES ci_resource_groups(id) ON DELETE SET NULL;
CREATE INDEX ci_resource_queue ON ci_jobs(resource_group_id,pipeline_id)
    WHERE resource_group_id IS NOT NULL AND status IN ('created','pending','running','canceling');

-- Look ahead to upcoming pipelines for oldest/newest first. Ready-first only
-- considers jobs already pending. Do not impose an order within one pipeline.
CREATE FUNCTION ci_resource_available(resource_id bigint, candidate bigint)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT resource_id IS NULL OR NOT EXISTS (
        SELECT FROM ci_jobs j JOIN ci_resource_groups g ON g.id=j.resource_group_id
        WHERE g.id=resource_id AND j.status IN ('created','pending','running','canceling')
          AND (j.status IN ('running','canceling')
            OR (NOT j.retried AND (
                (g.process_mode='oldest_first' AND j.pipeline_id<candidate)
                OR (g.process_mode='newest_first' AND j.pipeline_id>candidate)
                OR (g.process_mode='newest_ready_first' AND j.status='pending' AND j.pipeline_id>candidate)
            )))
    )
$$;
