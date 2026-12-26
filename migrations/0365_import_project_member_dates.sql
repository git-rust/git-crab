-- Older receipts and undated sources carry no evidence of a source creation time.
ALTER TABLE gitlab_member_imports
    ADD COLUMN source_created_at timestamptz
    CHECK (project_id IS NOT NULL OR source_created_at IS NULL);
