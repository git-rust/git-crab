CREATE TABLE snippet_notes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snippet_id bigint NOT NULL REFERENCES snippets(id) ON DELETE CASCADE,
    author text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE,
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    discussion_id text NOT NULL DEFAULT forge_discussion_id() UNIQUE,
    individual boolean NOT NULL
);
CREATE INDEX snippet_notes_by_snippet ON snippet_notes(snippet_id,id);
