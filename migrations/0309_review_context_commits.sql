-- Preserve the selected commit metadata across force pushes and Git pruning.
CREATE TABLE review_context_commits (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id uuid NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    sha text NOT NULL CHECK (sha ~ '^[0-9a-f]{40}$'),
    details jsonb NOT NULL,
    UNIQUE (review_id,sha)
);
CREATE INDEX review_context_commits_by_review ON review_context_commits(review_id,id);
