CREATE TABLE feature_flag_user_list_counters (
    project_id uuid PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    last_iid bigint NOT NULL CHECK (last_iid > 0)
);

CREATE TABLE feature_flag_user_lists (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    iid bigint NOT NULL,
    name varchar(255) NOT NULL,
    user_xids text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id,iid),
    UNIQUE (project_id,name),
    UNIQUE (project_id,id)
);
