CREATE TABLE issue_note_awards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note_id bigint NOT NULL REFERENCES issue_notes(id) ON DELETE CASCADE,
    username text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(note_id, username, name)
);
CREATE INDEX issue_note_awards_by_note ON issue_note_awards(note_id, id);
