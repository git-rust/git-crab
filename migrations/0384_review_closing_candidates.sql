-- Unmerged review text is not evidence that a merge closed an issue.
-- Existing merge receipts and issue state remain untouched.
CREATE TABLE review_closing_candidates (
    review_id uuid NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    issue_id bigint NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    PRIMARY KEY (review_id,issue_id)
);
CREATE INDEX review_closing_candidates_by_issue ON review_closing_candidates(issue_id,review_id);
