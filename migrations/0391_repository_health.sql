CREATE TABLE project_repository_health (
    project_id uuid PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    generated_at timestamptz[] NOT NULL CHECK (cardinality(generated_at) BETWEEN 1 AND 5),
    report jsonb
);
