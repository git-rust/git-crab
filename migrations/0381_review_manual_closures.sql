-- A CE state event has its own identity and creation time, independent of
-- the closure metric. Keep the receipt if a local deletion removes the event.
CREATE TABLE gitlab_review_closures (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_review bigint NOT NULL,
    source_event bigint NOT NULL CHECK (source_event > 0),
    fingerprint bytea NOT NULL,
    event_id bigint UNIQUE REFERENCES resource_events(id) ON DELETE SET NULL,
    PRIMARY KEY (target_project, source_project, source_review),
    UNIQUE (target_project, source_project, source_event),
    FOREIGN KEY (target_project, source_project, source_review)
        REFERENCES gitlab_review_imports(target_project, source_project, source_review) ON DELETE CASCADE
);
