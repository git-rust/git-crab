-- Only an attested imported closure can carry a source commit.
ALTER TABLE issue_state_events ADD COLUMN source_commit text
    CHECK (source_commit IS NULL OR
           (gitlab_source_id IS NOT NULL AND state='closed' AND source_commit ~ '^[0-9a-f]{40}$'));
