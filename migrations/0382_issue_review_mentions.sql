-- A mention belongs to the issue's history even after the MR text changes.
CREATE TABLE issue_review_mentions (
    id bigint PRIMARY KEY DEFAULT nextval('issue_notes_id_seq'),
    issue_id bigint NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    review_id uuid NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    author text NOT NULL REFERENCES accounts(username),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (issue_id, review_id)
);
CREATE INDEX issue_review_mentions_by_review ON issue_review_mentions(review_id);

-- Only readers with access to both issues and merge requests may use this view.
CREATE VIEW issue_activity_with_reviews AS
SELECT * FROM issue_activity
UNION ALL
SELECT m.id,m.issue_id,m.author,'mentioned in merge request !' || r.iid,
       m.created_at,m.created_at,true,false,forge_issue_discussion_id(m.issue_id,m.id),NULL::bigint
FROM issue_review_mentions m
JOIN issues i ON i.id=m.issue_id
JOIN reviews r ON r.id=m.review_id AND r.project_id=i.project_id;
