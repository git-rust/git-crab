CREATE TABLE wiki_activity (
    id bigint PRIMARY KEY DEFAULT nextval('push_events_id_seq'),
    seq bigint NOT NULL,
    slug text NOT NULL,
    action text NOT NULL CHECK (action IN ('created', 'updated', 'deleted')),
    actor text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (seq, slug),
    FOREIGN KEY (seq, slug) REFERENCES wiki_edits(seq, slug) ON DELETE CASCADE
);
