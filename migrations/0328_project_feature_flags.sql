CREATE TABLE project_feature_flags (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name varchar(63) NOT NULL,
    description varchar(255),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id,name),
    UNIQUE (project_id,id)
);

CREATE TABLE feature_flag_strategies (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id uuid NOT NULL,
    flag_id bigint NOT NULL,
    name text NOT NULL CHECK (name IN ('default','userWithId','gitlabUserList',
        'gradualRolloutUserId','flexibleRollout')),
    parameters jsonb NOT NULL CHECK (jsonb_typeof(parameters)='object'),
    user_list_id bigint,
    CHECK ((name='gitlabUserList')=(user_list_id IS NOT NULL)),
    FOREIGN KEY (project_id,flag_id) REFERENCES project_feature_flags(project_id,id) ON DELETE CASCADE,
    FOREIGN KEY (project_id,user_list_id) REFERENCES feature_flag_user_lists(project_id,id)
);
CREATE INDEX feature_flag_strategies_by_flag ON feature_flag_strategies (flag_id,id);
CREATE INDEX feature_flag_strategies_by_list ON feature_flag_strategies (user_list_id)
    WHERE user_list_id IS NOT NULL;

CREATE TABLE feature_flag_scopes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    strategy_id bigint NOT NULL REFERENCES feature_flag_strategies(id) ON DELETE CASCADE,
    environment_scope varchar(255) NOT NULL,
    UNIQUE (strategy_id,environment_scope)
);
