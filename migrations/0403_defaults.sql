INSERT INTO public.ci_artifact_settings (
    singleton, keep_latest_artifact, default_artifacts_expire_in
) VALUES (true, true, '30 days');

INSERT INTO public.instance_settings (
    singleton, signup_enabled, can_create_group, top_level_group_creation_enabled,
    default_projects_limit, minimum_password_length,
    deletion_adjourned_period, default_syntax_highlighting_theme
) VALUES (true, true, true, true, 100000, 8, 30, 1);
