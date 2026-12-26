CREATE TABLE project_daily_fetches (
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    day date NOT NULL,
    fetches bigint NOT NULL CHECK (fetches > 0),
    PRIMARY KEY (project_id,day)
);
