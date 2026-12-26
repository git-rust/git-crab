-- Imported tag runs remain terminal and have no push receipt or checkout work.
-- Older imports lack pipeline timing and continue to use job-derived values.
ALTER TABLE ci_pipelines
    DROP CONSTRAINT ci_imported_pipeline_is_terminal,
    ADD CONSTRAINT ci_imported_pipeline_is_terminal CHECK (
        NOT imported_history OR (
            status IN ('success', 'failed', 'canceled', 'skipped')
            AND ((source IN ('api', 'push', 'schedule') AND child_depth = 0)
                OR (source = 'parent_pipeline' AND child_depth = 1))
        )
    ),
    ADD COLUMN history_started_at timestamptz,
    ADD COLUMN history_finished_at timestamptz,
    ADD CONSTRAINT ci_history_timestamps CHECK (
        (history_started_at IS NULL AND history_finished_at IS NULL)
        OR (imported_history AND history_finished_at IS NOT NULL AND history_finished_at >= created_at
            AND (history_started_at IS NULL OR history_started_at BETWEEN created_at AND history_finished_at))
    );
