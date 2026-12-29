ALTER TABLE namespaces ADD COLUMN request_access_enabled boolean NOT NULL DEFAULT true;
ALTER TABLE projects ADD COLUMN request_access_enabled boolean NOT NULL DEFAULT true;

-- A pending request is not a grant. Only an explicit approval adds a member.
CREATE TABLE membership_requests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    group_id bigint REFERENCES namespaces(id) ON DELETE CASCADE,
    project_id uuid REFERENCES projects(id) ON DELETE CASCADE,
    user_id bigint NOT NULL REFERENCES accounts(api_id) ON DELETE CASCADE,
    requested_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    CHECK (num_nonnulls(group_id, project_id) = 1),
    UNIQUE (group_id, user_id),
    UNIQUE (project_id, user_id)
);
CREATE INDEX membership_requests_user ON membership_requests(user_id);
