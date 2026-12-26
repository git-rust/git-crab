-- A project's private design Git history can alternate between issues.
-- Old version rows had no verified Git parent. Preserve their existing
-- GraphQL refs, and never advertise such a guess in a portable annotation.
ALTER TABLE issue_design_versions ADD COLUMN parent_sha text CHECK (parent_sha ~ '^[0-9a-f]{40}$');

-- A local pin may already have moved before this migration. Keep existing
-- positions readable without inventing their original coordinates.
ALTER TABLE issue_design_discussions
    ADD COLUMN source_thread text CHECK (source_thread ~ '^[0-9a-f]{40}$'),
    ADD COLUMN had_old_path boolean NOT NULL DEFAULT false,
    ADD COLUMN original_x integer,
    ADD COLUMN original_y integer,
    ADD COLUMN original_width integer,
    ADD COLUMN original_height integer,
    ADD CONSTRAINT design_original_coordinates CHECK (
        num_nonnulls(original_x, original_y, original_width, original_height) = 0 OR
        (num_nonnulls(original_x, original_y, original_width, original_height) = 4
         AND original_width > 0 AND original_height > 0
         AND original_x BETWEEN 0 AND original_width AND original_y BETWEEN 0 AND original_height)
    );
ALTER TABLE issue_design_notes
    ADD COLUMN imported boolean NOT NULL DEFAULT false,
    ADD COLUMN last_edited_at timestamptz;
UPDATE issue_design_notes SET last_edited_at=updated_at WHERE editor IS NOT NULL;
ALTER TABLE issue_design_notes ADD CONSTRAINT design_note_editor
    CHECK ((editor IS NULL) = (last_edited_at IS NULL));

CREATE OR REPLACE FUNCTION forge_issue_designs(viewer text, pid uuid, issue bigint, version bigint)
RETURNS TABLE(design_id bigint, filename text, iid bigint, event text,
              sha text, base_sha text, action_version bigint, position_value integer)
LANGUAGE SQL STABLE AS $$
    WITH selected AS (
        SELECT v.id,v.sha,v.parent_sha,v.issue_id,i.iid
        FROM forge_readable_issues(viewer,pid) i
        JOIN issue_design_versions v ON v.issue_id=i.id
        WHERE i.id=issue AND (version IS NULL OR v.id=version)
        ORDER BY v.id DESC LIMIT 1
    )
    SELECT d.id,d.filename,s.iid,
        CASE WHEN a.version_id=s.id THEN a.event ELSE 'none' END,
        s.sha,coalesce(s.parent_sha,(SELECT p.sha FROM issue_design_versions p WHERE p.issue_id=s.issue_id
            AND p.id<s.id ORDER BY p.id DESC LIMIT 1),repeat('0',40)),
        a.version_id,d.relative_position
    FROM selected s JOIN issue_designs d ON d.issue_id=s.issue_id
    JOIN LATERAL (
        SELECT da.version_id,da.event FROM issue_design_actions da
        WHERE da.design_id=d.id AND da.version_id<=s.id ORDER BY da.version_id DESC LIMIT 1
    ) a ON a.event<>'deletion'
$$;
