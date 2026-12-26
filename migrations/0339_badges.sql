CREATE TABLE badges (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id uuid REFERENCES projects(id) ON DELETE CASCADE,
    group_id bigint REFERENCES namespaces(id) ON DELETE CASCADE,
    name varchar(255),
    link_url text NOT NULL,
    image_url text NOT NULL,
    CHECK (num_nonnulls(project_id, group_id) = 1)
);

CREATE INDEX project_badges ON badges(project_id, id) WHERE project_id IS NOT NULL;
CREATE INDEX group_badges ON badges(group_id, id) WHERE group_id IS NOT NULL;
