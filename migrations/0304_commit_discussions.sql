-- Existing commit comments remain individual notes. Preserve their webhook IDs.
ALTER TABLE commit_comments
    ADD COLUMN thread_id text CHECK (thread_id ~ '^[0-9a-f]{40}$'),
    ADD COLUMN updated_at timestamptz;
CREATE VIEW commit_comment_details AS SELECT n.*,
    coalesce(n.thread_id,left(encode(sha256(int8send(n.id)||uuid_send(n.project_id)),'hex'),40)) AS discussion_id
    FROM commit_comments n;
