CREATE TABLE review_work_items (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id uuid NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    issue_id bigint NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    closes boolean NOT NULL,
    UNIQUE (review_id, issue_id)
);
CREATE INDEX review_work_items_by_issue ON review_work_items(issue_id, review_id);
