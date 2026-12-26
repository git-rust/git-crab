-- The position belongs to the discussion. Removing the first note must not
-- discard another author's replies or their anchor on the original version.
CREATE TABLE issue_design_discussions (
    id uuid PRIMARY KEY,
    issue_id bigint NOT NULL,
    design_id bigint NOT NULL,
    version_id bigint NOT NULL,
    x integer NOT NULL,
    y integer NOT NULL,
    width integer NOT NULL CHECK (width > 0),
    height integer NOT NULL CHECK (height > 0),
    resolved_by text REFERENCES accounts(username) ON UPDATE CASCADE,
    resolved_at timestamptz,
    CHECK (x BETWEEN 0 AND width AND y BETWEEN 0 AND height),
    CHECK ((resolved_by IS NULL) = (resolved_at IS NULL)),
    FOREIGN KEY (issue_id, design_id) REFERENCES issue_designs(issue_id,id) ON DELETE CASCADE,
    FOREIGN KEY (issue_id, version_id) REFERENCES issue_design_versions(issue_id,id) ON DELETE CASCADE
);
CREATE INDEX issue_design_discussions_by_design ON issue_design_discussions(design_id, version_id);

-- GraphQL NoteID is global across all noteables, including migrated reviews.
CREATE TABLE issue_design_notes (
    id bigint PRIMARY KEY DEFAULT nextval('issue_notes_id_seq'),
    discussion_id uuid NOT NULL REFERENCES issue_design_discussions(id) ON DELETE CASCADE,
    author text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE,
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    editor text REFERENCES accounts(username) ON UPDATE CASCADE
);
CREATE INDEX issue_design_notes_by_thread ON issue_design_notes(discussion_id,id);
