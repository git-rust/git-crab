-- A group subscription covers the label in all projects. A project subscription
-- is local to that project, including when its label is inherited or promoted.
CREATE TABLE label_subscriptions (
    label_id bigint NOT NULL REFERENCES project_labels(id) ON DELETE CASCADE,
    username text NOT NULL REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    project_id uuid REFERENCES projects(id) ON DELETE CASCADE,
    UNIQUE NULLS NOT DISTINCT (label_id, username, project_id)
);
