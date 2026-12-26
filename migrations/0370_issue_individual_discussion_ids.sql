-- A CE discussion address on an individual note does not make it a thread.
-- Existing URLs keep the generated address until a reply promotes the note.
ALTER TABLE issue_notes ADD COLUMN imported_discussion_id text
    CHECK (imported_discussion_id ~ '^[0-9a-f]{40}$'
           AND (thread_id IS NULL OR thread_id = imported_discussion_id));

-- Keep the original column order and the lookup index from 0188.
CREATE OR REPLACE VIEW issue_discussion_notes AS
SELECT n.id,n.issue_id,n.author,n.body,n.created_at,n.updated_at,n.internal,n.thread_id,
       coalesce(n.thread_id,n.imported_discussion_id,forge_issue_discussion_id(n.issue_id,n.id)) AS discussion_id
FROM issue_notes n;

DROP INDEX issue_notes_by_discussion;
CREATE INDEX issue_notes_by_discussion ON issue_notes(
    issue_id, (coalesce(thread_id, imported_discussion_id, forge_issue_discussion_id(issue_id, id))), id
);
