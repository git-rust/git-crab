CREATE TABLE ci_freeze_periods (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    freeze_start varchar(200) NOT NULL,
    freeze_end varchar(200) NOT NULL,
    cron_timezone varchar(255) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ci_freeze_periods_project_order ON ci_freeze_periods (project_id, created_at, id);
