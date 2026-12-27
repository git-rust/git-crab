-- Only the CE user_preferences columns needed for the self-service API.
-- Leave missing rows absent. GitLab builds defaults in memory until a save.
CREATE TABLE user_preferences (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL UNIQUE REFERENCES accounts(api_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    show_whitespace_in_diffs boolean NOT NULL DEFAULT true,
    view_diffs_file_by_file boolean NOT NULL DEFAULT false,
    pass_user_identities_to_ci_jwt boolean NOT NULL DEFAULT false,
    policy_advanced_editor boolean NOT NULL DEFAULT false,
    emoji_skin_tone smallint NOT NULL DEFAULT 0 CHECK (emoji_skin_tone BETWEEN 0 AND 5),
    mobile_push_working_hours jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(mobile_push_working_hours) = 'object')
);
