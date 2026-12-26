ALTER TABLE issue_notes
    ADD COLUMN resolved_by text REFERENCES accounts(username),
    ADD COLUMN resolved_at timestamptz,
    ADD CHECK ((resolved_by IS NULL) = (resolved_at IS NULL)),
    ADD CHECK (resolved_at IS NULL OR thread_id IS NOT NULL);

-- The issue timeline also contains system notes, which have no resolution state.
CREATE VIEW issue_note_resolution AS
SELECT n.id, jsonb_build_object('type', 'DiscussionNote', 'resolvable', true,
    'resolved', n.resolved_at IS NOT NULL, 'resolved_at', n.resolved_at,
    'resolved_by', CASE WHEN a.username IS NOT NULL THEN jsonb_build_object(
        'id', a.api_id, 'username', a.username, 'name', coalesce(a.display_name,a.username)) END
) AS attributes
FROM issue_notes n LEFT JOIN accounts a ON a.username=n.resolved_by
WHERE n.thread_id IS NOT NULL;
