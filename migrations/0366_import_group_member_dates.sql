-- Undated inputs and pre-upgrade receipts have no source time. Do not guess from live grants.
ALTER TABLE gitlab_member_imports
    ADD COLUMN group_source_created_at timestamptz
    CHECK (namespace_id IS NOT NULL OR group_source_created_at IS NULL);
