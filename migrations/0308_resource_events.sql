CREATE TABLE resource_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issue_id bigint REFERENCES issues(id) ON DELETE CASCADE,
    review_id bigint REFERENCES reviews(api_id) ON DELETE CASCADE,
    CHECK (num_nonnulls(issue_id,review_id)=1),
    author text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind text NOT NULL CHECK (kind IN ('label','milestone','state')),
    action text NOT NULL,
    CHECK (CASE WHEN kind='state' THEN action IN ('closed','reopened','merged')
                ELSE action IN ('add','remove') END),
    label_id bigint REFERENCES project_labels(id) ON DELETE SET NULL,
    milestone_id bigint REFERENCES project_milestones(id) ON DELETE SET NULL,
    milestone_state text
);
CREATE INDEX resource_events_by_issue ON resource_events(issue_id,kind,id) WHERE issue_id IS NOT NULL;
CREATE INDEX resource_events_by_review ON resource_events(review_id,kind,id) WHERE review_id IS NOT NULL;
CREATE INDEX resource_events_by_label ON resource_events(label_id) WHERE label_id IS NOT NULL;
CREATE INDEX resource_events_by_milestone ON resource_events(milestone_id) WHERE milestone_id IS NOT NULL;
