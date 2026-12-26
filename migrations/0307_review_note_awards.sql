CREATE TABLE review_note_awards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note_id bigint NOT NULL REFERENCES review_comments(id) ON DELETE CASCADE,
    username text NOT NULL REFERENCES accounts(username) ON DELETE CASCADE,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(note_id, username, name)
);
CREATE INDEX review_note_awards_by_note ON review_note_awards(note_id, id);
