CREATE TABLE snippet_awards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snippet_id bigint NOT NULL REFERENCES snippets(id) ON DELETE CASCADE,
    username text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(snippet_id, username, name)
);
CREATE INDEX snippet_awards_by_snippet ON snippet_awards(snippet_id, id);

CREATE TABLE snippet_note_awards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note_id bigint NOT NULL REFERENCES snippet_notes(id) ON DELETE CASCADE,
    username text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(note_id, username, name)
);
CREATE INDEX snippet_note_awards_by_note ON snippet_note_awards(note_id, id);
