ALTER TABLE ci_jobs ADD COLUMN retry_remaining smallint NOT NULL DEFAULT 0
    CHECK (retry_remaining BETWEEN 0 AND 2);
