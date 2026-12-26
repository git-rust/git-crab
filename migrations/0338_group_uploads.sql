-- Group and project Markdown attachments use the same chunk store. Every
-- upload belongs to exactly one scope, with internal issue links project-only.
ALTER TABLE project_uploads
    ALTER COLUMN project_id DROP NOT NULL,
    ADD COLUMN group_id bigint REFERENCES namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_uploads_scope CHECK (
        num_nonnulls(project_id, group_id) = 1 AND
        (group_id IS NULL OR internal_issue_id IS NULL)
    ),
    ADD UNIQUE (group_id, secret, filename);

CREATE INDEX group_uploads_created ON project_uploads(group_id, created_at DESC, id DESC)
    WHERE group_id IS NOT NULL;
