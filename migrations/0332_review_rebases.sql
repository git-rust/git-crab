-- At most one outstanding rebase per review. Pending work survives restarts.
-- Store the authorization digest only until publication or rejection.
CREATE TABLE review_rebases (
    review_id uuid PRIMARY KEY REFERENCES reviews(id) ON DELETE CASCADE,
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    actor text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    token_digest bytea CHECK (octet_length(token_digest) = 32),
    source_branch text NOT NULL,
    target_branch text NOT NULL,
    head_sha text NOT NULL CHECK (head_sha ~ '^[0-9a-f]{40}$'),
    base_sha text NOT NULL CHECK (base_sha ~ '^[0-9a-f]{40}$'),
    result_sha text CHECK (result_sha ~ '^[0-9a-f]{40}$'),
    skip_ci boolean NOT NULL,
    failed boolean NOT NULL DEFAULT false,
    CHECK ((completed_at IS NULL) = (token_digest IS NOT NULL)),
    CHECK (NOT failed OR completed_at IS NOT NULL)
);
CREATE INDEX review_rebases_pending ON review_rebases(queued_at,review_id)
    WHERE completed_at IS NULL;
