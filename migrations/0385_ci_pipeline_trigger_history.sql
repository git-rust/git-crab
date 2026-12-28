-- Older pipelines carry no trigger identity. Keep their trigger's last_used as
-- a fallback instead of guessing an association from a timestamp.
ALTER TABLE ci_pipeline_triggers ADD UNIQUE (project_id, id);

ALTER TABLE ci_pipelines
    ADD COLUMN trigger_id bigint,
    ADD CHECK (trigger_id IS NULL OR source = 'trigger'),
    ADD FOREIGN KEY (project_id, trigger_id)
        REFERENCES ci_pipeline_triggers (project_id, id) ON DELETE SET NULL (trigger_id);

CREATE INDEX ci_pipelines_by_trigger ON ci_pipelines (project_id, trigger_id, id DESC)
    WHERE trigger_id IS NOT NULL;
