-- Existing shares have no recorded creation time.
ALTER TABLE project_group_links ADD COLUMN created_at timestamptz;
ALTER TABLE project_group_links ALTER COLUMN created_at SET DEFAULT now();
