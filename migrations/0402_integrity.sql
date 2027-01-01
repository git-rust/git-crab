ALTER TABLE public.account_avatars
    ADD CONSTRAINT account_avatars_content_check CHECK ((octet_length(content) >= 1) AND (octet_length(content) <= 204800)),
    ADD CONSTRAINT account_avatars_pkey PRIMARY KEY (username);

ALTER TABLE public.account_notification_settings
    ADD CONSTRAINT account_notification_settings_events_check CHECK (jsonb_typeof(events) = 'object'),
    ADD CONSTRAINT account_notification_settings_level_check CHECK (
        level IN ('global', 'watch', 'participating', 'mention', 'disabled', 'custom')
    ),
    ADD CONSTRAINT account_notification_settings_pkey PRIMARY KEY (username);

ALTER TABLE public.account_passkeys
    ADD CONSTRAINT account_passkeys_name_check CHECK ((length(name) >= 1) AND (length(name) <= 255)),
    ADD CONSTRAINT account_passkeys_credential_id_key UNIQUE (credential_id),
    ADD CONSTRAINT account_passkeys_pkey PRIMARY KEY (id);

ALTER TABLE public.account_password_resets
    ADD CONSTRAINT account_password_resets_token_digest_check CHECK (octet_length(token_digest) = 32),
    ADD CONSTRAINT account_password_resets_pkey PRIMARY KEY (username),
    ADD CONSTRAINT account_password_resets_token_digest_key UNIQUE (token_digest);

ALTER TABLE public.account_personal_token_feeds
    ADD CONSTRAINT account_personal_token_feeds_calendar_digest_key UNIQUE (calendar_digest),
    ADD CONSTRAINT account_personal_token_feeds_pkey PRIMARY KEY (username),
    ADD CONSTRAINT account_personal_token_feeds_token_key UNIQUE (token);

ALTER TABLE public.account_registrations
    ADD CONSTRAINT account_registrations_pkey PRIMARY KEY (username);

ALTER TABLE public.account_scoped_notification_settings
    ADD CONSTRAINT account_scoped_notification_settings_check CHECK (num_nonnulls(namespace_id, project_id) = 1),
    ADD CONSTRAINT account_scoped_notification_settings_level_check CHECK (
        level IN ('global', 'watch', 'participating', 'mention', 'disabled', 'custom')
    ),
    ADD CONSTRAINT account_scoped_notification_s_username_namespace_id_project_key UNIQUE NULLS NOT DISTINCT (username, namespace_id, project_id);

ALTER TABLE public.account_secondary_emails
    ADD CONSTRAINT account_secondary_emails_confirmation_digest_key UNIQUE (confirmation_digest),
    ADD CONSTRAINT account_secondary_emails_pkey PRIMARY KEY (id);

ALTER TABLE public.account_totp
    ADD CONSTRAINT account_totp_last_counter_check CHECK (last_counter >= 0),
    ADD CONSTRAINT account_totp_secret_check CHECK (octet_length(secret) = 48),
    ADD CONSTRAINT account_totp_pkey PRIMARY KEY (id);

ALTER TABLE public.account_totp_challenges
    ADD CONSTRAINT account_totp_challenges_digest_check CHECK (octet_length(digest) = 32),
    ADD CONSTRAINT account_totp_challenges_password_fingerprint_check CHECK (octet_length(password_fingerprint) = 32),
    ADD CONSTRAINT account_totp_challenges_pkey PRIMARY KEY (digest);

ALTER TABLE public.accounts
    ADD CONSTRAINT accounts_color_scheme_id_check CHECK ((color_scheme_id >= 1) AND (color_scheme_id <= 7)),
    ADD CONSTRAINT accounts_login_failed_attempts_check CHECK (login_failed_attempts >= 0),
    ADD CONSTRAINT accounts_login_unlock_digest_check CHECK (octet_length(login_unlock_digest) = 32),
    ADD CONSTRAINT accounts_projects_limit_check CHECK (projects_limit >= 0),
    ADD CONSTRAINT accounts_api_id_key UNIQUE (api_id),
    ADD CONSTRAINT accounts_login_unlock_digest_key UNIQUE (login_unlock_digest),
    ADD CONSTRAINT accounts_pkey PRIMARY KEY (username),
    ADD CONSTRAINT accounts_primary_email_confirmation_key UNIQUE (primary_email_confirmation),
    ADD CONSTRAINT accounts_webauthn_handle_key UNIQUE (webauthn_handle);

ALTER TABLE public.badges
    ADD CONSTRAINT badges_check CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT badges_pkey PRIMARY KEY (id);

ALTER TABLE public.board_issue_positions
    ADD CONSTRAINT board_issue_positions_pkey PRIMARY KEY (board_id, issue_id);

ALTER TABLE public.board_visits
    ADD CONSTRAINT board_visits_pkey PRIMARY KEY (username, board_id);

ALTER TABLE public.browser_remember_tokens
    ADD CONSTRAINT browser_remember_tokens_pkey PRIMARY KEY (digest);

ALTER TABLE public.browser_sessions
    ADD CONSTRAINT browser_sessions_digest_check CHECK (octet_length(digest) = 32),
    ADD CONSTRAINT browser_sessions_pkey PRIMARY KEY (digest),
    ADD CONSTRAINT browser_sessions_public_id_key UNIQUE (public_id);

ALTER TABLE public.ci_artifact_settings
    ADD CONSTRAINT ci_artifact_settings_singleton_check CHECK (singleton),
    ADD CONSTRAINT ci_artifact_settings_pkey PRIMARY KEY (singleton);

ALTER TABLE public.ci_catalog_projects
    ADD CONSTRAINT ci_catalog_projects_pkey PRIMARY KEY (project_id);

ALTER TABLE public.ci_catalog_versions
    ADD CONSTRAINT ci_catalog_versions_pkey PRIMARY KEY (release_id);

ALTER TABLE public.ci_deployment_counters
    ADD CONSTRAINT ci_deployment_counters_pkey PRIMARY KEY (project_id);

ALTER TABLE public.ci_deployments
    ADD CONSTRAINT ci_deployments_check CHECK (
        ((job_id IS NOT NULL)
        AND (num_nonnulls(api_ref, api_sha, api_tag, api_actor, api_status, api_updated_at, api_finished_at) = 0))
        OR ((job_id IS NULL)
        AND (num_nonnulls(api_ref, api_sha, api_tag, api_actor, api_status, api_updated_at) = 6)
        AND api_status IN ('running', 'success', 'failed', 'canceled')
        AND ((api_status = 'running') = (api_finished_at IS NULL)))
    ),
    ADD CONSTRAINT ci_deployments_job_id_key UNIQUE (job_id),
    ADD CONSTRAINT ci_deployments_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_deployments_project_id_iid_key UNIQUE (project_id, iid);

ALTER TABLE public.ci_environment_stop_requests
    ADD CONSTRAINT ci_environment_stop_requests_pkey PRIMARY KEY (environment_id);

ALTER TABLE public.ci_environments
    ADD CONSTRAINT ci_environments_auto_stop_setting_check CHECK (auto_stop_setting IN ('always', 'with_action')),
    ADD CONSTRAINT ci_environments_state_check CHECK (state IN ('available', 'stopping', 'stopped')),
    ADD CONSTRAINT ci_environments_tier_check CHECK (tier IN ('production', 'staging', 'testing', 'development', 'other')),
    ADD CONSTRAINT ci_environments_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_environments_project_id_name_key UNIQUE (project_id, name),
    ADD CONSTRAINT ci_environments_project_id_slug_key UNIQUE (project_id, slug);

ALTER TABLE public.ci_external_statuses
    ADD CONSTRAINT ci_external_statuses_status_check CHECK (
        status IN ('pending', 'running', 'success', 'failed', 'canceled', 'skipped')
    ),
    ADD CONSTRAINT ci_external_statuses_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_freeze_periods
    ADD CONSTRAINT ci_freeze_periods_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_group_variables
    ADD CONSTRAINT ci_group_variables_check CHECK ((NOT hidden) OR masked),
    ADD CONSTRAINT ci_group_variables_variable_type_check CHECK (variable_type IN ('env_var', 'file')),
    ADD CONSTRAINT ci_group_variables_group_id_key_environment_scope_key UNIQUE (group_id, key, environment_scope),
    ADD CONSTRAINT ci_group_variables_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_instance_variables
    ADD CONSTRAINT ci_instance_variables_check CHECK ((NOT hidden) OR masked),
    ADD CONSTRAINT ci_instance_variables_environment_scope_check CHECK (environment_scope = '*'::text),
    ADD CONSTRAINT ci_instance_variables_instance_owner_check CHECK (instance_owner),
    ADD CONSTRAINT ci_instance_variables_variable_type_check CHECK (variable_type IN ('env_var', 'file')),
    ADD CONSTRAINT ci_instance_variables_key_key UNIQUE (key),
    ADD CONSTRAINT ci_instance_variables_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_job_artifacts
    ADD CONSTRAINT ci_job_artifacts_data_check CHECK (octet_length(data) <= 16777216),
    ADD CONSTRAINT ci_job_artifacts_digest_check CHECK (octet_length(digest) = 32),
    ADD CONSTRAINT ci_job_artifacts_file_type_check CHECK (
        file_type IN ('archive', 'junit', 'dotenv', 'codequality', 'cobertura', 'jacoco', 'annotations')
    ),
    ADD CONSTRAINT ci_job_artifacts_pkey PRIMARY KEY (job_id, file_type);

ALTER TABLE public.ci_job_cross_artifact_sources
    ADD CONSTRAINT ci_job_cross_artifact_sources_check CHECK (consumer <> producer),
    ADD CONSTRAINT ci_job_cross_artifact_sources_pkey PRIMARY KEY (consumer, producer);

ALTER TABLE public.ci_job_dotenv_reports
    ADD CONSTRAINT ci_job_dotenv_reports_digest_check CHECK (octet_length(digest) = 32),
    ADD CONSTRAINT ci_job_dotenv_reports_size_check CHECK ((size > 0) AND (size < 5120)),
    ADD CONSTRAINT ci_job_dotenv_reports_pkey PRIMARY KEY (job_id);

ALTER TABLE public.ci_job_token_group_allowlist
    ADD CONSTRAINT ci_job_token_group_allowlist_pkey PRIMARY KEY (destination_id, group_id);

ALTER TABLE public.ci_job_token_project_allowlist
    ADD CONSTRAINT ci_job_token_project_allowlist_pkey PRIMARY KEY (destination_id, job_project_id);

ALTER TABLE public.ci_job_triggered_pipelines
    ADD CONSTRAINT ci_job_triggered_pipelines_pkey PRIMARY KEY (pipeline_id);

ALTER TABLE public.ci_jobs
    ADD CONSTRAINT ci_jobs_artifact_access_check CHECK (artifact_access = ANY (ARRAY[0, 30, 40, 100])),
    ADD CONSTRAINT ci_jobs_artifact_when_check CHECK (artifact_when IN ('on_success', 'on_failure', 'always')),
    ADD CONSTRAINT ci_jobs_bridge_includes_check CHECK (
        CASE jsonb_typeof(bridge_includes)
            WHEN 'array' THEN ((jsonb_array_length(bridge_includes) >= 1) AND (jsonb_array_length(bridge_includes) <= 3))
            WHEN 'object' THEN COALESCE((jsonb_typeof((bridge_includes -> 'project')) = 'string'), false)
            ELSE (bridge_includes IS NULL)
        END
    ),
    ADD CONSTRAINT ci_jobs_cache_check CHECK (jsonb_typeof(cache) = 'array'),
    ADD CONSTRAINT ci_jobs_check CHECK ((downstream_pipeline_id IS NULL) OR (bridge_includes IS NOT NULL)),
    ADD CONSTRAINT ci_jobs_check1 CHECK (
        (bridge_strategy IS NULL) OR (bridge_strategy IN ('mirror', 'depend') AND (bridge_includes IS NOT NULL))
    ),
    ADD CONSTRAINT ci_jobs_check2 CHECK ((NOT bridge_canceled) OR (bridge_strategy IS NOT NULL)),
    ADD CONSTRAINT ci_jobs_coverage_report_pair CHECK (
        ((artifact_coverage_format IS NULL)
        AND (artifact_coverage_path IS NULL))
        OR ((artifact_coverage_format IS NOT NULL)
        AND (artifact_coverage_path IS NOT NULL)
        AND artifact_coverage_format IN ('cobertura', 'jacoco'))
    ),
    ADD CONSTRAINT ci_jobs_delayed_seconds_check CHECK (
        (delayed_seconds > (0)::double precision) AND (delayed_seconds <= (604800)::double precision)
    ),
    ADD CONSTRAINT ci_jobs_environment_auto_stop_seconds_check CHECK (
        (environment_auto_stop_seconds > (0)::double precision)
        AND (environment_auto_stop_seconds <= ('31557600000'::bigint)::double precision)
    ),
    ADD CONSTRAINT ci_jobs_image_check CHECK ((image IS NULL) OR (jsonb_typeof(image) = 'object')),
    ADD CONSTRAINT ci_jobs_job_annotations_check CHECK (jsonb_typeof(job_annotations) = 'array'),
    ADD CONSTRAINT ci_jobs_parallel_nodes CHECK (
        ((node_index IS NULL)
        AND (node_total = 1))
        OR ((node_index IS NOT NULL)
        AND ((node_total >= 1)
        AND (node_total <= 200))
        AND ((node_index >= 1)
        AND (node_index <= node_total)))
    ),
    ADD CONSTRAINT ci_jobs_retry_remaining_check CHECK ((retry_remaining >= 0) AND (retry_remaining <= 2)),
    ADD CONSTRAINT ci_jobs_run_when_check CHECK (run_when IN ('on_success', 'on_failure', 'always')),
    ADD CONSTRAINT ci_jobs_scheduled_at_check CHECK ((status = 'scheduled') = (scheduled_at IS NOT NULL)),
    ADD CONSTRAINT ci_jobs_scheduled_denials_check CHECK ((scheduled_denials >= 0) AND (scheduled_denials <= 4)),
    ADD CONSTRAINT ci_jobs_scheduled_retry_check CHECK (
        (status = 'scheduled') OR ((scheduled_retry_at IS NULL) AND (scheduled_denials = 0))
    ),
    ADD CONSTRAINT ci_jobs_services_check CHECK (jsonb_typeof(services) = 'array'),
    ADD CONSTRAINT ci_jobs_status_check CHECK (
        status IN ('created', 'manual', 'scheduled', 'pending', 'running', 'canceling', 'success', 'failed', 'skipped', 'canceled')
    ),
    ADD CONSTRAINT ci_jobs_timeout_seconds_check CHECK ((timeout_seconds > 0) AND (timeout_seconds < 2629746)),
    ADD CONSTRAINT ci_jobs_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_junit_failures
    ADD CONSTRAINT ci_junit_failures_test_key_check CHECK (octet_length(test_key) = 32),
    ADD CONSTRAINT ci_junit_failures_pkey PRIMARY KEY (job_id, test_key);

ALTER TABLE public.ci_junit_history_queue
    ADD CONSTRAINT ci_junit_history_queue_pkey PRIMARY KEY (pipeline_id);

ALTER TABLE public.ci_manual_job_variables
    ADD CONSTRAINT ci_manual_job_variables_variable_type_check CHECK (variable_type IN ('env_var', 'file')),
    ADD CONSTRAINT ci_manual_job_variables_job_id_key_key UNIQUE (job_id, key),
    ADD CONSTRAINT ci_manual_job_variables_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_merge_request_pipeline_requests
    ADD CONSTRAINT ci_merge_request_pipeline_requests_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_pipeline_counters
    ADD CONSTRAINT ci_pipeline_counters_pkey PRIMARY KEY (project_id);

ALTER TABLE public.ci_pipeline_schedule_plays
    ADD CONSTRAINT ci_pipeline_schedule_plays_pkey PRIMARY KEY (schedule_id, actor);

ALTER TABLE public.ci_pipeline_schedule_variables
    ADD CONSTRAINT ci_pipeline_schedule_variables_key_check CHECK (key ~ '^[A-Za-z0-9_]{1,255}$'::text),
    ADD CONSTRAINT ci_pipeline_schedule_variables_variable_type_check CHECK (variable_type IN ('env_var', 'file')),
    ADD CONSTRAINT ci_pipeline_schedule_variables_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_pipeline_schedule_variables_schedule_id_key_key UNIQUE (schedule_id, key);

ALTER TABLE public.ci_pipeline_schedules
    ADD CONSTRAINT ci_pipeline_schedules_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_pipeline_triggers
    ADD CONSTRAINT ci_pipeline_triggers_token_digest_check CHECK (octet_length(token_digest) = 32),
    ADD CONSTRAINT ci_pipeline_triggers_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_pipeline_triggers_project_id_id_key UNIQUE (project_id, id),
    ADD CONSTRAINT ci_pipeline_triggers_token_digest_key UNIQUE (token_digest);

ALTER TABLE public.ci_pipeline_variables
    ADD CONSTRAINT ci_pipeline_variables_variable_type_check CHECK (variable_type IN ('env_var', 'file')),
    ADD CONSTRAINT ci_pipeline_variables_pipeline_id_key_key UNIQUE (pipeline_id, key),
    ADD CONSTRAINT ci_pipeline_variables_pkey PRIMARY KEY (id);

ALTER TABLE public.ci_pipelines
    ADD CONSTRAINT ci_history_timestamps CHECK (
        ((history_started_at IS NULL)
        AND (history_finished_at IS NULL))
        OR (imported_history
        AND (history_finished_at IS NOT NULL)
        AND (history_finished_at >= created_at)
        AND ((history_started_at IS NULL)
        OR ((history_started_at >= created_at)
        AND (history_started_at <= history_finished_at))))
    ),
    ADD CONSTRAINT ci_imported_pipeline_is_terminal CHECK (
        (NOT imported_history)
        OR (status IN ('success', 'failed', 'canceled', 'skipped')
        AND ((source IN ('api', 'push', 'schedule')
        AND (child_depth = 0))
        OR ((source = 'parent_pipeline')
        AND (child_depth = 1))))
    ),
    ADD CONSTRAINT ci_pipelines_check CHECK ((schedule_id IS NULL) OR (source = 'schedule')),
    ADD CONSTRAINT ci_pipelines_check1 CHECK (
        ((source = 'parent_pipeline')
        AND ((child_depth >= 1)
        AND (child_depth <= 2)))
        OR ((source <> 'parent_pipeline')
        AND (child_depth = 0))
    ),
    ADD CONSTRAINT ci_pipelines_check2 CHECK ((trigger_id IS NULL) OR (source = 'trigger')),
    ADD CONSTRAINT ci_pipelines_name_check CHECK ((char_length(name) >= 1) AND (char_length(name) <= 255)),
    ADD CONSTRAINT ci_pipelines_push_source_check CHECK (
        CASE
            WHEN ((source = 'push') AND (NOT imported_history)) THEN ((push_receipt IS NOT NULL) AND (checkout_id = push_receipt))
            ELSE (push_receipt IS NULL)
        END
    ),
    ADD CONSTRAINT ci_pipelines_source_check CHECK (
        source IN ('push', 'api', 'web', 'schedule', 'parent_pipeline', 'trigger', 'pipeline', 'merge_request_event', 'external', 'chat')
    ),
    ADD CONSTRAINT ci_pipelines_status_check CHECK (
        status IN ('pending', 'manual', 'scheduled', 'running', 'canceling', 'success', 'skipped', 'failed', 'canceled')
    ),
    ADD CONSTRAINT ci_pipelines_checkout_id_key UNIQUE (checkout_id),
    ADD CONSTRAINT ci_pipelines_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_pipelines_project_id_iid_key UNIQUE (project_id, iid),
    ADD CONSTRAINT ci_pipelines_push_receipt_key UNIQUE (push_receipt);

ALTER TABLE public.ci_project_runners
    ADD CONSTRAINT ci_project_runners_access_level_check CHECK (access_level IN ('not_protected', 'ref_protected')),
    ADD CONSTRAINT ci_project_runners_maximum_timeout_check CHECK (maximum_timeout >= 600),
    ADD CONSTRAINT ci_project_runners_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_project_runners_token_digest_key UNIQUE (token_digest),
    ADD CONSTRAINT ci_project_runners_uuid_key UNIQUE (uuid);

ALTER TABLE public.ci_project_variables
    ADD CONSTRAINT ci_project_variables_check CHECK ((NOT hidden) OR masked),
    ADD CONSTRAINT ci_project_variables_variable_type_check CHECK (variable_type IN ('env_var', 'file')),
    ADD CONSTRAINT ci_project_variables_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_project_variables_project_id_key_environment_scope_key UNIQUE (project_id, key, environment_scope);

ALTER TABLE public.ci_resource_groups
    ADD CONSTRAINT ci_resource_groups_key_check CHECK ((char_length(key) >= 1) AND (char_length(key) <= 255)),
    ADD CONSTRAINT ci_resource_groups_process_mode_check CHECK (
        process_mode IN ('unordered', 'oldest_first', 'newest_first', 'newest_ready_first')
    ),
    ADD CONSTRAINT ci_resource_groups_pkey PRIMARY KEY (id),
    ADD CONSTRAINT ci_resource_groups_project_id_key_key UNIQUE (project_id, key);

ALTER TABLE public.ci_runner_managers
    ADD CONSTRAINT ci_runner_managers_id_key UNIQUE (id),
    ADD CONSTRAINT ci_runner_managers_pkey PRIMARY KEY (runner_id, system_id);

ALTER TABLE public.ci_schedule_owner_checks
    ADD CONSTRAINT ci_schedule_owner_checks_pkey PRIMARY KEY (owner);

ALTER TABLE public.ci_secure_files
    ADD CONSTRAINT ci_secure_files_check CHECK ((source_instance IS NULL) = (source_project IS NULL)),
    ADD CONSTRAINT ci_secure_files_checksum_check CHECK (octet_length(checksum) = 32),
    ADD CONSTRAINT ci_secure_files_ciphertext_check CHECK (
        (octet_length(ciphertext) >= 29) AND (octet_length(ciphertext) <= 5242908)
    ),
    ADD CONSTRAINT ci_secure_files_id_check CHECK (id > 0),
    ADD CONSTRAINT ci_secure_files_name_check CHECK ((octet_length(name) >= 1) AND (octet_length(name) <= 255)),
    ADD CONSTRAINT ci_secure_files_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT ci_secure_files_pkey PRIMARY KEY (project_id, id);

ALTER TABLE public.ci_variable_key_state
    ADD CONSTRAINT ci_variable_key_state_singleton_check CHECK (singleton),
    ADD CONSTRAINT ci_variable_key_state_pkey PRIMARY KEY (singleton);

ALTER TABLE public.collapsed_board_lists
    ADD CONSTRAINT collapsed_board_lists_pkey PRIMARY KEY (username, list_id);

ALTER TABLE public.commit_comments
    ADD CONSTRAINT commit_comments_check CHECK (
        ((path IS NULL)
        AND (line IS NULL)
        AND (line_type IS NULL))
        OR ((path IS NOT NULL)
        AND (line IS NOT NULL)
        AND (line > 0)
        AND (line_type IS NOT NULL)
        AND line_type IN ('old', 'new'))
    ),
    ADD CONSTRAINT commit_comments_commit_sha_check CHECK (commit_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT commit_comments_thread_id_check CHECK (thread_id ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT commit_comments_pkey PRIMARY KEY (id);

ALTER TABLE public.container_registry_cleanups
    ADD CONSTRAINT container_registry_cleanups_pkey PRIMARY KEY (repository_id);

ALTER TABLE public.container_registry_expiration_policies
    ADD CONSTRAINT container_registry_expiration_policies_pkey PRIMARY KEY (project_id);

ALTER TABLE public.container_registry_repositories
    ADD CONSTRAINT container_registry_repositories_pkey PRIMARY KEY (id),
    ADD CONSTRAINT container_registry_repositories_project_id_name_key UNIQUE (project_id, name);

ALTER TABLE public.container_registry_tag_rules
    ADD CONSTRAINT container_registry_tag_rules_minimum_access_level_for_del_check CHECK (
        minimum_access_level_for_delete = ANY (ARRAY[40, 50, 60])
    ),
    ADD CONSTRAINT container_registry_tag_rules_minimum_access_level_for_pus_check CHECK (
        minimum_access_level_for_push = ANY (ARRAY[40, 50, 60])
    ),
    ADD CONSTRAINT container_registry_tag_rules_tag_name_pattern_check CHECK (
        (char_length(tag_name_pattern) >= 1) AND (char_length(tag_name_pattern) <= 100)
    ),
    ADD CONSTRAINT container_registry_tag_rules_pkey PRIMARY KEY (id),
    ADD CONSTRAINT container_registry_tag_rules_project_id_tag_name_pattern_key UNIQUE (project_id, tag_name_pattern);

ALTER TABLE public.custom_emoji
    ADD CONSTRAINT custom_emoji_file_check CHECK (file ~ '^https?://[^[:space:]]+$'::text),
    ADD CONSTRAINT custom_emoji_name_check CHECK (name ~ '^[a-z0-9_-]{1,36}$'::text),
    ADD CONSTRAINT custom_emoji_namespace_id_name_key UNIQUE (namespace_id, name),
    ADD CONSTRAINT custom_emoji_pkey PRIMARY KEY (id);

ALTER TABLE public.delivery_effects
    ADD CONSTRAINT delivery_effects_destination_check CHECK (
        destination IN ('project_hook', 'system_hook', 'mail', 'integration_mail')
    ),
    ADD CONSTRAINT delivery_effects_payload_sha256_check CHECK (octet_length(payload_sha256) = 32),
    ADD CONSTRAINT delivery_effects_state_check CHECK (state IN ('retry', 'delivered', 'failed', 'uncertain')),
    ADD CONSTRAINT delivery_effects_pkey PRIMARY KEY (destination, queue_id, part);

ALTER TABLE public.deploy_tokens
    ADD CONSTRAINT deploy_tokens_check CHECK (num_nonnulls(project_id, namespace_id) = 1),
    ADD CONSTRAINT deploy_tokens_scopes_check CHECK (cardinality(scopes) > 0),
    ADD CONSTRAINT deploy_tokens_digest_key UNIQUE (digest),
    ADD CONSTRAINT deploy_tokens_pkey PRIMARY KEY (id);

ALTER TABLE public.feature_flag_scopes
    ADD CONSTRAINT feature_flag_scopes_pkey PRIMARY KEY (id),
    ADD CONSTRAINT feature_flag_scopes_strategy_id_environment_scope_key UNIQUE (strategy_id, environment_scope);

ALTER TABLE public.feature_flag_strategies
    ADD CONSTRAINT feature_flag_strategies_check CHECK ((name = 'gitlabUserList') = (user_list_id IS NOT NULL)),
    ADD CONSTRAINT feature_flag_strategies_name_check CHECK (
        name IN ('default', 'userWithId', 'gitlabUserList', 'gradualRolloutUserId', 'flexibleRollout')
    ),
    ADD CONSTRAINT feature_flag_strategies_parameters_check CHECK (jsonb_typeof(parameters) = 'object'),
    ADD CONSTRAINT feature_flag_strategies_pkey PRIMARY KEY (id);

ALTER TABLE public.feature_flag_user_list_counters
    ADD CONSTRAINT feature_flag_user_list_counters_last_iid_check CHECK (last_iid > 0),
    ADD CONSTRAINT feature_flag_user_list_counters_pkey PRIMARY KEY (project_id);

ALTER TABLE public.feature_flag_user_lists
    ADD CONSTRAINT feature_flag_user_lists_pkey PRIMARY KEY (id),
    ADD CONSTRAINT feature_flag_user_lists_project_id_id_key UNIQUE (project_id, id),
    ADD CONSTRAINT feature_flag_user_lists_project_id_iid_key UNIQUE (project_id, iid),
    ADD CONSTRAINT feature_flag_user_lists_project_id_name_key UNIQUE (project_id, name);

ALTER TABLE public.forge_cutover
    ADD CONSTRAINT forge_cutover_singleton_check CHECK (singleton),
    ADD CONSTRAINT forge_cutover_checkpoint_key UNIQUE (checkpoint),
    ADD CONSTRAINT forge_cutover_pkey PRIMARY KEY (singleton);

ALTER TABLE public.generic_package_files
    ADD CONSTRAINT generic_package_files_data_check CHECK (octet_length(data) <= 16777216),
    ADD CONSTRAINT generic_package_files_sha1_check CHECK ((sha1 IS NULL) OR (sha1 ~ '^[0-9a-f]{40}$'::text)),
    ADD CONSTRAINT generic_package_files_pkey PRIMARY KEY (id);

ALTER TABLE public.generic_packages
    ADD CONSTRAINT generic_packages_check CHECK ((package_type = 'npm') = (npm_manifest IS NOT NULL)),
    ADD CONSTRAINT generic_packages_check1 CHECK ((status = 'pending_destruction') = (pending_delete_at IS NOT NULL)),
    ADD CONSTRAINT generic_packages_package_type_check CHECK (
        package_type IN ('generic', 'npm', 'maven', 'nuget', 'pypi', 'helm', 'terraform_module', 'composer', 'conan')
    ),
    ADD CONSTRAINT generic_packages_status_check CHECK (
        status IN ('default', 'hidden', 'processing', 'error', 'pending_destruction', 'deprecated')
    ),
    ADD CONSTRAINT generic_packages_pkey PRIMARY KEY (id);

ALTER TABLE public.gitlab_account_imports
    ADD CONSTRAINT gitlab_account_imports_source_user_check CHECK (source_user > 0),
    ADD CONSTRAINT gitlab_account_imports_pkey PRIMARY KEY (source_instance, source_user),
    ADD CONSTRAINT gitlab_account_imports_source_instance_username_key UNIQUE (source_instance, username);

ALTER TABLE public.gitlab_ci_pipeline_imports
    ADD CONSTRAINT gitlab_ci_pipeline_imports_job_ids_check CHECK (jsonb_typeof(job_ids) = 'object'),
    ADD CONSTRAINT gitlab_ci_pipeline_imports_source_digest_check CHECK (octet_length(source_digest) = 32),
    ADD CONSTRAINT gitlab_ci_pipeline_imports_source_id_check CHECK (source_id > 0),
    ADD CONSTRAINT gitlab_ci_pipeline_imports_source_partition_check CHECK (source_partition > 0),
    ADD CONSTRAINT gitlab_ci_pipeline_imports_pipeline_id_key UNIQUE (pipeline_id),
    ADD CONSTRAINT gitlab_ci_pipeline_imports_pkey PRIMARY KEY (source_instance, source_project, source_partition, source_id);

ALTER TABLE public.gitlab_ci_schedule_imports
    ADD CONSTRAINT gitlab_ci_schedule_imports_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_ci_schedule_imports_source_schedule_check CHECK (source_schedule > 0),
    ADD CONSTRAINT gitlab_ci_schedule_imports_pkey PRIMARY KEY (target_project, source_instance, source_project, source_schedule),
    ADD CONSTRAINT gitlab_ci_schedule_imports_schedule_id_key UNIQUE (schedule_id);

ALTER TABLE public.gitlab_ci_variable_imports
    ADD CONSTRAINT gitlab_ci_variable_imports_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_ci_variable_imports_pkey PRIMARY KEY (target_project, variable_key, environment_scope),
    ADD CONSTRAINT gitlab_ci_variable_imports_variable_id_key UNIQUE (variable_id);

ALTER TABLE public.gitlab_deploy_key_grant_imports
    ADD CONSTRAINT gitlab_deploy_key_grant_imports_pkey PRIMARY KEY (source_instance, source_project, source_key);

ALTER TABLE public.gitlab_deploy_key_import_projects
    ADD CONSTRAINT gitlab_deploy_key_import_projects_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_deploy_key_import_projects_pkey PRIMARY KEY (source_instance, source_project),
    ADD CONSTRAINT gitlab_deploy_key_import_projects_target_project_key UNIQUE (target_project);

ALTER TABLE public.gitlab_deploy_key_imports
    ADD CONSTRAINT gitlab_deploy_key_imports_source_key_check CHECK (source_key > 0),
    ADD CONSTRAINT gitlab_deploy_key_imports_source_user_check CHECK (source_user > 0),
    ADD CONSTRAINT gitlab_deploy_key_imports_fingerprint_key UNIQUE (fingerprint),
    ADD CONSTRAINT gitlab_deploy_key_imports_key_id_key UNIQUE (key_id),
    ADD CONSTRAINT gitlab_deploy_key_imports_pkey PRIMARY KEY (source_instance, source_key);

ALTER TABLE public.gitlab_fork_imports
    ADD CONSTRAINT gitlab_fork_imports_check CHECK ((project_id <> parent_id) AND (source_child <> source_parent)),
    ADD CONSTRAINT gitlab_fork_imports_source_child_check CHECK (source_child > 0),
    ADD CONSTRAINT gitlab_fork_imports_source_parent_check CHECK (source_parent > 0),
    ADD CONSTRAINT gitlab_fork_imports_pkey PRIMARY KEY (project_id);

ALTER TABLE public.gitlab_generic_package_file_imports
    ADD CONSTRAINT gitlab_generic_package_file_imports_source_file_check CHECK (source_file > 0),
    ADD CONSTRAINT gitlab_generic_package_file_imports_file_id_key UNIQUE (file_id),
    ADD CONSTRAINT gitlab_generic_package_file_imports_pkey PRIMARY KEY (target_project, source_instance, source_project, source_file);

ALTER TABLE public.gitlab_generic_package_imports
    ADD CONSTRAINT gitlab_generic_package_imports_fingerprint_check CHECK (octet_length(fingerprint) = 32),
    ADD CONSTRAINT gitlab_generic_package_imports_source_package_check CHECK (source_package > 0),
    ADD CONSTRAINT gitlab_generic_package_imports_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_generic_package_imports_package_id_key UNIQUE (package_id),
    ADD CONSTRAINT gitlab_generic_package_imports_pkey PRIMARY KEY (target_project, source_instance, source_project, source_package);

ALTER TABLE public.gitlab_group_imports
    ADD CONSTRAINT gitlab_group_imports_fingerprint_check CHECK (octet_length(fingerprint) = 32),
    ADD CONSTRAINT gitlab_group_imports_source_root_check CHECK (source_root > 0),
    ADD CONSTRAINT gitlab_group_imports_pkey PRIMARY KEY (namespace_id);

ALTER TABLE public.gitlab_group_nodes
    ADD CONSTRAINT gitlab_group_nodes_source_group_check CHECK (source_group > 0),
    ADD CONSTRAINT gitlab_group_nodes_namespace_id_key UNIQUE (namespace_id),
    ADD CONSTRAINT gitlab_group_nodes_pkey PRIMARY KEY (root_namespace_id, source_group);

ALTER TABLE public.gitlab_issue_imports
    ADD CONSTRAINT gitlab_issue_imports_pkey PRIMARY KEY (target_project, source_project, source_issue);

ALTER TABLE public.gitlab_issue_note_imports
    ADD CONSTRAINT gitlab_issue_note_imports_internal_fingerprint_check CHECK (octet_length(internal_fingerprint) = 32),
    ADD CONSTRAINT gitlab_issue_note_imports_pkey PRIMARY KEY (target_project, source_project, source_note);

ALTER TABLE public.gitlab_label_imports
    ADD CONSTRAINT gitlab_label_imports_pkey PRIMARY KEY (target_project, source_project, source_label);

ALTER TABLE public.gitlab_member_imports
    ADD CONSTRAINT gitlab_member_imports_access_level_check CHECK (access_level = ANY (ARRAY[10, 20, 30, 40, 50])),
    ADD CONSTRAINT gitlab_member_imports_check CHECK (num_nonnulls(namespace_id, project_id) = 1),
    ADD CONSTRAINT gitlab_member_imports_check1 CHECK ((project_id IS NOT NULL) OR (source_created_at IS NULL)),
    ADD CONSTRAINT gitlab_member_imports_check2 CHECK ((namespace_id IS NOT NULL) OR (group_source_created_at IS NULL)),
    ADD CONSTRAINT gitlab_member_imports_source_container_check CHECK (source_container > 0),
    ADD CONSTRAINT gitlab_member_imports_source_member_check CHECK (source_member > 0),
    ADD CONSTRAINT gitlab_member_imports_source_user_check CHECK (source_user > 0),
    ADD CONSTRAINT gitlab_member_imports_namespace_id_project_id_source_member_key UNIQUE NULLS NOT DISTINCT (namespace_id, project_id, source_member),
    ADD CONSTRAINT gitlab_member_imports_namespace_id_project_id_username_key UNIQUE NULLS NOT DISTINCT (namespace_id, project_id, username);

ALTER TABLE public.gitlab_milestone_imports
    ADD CONSTRAINT gitlab_milestone_imports_pkey PRIMARY KEY (target_project, source_project, source_milestone);

ALTER TABLE public.gitlab_project_merge_settings
    ADD CONSTRAINT gitlab_project_merge_settings_check CHECK (
        (squash_option IS NOT NULL) OR (require_resolved_discussions IS NOT NULL) OR (merge_method IS NOT NULL)
    ),
    ADD CONSTRAINT gitlab_project_merge_settings_merge_method_check CHECK (merge_method IN ('ff', 'merge', 'rebase_merge')),
    ADD CONSTRAINT gitlab_project_merge_settings_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_project_merge_settings_squash_option_check CHECK (
        squash_option IN ('always', 'never', 'default_on', 'default_off')
    ),
    ADD CONSTRAINT gitlab_project_merge_settings_pkey PRIMARY KEY (project_id);

ALTER TABLE public.gitlab_project_policy_imports
    ADD CONSTRAINT gitlab_project_policy_import_container_registry_access_le_check CHECK (
        container_registry_access_level IN ('disabled', 'private', 'enabled')
    ),
    ADD CONSTRAINT gitlab_project_policy_imports_container_expiration_policy_check CHECK (
        (container_expiration_policy IS NULL)
        OR ((jsonb_typeof(container_expiration_policy) = 'object')
        AND ((container_expiration_policy -> 'enabled') = 'false'::jsonb)
        AND (container_expiration_policy ?& ARRAY['cadence', 'enabled', 'keep_n', 'older_than', 'name_regex', 'name_regex_keep', 'next_run_at'])
        AND ((container_expiration_policy - ARRAY['cadence', 'enabled', 'keep_n', 'older_than', 'name_regex', 'name_regex_keep', 'next_run_at']) = '{}'::jsonb))
    ),
    ADD CONSTRAINT gitlab_project_policy_imports_package_registry_level_check CHECK (
        package_registry_level IN ('disabled', 'private', 'enabled', 'public')
    ),
    ADD CONSTRAINT gitlab_project_policy_imports_pipeline_variable_role_check CHECK (
        pipeline_variable_role IN ('no_one_allowed', 'developer', 'maintainer', 'owner')
    ),
    ADD CONSTRAINT gitlab_project_policy_imports_pkey PRIMARY KEY (target_project);

ALTER TABLE public.gitlab_project_webhook_imports
    ADD CONSTRAINT gitlab_project_webhook_imports_snapshot_sha256_check CHECK (octet_length(snapshot_sha256) = 32),
    ADD CONSTRAINT gitlab_project_webhook_imports_source_id_check CHECK (source_id > 0),
    ADD CONSTRAINT gitlab_project_webhook_imports_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_project_webhook_imports_pkey PRIMARY KEY (source_instance, source_id),
    ADD CONSTRAINT gitlab_project_webhook_imports_target_hook_key UNIQUE (target_hook);

ALTER TABLE public.gitlab_release_imports
    ADD CONSTRAINT gitlab_release_imports_pkey PRIMARY KEY (target_project, source_project, source_tag);

ALTER TABLE public.gitlab_repository_import_projects
    ADD CONSTRAINT gitlab_repository_import_projects_source_id_check CHECK (source_id > 0),
    ADD CONSTRAINT gitlab_repository_import_projects_source_instance_check CHECK (
        source_instance ~ '^[A-Za-z0-9._-]{1,128}$'::text
    ),
    ADD CONSTRAINT gitlab_repository_import_projects_pkey PRIMARY KEY (source_id),
    ADD CONSTRAINT gitlab_repository_import_projects_target_project_key UNIQUE (target_project);

ALTER TABLE public.gitlab_review_approvals
    ADD CONSTRAINT gitlab_review_approvals_source_user_check CHECK (source_user > 0),
    ADD CONSTRAINT gitlab_review_approvals_pkey PRIMARY KEY (review_id, source_user),
    ADD CONSTRAINT gitlab_review_approvals_review_id_username_key UNIQUE (review_id, username);

ALTER TABLE public.gitlab_review_closures
    ADD CONSTRAINT gitlab_review_closures_source_event_check CHECK (source_event > 0),
    ADD CONSTRAINT gitlab_review_closures_event_id_key UNIQUE (event_id),
    ADD CONSTRAINT gitlab_review_closures_pkey PRIMARY KEY (target_project, source_project, source_review),
    ADD CONSTRAINT gitlab_review_closures_target_project_source_project_source_key UNIQUE (target_project, source_project, source_event);

ALTER TABLE public.gitlab_review_external_diffs
    ADD CONSTRAINT gitlab_review_external_diffs_fingerprint_check CHECK (octet_length(fingerprint) = 32),
    ADD CONSTRAINT gitlab_review_external_diffs_sha256_check CHECK (octet_length(sha256) = 32),
    ADD CONSTRAINT gitlab_review_external_diffs_pkey PRIMARY KEY (version_id);

ALTER TABLE public.gitlab_review_history
    ADD CONSTRAINT gitlab_review_history_pkey PRIMARY KEY (review_id);

ALTER TABLE public.gitlab_review_imports
    ADD CONSTRAINT gitlab_review_imports_pkey PRIMARY KEY (target_project, source_project, source_review);

ALTER TABLE public.gitlab_review_note_imports
    ADD CONSTRAINT gitlab_review_note_imports_pkey PRIMARY KEY (target_project, source_project, source_note);

ALTER TABLE public.gitlab_ssh_key_imports
    ADD CONSTRAINT gitlab_ssh_key_imports_source_key_check CHECK (source_key > 0),
    ADD CONSTRAINT gitlab_ssh_key_imports_key_id_key UNIQUE (key_id),
    ADD CONSTRAINT gitlab_ssh_key_imports_pkey PRIMARY KEY (source_instance, source_key);

ALTER TABLE public.gitlab_upload_imports
    ADD CONSTRAINT gitlab_upload_imports_check CHECK ((source_upload_id IS NULL) = (source_metadata_sha256 IS NULL)),
    ADD CONSTRAINT gitlab_upload_imports_sha256_check CHECK (octet_length(sha256) = 32),
    ADD CONSTRAINT gitlab_upload_imports_source_metadata_sha256_check CHECK (octet_length(source_metadata_sha256) = 32),
    ADD CONSTRAINT gitlab_upload_imports_source_upload_id_check CHECK (source_upload_id > 0),
    ADD CONSTRAINT gitlab_upload_imports_pkey PRIMARY KEY (project_id, secret, filename);

ALTER TABLE public.gitlab_wiki_imports
    ADD CONSTRAINT gitlab_wiki_imports_source_level_check CHECK (source_level IN ('enabled', 'private', 'disabled')),
    ADD CONSTRAINT gitlab_wiki_imports_source_project_check CHECK (source_project > 0),
    ADD CONSTRAINT gitlab_wiki_imports_pkey PRIMARY KEY (target_project);

ALTER TABLE public.group_group_links
    ADD CONSTRAINT group_group_links_check CHECK (source_id <> invited_id),
    ADD CONSTRAINT group_group_links_group_access_check CHECK (group_access = ANY (ARRAY[10, 15, 20, 30, 40, 50])),
    ADD CONSTRAINT group_group_links_pkey PRIMARY KEY (id),
    ADD CONSTRAINT group_group_links_source_id_invited_id_key UNIQUE (source_id, invited_id);

ALTER TABLE public.group_members
    ADD CONSTRAINT group_members_access_level_check CHECK (access_level = ANY (ARRAY[10, 15, 20, 30, 40, 50])),
    ADD CONSTRAINT group_members_pkey PRIMARY KEY (namespace_id, username);

ALTER TABLE public.group_milestone_counters
    ADD CONSTRAINT group_milestone_counters_last_iid_check CHECK (last_iid > 0),
    ADD CONSTRAINT group_milestone_counters_pkey PRIMARY KEY (group_id);

ALTER TABLE public.group_transfer_requests
    ADD CONSTRAINT group_transfer_requests_pkey PRIMARY KEY (namespace_id);

ALTER TABLE public.incoming_note_messages
    ADD CONSTRAINT incoming_note_messages_pkey PRIMARY KEY (username, message_digest);

ALTER TABLE public.instance_admin_events
    ADD CONSTRAINT instance_admin_events_action_check CHECK (
        action IN ('created', 'updated', 'blocked_by', 'unblocked_by', 'settings')
    ),
    ADD CONSTRAINT instance_admin_events_pkey PRIMARY KEY (id);

ALTER TABLE public.instance_settings
    ADD CONSTRAINT instance_settings_default_projects_limit_check CHECK (default_projects_limit >= 0),
    ADD CONSTRAINT instance_settings_default_syntax_highlighting_theme_check CHECK (
        (default_syntax_highlighting_theme >= 1)
        AND (default_syntax_highlighting_theme <= 7)
    ),
    ADD CONSTRAINT instance_settings_deletion_adjourned_period_check CHECK (
        (deletion_adjourned_period >= 1) AND (deletion_adjourned_period <= 90)
    ),
    ADD CONSTRAINT instance_settings_minimum_password_length_check CHECK (
        (minimum_password_length >= 8) AND (minimum_password_length <= 128)
    ),
    ADD CONSTRAINT instance_settings_singleton_check CHECK (singleton),
    ADD CONSTRAINT instance_settings_pkey PRIMARY KEY (singleton);

ALTER TABLE public.integration_deliveries
    ADD CONSTRAINT integration_deliveries_event_type_check CHECK (
        event_type IN ('push', 'tag_push', 'pipeline', 'job', 'archive_trace', 'issue', 'confidential_issue', 'merge_request', 'note', 'confidential_note')
    ),
    ADD CONSTRAINT integration_deliveries_pkey PRIMARY KEY (id);

ALTER TABLE public.integration_hook_logs
    ADD CONSTRAINT integration_hook_logs_attempt_check CHECK ((attempt >= 1) AND (attempt <= 3)),
    ADD CONSTRAINT integration_hook_logs_pkey PRIMARY KEY (id);

ALTER TABLE public.integrations
    ADD CONSTRAINT integrations_check CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT integrations_check1 CHECK ((properties IS NOT NULL) = (active AND (NOT inherited))),
    ADD CONSTRAINT integrations_events_check CHECK (jsonb_typeof(events) = 'object'),
    ADD CONSTRAINT integrations_group_id_slug_key UNIQUE (group_id, slug),
    ADD CONSTRAINT integrations_pkey PRIMARY KEY (id),
    ADD CONSTRAINT integrations_project_id_slug_key UNIQUE (project_id, slug);

ALTER TABLE public.issue_assignees
    ADD CONSTRAINT issue_assignees_check CHECK (num_nonnulls(member_name, owner_name) = 1),
    ADD CONSTRAINT issue_assignees_pkey PRIMARY KEY (project_id, issue_iid);

ALTER TABLE public.issue_awards
    ADD CONSTRAINT issue_awards_issue_id_username_name_key UNIQUE (issue_id, username, name),
    ADD CONSTRAINT issue_awards_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_counters
    ADD CONSTRAINT issue_counters_last_iid_check CHECK (last_iid > 0),
    ADD CONSTRAINT issue_counters_pkey PRIMARY KEY (project_id);

ALTER TABLE public.issue_design_actions
    ADD CONSTRAINT issue_design_actions_check CHECK (
        ((event = 'deletion') = (oid IS NULL)) AND ((oid IS NULL) = (content IS NULL))
    ),
    ADD CONSTRAINT issue_design_actions_event_check CHECK (event IN ('creation', 'modification', 'deletion')),
    ADD CONSTRAINT issue_design_actions_oid_check CHECK (oid ~ '^[0-9a-f]{64}$'::text),
    ADD CONSTRAINT issue_design_actions_pkey PRIMARY KEY (design_id, version_id);

ALTER TABLE public.issue_design_discussions
    ADD CONSTRAINT design_original_coordinates CHECK (
        (num_nonnulls(original_x, original_y, original_width, original_height) = 0)
        OR ((num_nonnulls(original_x, original_y, original_width, original_height) = 4)
        AND (original_width > 0)
        AND (original_height > 0)
        AND ((original_x >= 0)
        AND (original_x <= original_width))
        AND ((original_y >= 0)
        AND (original_y <= original_height)))
    ),
    ADD CONSTRAINT issue_design_discussions_check CHECK (x BETWEEN 0 AND width AND y BETWEEN 0 AND height),
    ADD CONSTRAINT issue_design_discussions_check1 CHECK ((resolved_by IS NULL) = (resolved_at IS NULL)),
    ADD CONSTRAINT issue_design_discussions_height_check CHECK (height > 0),
    ADD CONSTRAINT issue_design_discussions_source_thread_check CHECK (source_thread ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT issue_design_discussions_width_check CHECK (width > 0),
    ADD CONSTRAINT issue_design_discussions_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_design_notes
    ADD CONSTRAINT design_note_editor CHECK ((editor IS NULL) = (last_edited_at IS NULL)),
    ADD CONSTRAINT issue_design_notes_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_design_versions
    ADD CONSTRAINT issue_design_versions_parent_sha_check CHECK (parent_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT issue_design_versions_sha_check CHECK (sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT issue_design_versions_issue_id_id_key UNIQUE (issue_id, id),
    ADD CONSTRAINT issue_design_versions_issue_id_sha_key UNIQUE (issue_id, sha),
    ADD CONSTRAINT issue_design_versions_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_designs
    ADD CONSTRAINT issue_designs_iid_check CHECK (iid > 0),
    ADD CONSTRAINT issue_designs_issue_id_filename_key UNIQUE (issue_id, filename),
    ADD CONSTRAINT issue_designs_issue_id_id_key UNIQUE (issue_id, id),
    ADD CONSTRAINT issue_designs_issue_id_iid_key UNIQUE (issue_id, iid),
    ADD CONSTRAINT issue_designs_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_edit_events
    ADD CONSTRAINT issue_edit_events_check CHECK (
        ((old_title IS NULL)
        AND (new_title IS NULL))
        OR ((old_title IS NOT NULL)
        AND (new_title IS NOT NULL)
        AND (old_title <> new_title))
    ),
    ADD CONSTRAINT issue_edit_events_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_email_participants
    ADD CONSTRAINT issue_email_participants_email_check CHECK ((length(email) >= 3) AND (length(email) <= 254)),
    ADD CONSTRAINT issue_email_participants_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_labels
    ADD CONSTRAINT issue_labels_pkey PRIMARY KEY (project_id, issue_iid, label_id);

ALTER TABLE public.issue_links
    ADD CONSTRAINT issue_links_check CHECK (source_id <> target_id),
    ADD CONSTRAINT issue_links_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_note_awards
    ADD CONSTRAINT issue_note_awards_note_id_username_name_key UNIQUE (note_id, username, name),
    ADD CONSTRAINT issue_note_awards_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_notes
    ADD CONSTRAINT issue_notes_check CHECK ((resolved_by IS NULL) = (resolved_at IS NULL)),
    ADD CONSTRAINT issue_notes_check1 CHECK ((resolved_at IS NULL) OR (thread_id IS NOT NULL)),
    ADD CONSTRAINT issue_notes_check2 CHECK (
        (imported_discussion_id ~ '^[0-9a-f]{40}$'::text) AND ((thread_id IS NULL) OR (thread_id = imported_discussion_id))
    ),
    ADD CONSTRAINT issue_notes_thread_id_check CHECK (thread_id ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT issue_notes_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_review_mentions
    ADD CONSTRAINT issue_review_mentions_issue_id_review_id_key UNIQUE (issue_id, review_id),
    ADD CONSTRAINT issue_review_mentions_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_state_events
    ADD CONSTRAINT issue_state_events_check CHECK (
        (source_commit IS NULL)
        OR ((gitlab_source_id IS NOT NULL)
        AND (state = 'closed')
        AND (source_commit ~ '^[0-9a-f]{40}$'::text))
    ),
    ADD CONSTRAINT issue_state_events_gitlab_source_id_check CHECK (gitlab_source_id > 0),
    ADD CONSTRAINT issue_state_events_state_check CHECK (state IN ('closed', 'reopened')),
    ADD CONSTRAINT issue_state_events_pkey PRIMARY KEY (id);

ALTER TABLE public.issue_zoom_meetings
    ADD CONSTRAINT issue_zoom_meetings_url_check CHECK ((length(url) >= 1) AND (length(url) <= 255)),
    ADD CONSTRAINT issue_zoom_meetings_pkey PRIMARY KEY (issue_id);

ALTER TABLE public.issues
    ADD CONSTRAINT issue_description_null_check CHECK ((NOT description_is_null) OR (description = ''::text)),
    ADD CONSTRAINT issues_check CHECK (is_closed OR ((closed_at IS NULL) AND (closed_by IS NULL))),
    ADD CONSTRAINT issues_check1 CHECK (start_date <= due_date),
    ADD CONSTRAINT issues_issue_type_check CHECK (issue_type IN ('issue', 'task', 'incident')),
    ADD CONSTRAINT issues_time_estimate_check CHECK (time_estimate >= 0),
    ADD CONSTRAINT issues_pkey PRIMARY KEY (id),
    ADD CONSTRAINT issues_project_id_iid_key UNIQUE (project_id, iid);

ALTER TABLE public.label_subscriptions
    ADD CONSTRAINT label_subscriptions_label_id_username_project_id_key UNIQUE NULLS NOT DISTINCT (label_id, username, project_id);

ALTER TABLE public.mattermost_command_accounts
    ADD CONSTRAINT mattermost_command_accounts_check CHECK (
        ((username IS NULL)
        AND (challenge_digest IS NOT NULL)
        AND (octet_length(challenge_digest) = 32)
        AND (expires_at IS NOT NULL))
        OR ((username IS NOT NULL)
        AND (challenge_digest IS NULL)
        AND (expires_at IS NULL))
    ),
    ADD CONSTRAINT mattermost_command_accounts_check1 CHECK ((NOT can_execute) OR (username IS NOT NULL)),
    ADD CONSTRAINT mattermost_command_accounts_challenge_digest_key UNIQUE (challenge_digest),
    ADD CONSTRAINT mattermost_command_accounts_pkey PRIMARY KEY (id),
    ADD CONSTRAINT mattermost_command_accounts_project_id_team_id_chat_id_key UNIQUE (project_id, team_id, chat_id);

ALTER TABLE public.members
    ADD CONSTRAINT members_role_check CHECK (role IN ('guest', 'planner', 'reader', 'writer', 'maintainer')),
    ADD CONSTRAINT members_pkey PRIMARY KEY (project_id, username);

ALTER TABLE public.membership_invitations
    ADD CONSTRAINT membership_invitations_access_level_check CHECK (access_level = ANY (ARRAY[10, 15, 20, 30, 40, 50])),
    ADD CONSTRAINT membership_invitations_check CHECK ((group_id IS NULL) <> (project_id IS NULL)),
    ADD CONSTRAINT membership_invitations_check1 CHECK ((project_id IS NULL) OR (access_level < 50)),
    ADD CONSTRAINT membership_invitations_group_id_project_id_invite_email_key UNIQUE NULLS NOT DISTINCT (group_id, project_id, invite_email),
    ADD CONSTRAINT membership_invitations_pkey PRIMARY KEY (id),
    ADD CONSTRAINT membership_invitations_token_digest_key UNIQUE (token_digest);

ALTER TABLE public.membership_requests
    ADD CONSTRAINT membership_requests_check CHECK (num_nonnulls(group_id, project_id) = 1),
    ADD CONSTRAINT membership_requests_group_id_user_id_key UNIQUE (group_id, user_id),
    ADD CONSTRAINT membership_requests_pkey PRIMARY KEY (id),
    ADD CONSTRAINT membership_requests_project_id_user_id_key UNIQUE (project_id, user_id);

ALTER TABLE public.merge_closing_links
    ADD CONSTRAINT merge_closing_links_pkey PRIMARY KEY (review_id, issue_id);

ALTER TABLE public.merge_issue_jobs
    ADD CONSTRAINT merge_issue_jobs_pkey PRIMARY KEY (id);

ALTER TABLE public.merge_issue_targets
    ADD CONSTRAINT merge_issue_targets_pkey PRIMARY KEY (job_id, issue_id);

ALTER TABLE public.migration_checkpoints
    ADD CONSTRAINT migration_checkpoints_input_sha256_check CHECK (input_sha256 ~ '^[0-9a-f]{64}$'::text),
    ADD CONSTRAINT migration_checkpoints_result_sha256_check CHECK (result_sha256 ~ '^[0-9a-f]{64}$'::text),
    ADD CONSTRAINT migration_checkpoints_pkey PRIMARY KEY (source_instance, object, stage);

ALTER TABLE public.migration_runs
    ADD CONSTRAINT migration_runs_build_sha256_check CHECK (build_sha256 ~ '^[0-9a-f]{64}$'::text),
    ADD CONSTRAINT migration_runs_manifest_sha256_check CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'::text),
    ADD CONSTRAINT migration_runs_pkey PRIMARY KEY (source_instance);

ALTER TABLE public.milestone_counters
    ADD CONSTRAINT milestone_counters_last_iid_check CHECK (last_iid > 0),
    ADD CONSTRAINT milestone_counters_pkey PRIMARY KEY (project_id);

ALTER TABLE public.namespace_package_settings
    ADD CONSTRAINT namespace_package_settings_check CHECK (num_nonnulls(namespace_id, project_id) = 1),
    ADD CONSTRAINT namespace_package_settings_check1 CHECK (
        (NOT lock_npm_package_requests_forwarding) OR (npm_package_requests_forwarding IS NOT NULL)
    ),
    ADD CONSTRAINT namespace_package_settings_check2 CHECK (
        (NOT lock_pypi_package_requests_forwarding) OR (pypi_package_requests_forwarding IS NOT NULL)
    ),
    ADD CONSTRAINT namespace_package_settings_namespace_id_project_id_key UNIQUE NULLS NOT DISTINCT (namespace_id, project_id);

ALTER TABLE public.namespace_routes
    ADD CONSTRAINT namespace_routes_check CHECK (num_nonnulls(namespace_id, project_id) = 1),
    ADD CONSTRAINT namespace_routes_namespace_id_key UNIQUE (namespace_id),
    ADD CONSTRAINT namespace_routes_pkey PRIMARY KEY (full_path),
    ADD CONSTRAINT namespace_routes_project_id_key UNIQUE (project_id);

ALTER TABLE public.namespaces
    ADD CONSTRAINT namespaces_check CHECK ((kind = 'user') = (personal_owner IS NOT NULL)),
    ADD CONSTRAINT namespaces_check1 CHECK ((kind <> 'user') OR ((parent_id IS NULL) AND (path = personal_owner))),
    ADD CONSTRAINT namespaces_check2 CHECK (
        num_nonnulls(deletion_marked_at, deletion_original_path, deletion_original_name) = ANY (ARRAY[0, 3])
    ),
    ADD CONSTRAINT namespaces_check3 CHECK ((deletion_marked_at IS NOT NULL) OR (NOT purge_requested)),
    ADD CONSTRAINT namespaces_default_branch_name_check CHECK (char_length(default_branch_name) <= 255),
    ADD CONSTRAINT namespaces_kind_check CHECK (kind IN ('user', 'group')),
    ADD CONSTRAINT namespaces_path_check CHECK (
        ((kind = 'user')
        AND (path ~ '^[a-z][a-z0-9_-]{0,63}$'::text))
        OR ((kind = 'group')
        AND (path ~ '^[a-z0-9_][a-z0-9_.-]{0,63}$'::text)
        AND (path !~ '(\.|\.git|\.atom)$'::text)
        AND ((parent_id IS NOT NULL)
        OR (path !~ '^[0-9]+$'::text)))
    ),
    ADD CONSTRAINT namespaces_project_creation_level_check CHECK (
        project_creation_level IN ('noone', 'owner', 'maintainer', 'developer')
    ),
    ADD CONSTRAINT namespaces_shared_runners_policy CHECK (
        NOT (shared_runners_enabled AND allow_descendants_override_disabled_shared_runners)
    ),
    ADD CONSTRAINT namespaces_subgroup_creation_level_check CHECK (subgroup_creation_level IN ('owner', 'maintainer')),
    ADD CONSTRAINT namespaces_traversal_ids_check CHECK (
        (cardinality(traversal_ids) >= 1) AND (cardinality(traversal_ids) <= 20)
    ),
    ADD CONSTRAINT namespaces_two_factor_grace_period_check CHECK (two_factor_grace_period >= 0),
    ADD CONSTRAINT namespaces_visibility_check CHECK (visibility IN ('private', 'internal', 'public')),
    ADD CONSTRAINT namespaces_full_path_key UNIQUE (full_path),
    ADD CONSTRAINT namespaces_personal_owner_key UNIQUE (personal_owner),
    ADD CONSTRAINT namespaces_pkey PRIMARY KEY (id);

ALTER TABLE public.navigation_namespace_visits
    ADD CONSTRAINT navigation_namespace_visits_check CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT navigation_namespace_visits_username_project_id_group_id_vi_key UNIQUE NULLS NOT DISTINCT (username, project_id, group_id, visited_at);

ALTER TABLE public.navigation_pins
    ADD CONSTRAINT navigation_pins_panel_check CHECK (panel IN ('group', 'project', 'organization')),
    ADD CONSTRAINT navigation_pins_pkey PRIMARY KEY (username, panel);

ALTER TABLE public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_check CHECK (num_nonnulls(issue_iid, review_iid) = 1),
    ADD CONSTRAINT notification_deliveries_pkey PRIMARY KEY (id),
    ADD CONSTRAINT notification_deliveries_project_id_issue_iid_review_iid_iss_key UNIQUE NULLS NOT DISTINCT (project_id, issue_iid, review_iid, issue_note_id, review_note_id, event, revision, username),
    ADD CONSTRAINT notification_deliveries_reply_digest_key UNIQUE (reply_digest),
    ADD CONSTRAINT notification_deliveries_unsubscribe_digest_key UNIQUE (unsubscribe_digest);

ALTER TABLE public.npm_package_tags
    ADD CONSTRAINT npm_package_tags_id_key UNIQUE (id),
    ADD CONSTRAINT npm_package_tags_pkey PRIMARY KEY (project_id, package_name, tag);

ALTER TABLE public.oauth_applications
    ADD CONSTRAINT oauth_applications_redirect_uris_check CHECK (cardinality(redirect_uris) > 0),
    ADD CONSTRAINT oauth_applications_scopes_check CHECK (cardinality(scopes) > 0),
    ADD CONSTRAINT oauth_applications_client_id_key UNIQUE (client_id),
    ADD CONSTRAINT oauth_applications_pkey PRIMARY KEY (id),
    ADD CONSTRAINT oauth_applications_secret_digest_key UNIQUE (secret_digest);

ALTER TABLE public.oauth_authorization_codes
    ADD CONSTRAINT oauth_authorization_codes_pkey PRIMARY KEY (digest);

ALTER TABLE public.oauth_grants
    ADD CONSTRAINT oauth_grants_pkey PRIMARY KEY (digest),
    ADD CONSTRAINT oauth_grants_refresh_digest_key UNIQUE (refresh_digest);

ALTER TABLE public.package_protection_rules
    ADD CONSTRAINT package_protection_rules_check CHECK (
        (minimum_access_level_for_push IS NOT NULL) OR (minimum_access_level_for_delete IS NOT NULL)
    ),
    ADD CONSTRAINT package_protection_rules_minimum_access_level_for_delete_check CHECK (
        minimum_access_level_for_delete = ANY (ARRAY[50, 60])
    ),
    ADD CONSTRAINT package_protection_rules_minimum_access_level_for_push_check CHECK (
        minimum_access_level_for_push = ANY (ARRAY[40, 50, 60])
    ),
    ADD CONSTRAINT package_protection_rules_package_name_pattern_check CHECK (
        (char_length(package_name_pattern) >= 1) AND (char_length(package_name_pattern) <= 255)
    ),
    ADD CONSTRAINT package_protection_rules_package_type_check CHECK (
        package_type IN ('cargo', 'conan', 'generic', 'helm', 'maven', 'npm', 'nuget', 'pypi', 'rubygems', 'terraform_module')
    ),
    ADD CONSTRAINT package_protection_rules_pkey PRIMARY KEY (id),
    ADD CONSTRAINT package_protection_rules_project_id_package_type_package_na_key UNIQUE (project_id, package_type, package_name_pattern);

ALTER TABLE public.pages_deployments
    ADD CONSTRAINT pages_deployments_check CHECK ((status = 'stopped') = (delete_at IS NOT NULL)),
    ADD CONSTRAINT pages_deployments_status_check CHECK (status IN ('pending', 'active', 'stopped', 'failed')),
    ADD CONSTRAINT pages_deployments_job_id_key UNIQUE (job_id),
    ADD CONSTRAINT pages_deployments_pkey PRIMARY KEY (id);

ALTER TABLE public.pages_files
    ADD CONSTRAINT pages_files_pkey PRIMARY KEY (deployment_id, path);

ALTER TABLE public.pages_sessions
    ADD CONSTRAINT pages_sessions_pkey PRIMARY KEY (digest);

ALTER TABLE public.pending_repository_removals
    ADD CONSTRAINT pending_repository_removals_pkey PRIMARY KEY (project_id);

ALTER TABLE public.personal_access_tokens
    ADD CONSTRAINT personal_access_tokens_digest_check CHECK (octet_length(digest) = 32),
    ADD CONSTRAINT personal_access_tokens_name_check CHECK ((length(name) >= 1) AND (length(name) <= 255)),
    ADD CONSTRAINT personal_access_tokens_scopes_check CHECK (
        ((granular_scopes IS NULL)
        AND (cardinality(scopes) > 0)
        AND (scopes <@ ARRAY['api', 'read_api', 'read_repository', 'write_repository', 'read_registry', 'write_registry', 'self_rotate']))
        OR ((granular_scopes IS NOT NULL)
        AND (scopes = '{}'::text[])
        AND (jsonb_typeof(granular_scopes) = 'array')
        AND (granular_scopes <> '[]'::jsonb))
    ),
    ADD CONSTRAINT personal_access_tokens_digest_key UNIQUE (digest),
    ADD CONSTRAINT personal_access_tokens_pkey PRIMARY KEY (id);

ALTER TABLE public.personal_todos
    ADD CONSTRAINT personal_todos_check CHECK (num_nonnulls(issue_iid, review_iid) = 1),
    ADD CONSTRAINT todo_note_kind CHECK (
        ((issue_note_id IS NULL) OR (issue_iid IS NOT NULL)) AND ((review_note_id IS NULL) OR (review_iid IS NOT NULL))
    ),
    ADD CONSTRAINT personal_todos_pkey PRIMARY KEY (id);

ALTER TABLE public.pipeline_webhook_deliveries
    ADD CONSTRAINT pipeline_webhook_deliveries_event_type_check CHECK (
        event_type IN ('pipeline', 'job', 'deployment', 'issue', 'confidential_issue', 'push', 'tag_push', 'merge_request', 'note', 'confidential_note', 'release')
    ),
    ADD CONSTRAINT pipeline_webhook_deliveries_hook_id_event_id_key UNIQUE (hook_id, event_id),
    ADD CONSTRAINT pipeline_webhook_deliveries_pkey PRIMARY KEY (id);

ALTER TABLE public.project_avatars
    ADD CONSTRAINT project_avatars_content_check CHECK ((octet_length(content) >= 1) AND (octet_length(content) <= 204800)),
    ADD CONSTRAINT project_avatars_content_type_check CHECK (
        content_type IN ('image/png', 'image/jpeg', 'image/gif', 'image/bmp', 'image/tiff', 'image/vnd.microsoft.icon', 'image/webp')
    ),
    ADD CONSTRAINT project_avatars_pkey PRIMARY KEY (project_id);

ALTER TABLE public.project_board_lists
    ADD CONSTRAINT project_board_lists_check CHECK (
        (kind = 'label') = ((label_id IS NOT NULL) AND ("position" IS NOT NULL))
    ),
    ADD CONSTRAINT project_board_lists_check1 CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT project_board_lists_kind_check CHECK (kind IN ('label', 'backlog', 'closed')),
    ADD CONSTRAINT project_board_lists_position_check CHECK ("position" >= 0),
    ADD CONSTRAINT project_board_lists_board_id_label_id_key UNIQUE (board_id, label_id),
    ADD CONSTRAINT project_board_lists_board_id_position_key UNIQUE (board_id, "position") DEFERRABLE,
    ADD CONSTRAINT project_board_lists_pkey PRIMARY KEY (id);

ALTER TABLE public.project_boards
    ADD CONSTRAINT project_boards_check CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT project_boards_name_check CHECK ((char_length(name) >= 1) AND (char_length(name) <= 255)),
    ADD CONSTRAINT project_boards_group_id_id_key UNIQUE (group_id, id),
    ADD CONSTRAINT project_boards_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_boards_project_id_id_key UNIQUE (project_id, id);

ALTER TABLE public.project_daily_fetches
    ADD CONSTRAINT project_daily_fetches_fetches_check CHECK (fetches > 0),
    ADD CONSTRAINT project_daily_fetches_pkey PRIMARY KEY (project_id, day);

ALTER TABLE public.project_deploy_keys
    ADD CONSTRAINT project_deploy_keys_pkey PRIMARY KEY (project_id, key_id);

ALTER TABLE public.project_design_bundles
    ADD CONSTRAINT project_design_bundles_versions_check CHECK (versions > 0),
    ADD CONSTRAINT project_design_bundles_pkey PRIMARY KEY (project_id);

ALTER TABLE public.project_exports
    ADD CONSTRAINT project_exports_check CHECK ((state = 'finished') = (archive IS NOT NULL)),
    ADD CONSTRAINT project_exports_check1 CHECK (state IN ('finished', 'failed') = (completed_at IS NOT NULL)),
    ADD CONSTRAINT project_exports_state_check CHECK (state IN ('queued', 'started', 'failed', 'finished')),
    ADD CONSTRAINT project_exports_pkey PRIMARY KEY (project_id, actor);

ALTER TABLE public.project_feature_flags
    ADD CONSTRAINT project_feature_flags_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_feature_flags_project_id_id_key UNIQUE (project_id, id),
    ADD CONSTRAINT project_feature_flags_project_id_name_key UNIQUE (project_id, name);

ALTER TABLE public.project_forks
    ADD CONSTRAINT project_forks_check CHECK (project_id <> parent_id),
    ADD CONSTRAINT project_forks_pkey PRIMARY KEY (project_id);

ALTER TABLE public.project_group_links
    ADD CONSTRAINT project_group_links_group_access_check CHECK (group_access = ANY (ARRAY[10, 15, 20, 30, 40, 50])),
    ADD CONSTRAINT project_group_links_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_group_links_project_id_group_id_key UNIQUE (project_id, group_id);

ALTER TABLE public.project_labels
    ADD CONSTRAINT project_labels_check CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT project_labels_color_check CHECK (color ~ '^#[0-9a-fA-F]{6}$'::text),
    ADD CONSTRAINT project_labels_group_id_name_key UNIQUE (group_id, name),
    ADD CONSTRAINT project_labels_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_labels_project_id_id_key UNIQUE (project_id, id),
    ADD CONSTRAINT project_labels_project_id_name_key UNIQUE (project_id, name);

ALTER TABLE public.project_milestones
    ADD CONSTRAINT project_milestones_check CHECK ((start_date IS NULL) OR (due_date IS NULL) OR (start_date <= due_date)),
    ADD CONSTRAINT project_milestones_check1 CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT project_milestones_state_check CHECK (state IN ('active', 'closed')),
    ADD CONSTRAINT project_milestones_group_id_iid_key UNIQUE (group_id, iid),
    ADD CONSTRAINT project_milestones_group_id_title_key UNIQUE (group_id, title),
    ADD CONSTRAINT project_milestones_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_milestones_project_id_id_key UNIQUE (project_id, id),
    ADD CONSTRAINT project_milestones_project_id_iid_key UNIQUE (project_id, iid),
    ADD CONSTRAINT project_milestones_project_id_title_key UNIQUE (project_id, title);

ALTER TABLE public.project_redirects
    ADD CONSTRAINT project_redirects_pkey PRIMARY KEY (full_path);

ALTER TABLE public.project_releases
    ADD CONSTRAINT project_releases_commit_sha_check CHECK (commit_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT project_releases_api_id_key UNIQUE (api_id),
    ADD CONSTRAINT project_releases_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_releases_project_id_id_key UNIQUE (project_id, id),
    ADD CONSTRAINT project_releases_project_id_tag_name_key UNIQUE (project_id, tag_name);

ALTER TABLE public.project_repository_health
    ADD CONSTRAINT project_repository_health_generated_at_check CHECK (
        (cardinality(generated_at) >= 1) AND (cardinality(generated_at) <= 5)
    ),
    ADD CONSTRAINT project_repository_health_pkey PRIMARY KEY (project_id);

ALTER TABLE public.project_repository_tasks
    ADD CONSTRAINT project_repository_tasks_kind_check CHECK (kind IN ('eager', 'measure')),
    ADD CONSTRAINT project_repository_tasks_pkey PRIMARY KEY (project_id, kind);

ALTER TABLE public.project_repository_usage
    ADD CONSTRAINT project_repository_usage_pkey PRIMARY KEY (project_id);

ALTER TABLE public.project_stars
    ADD CONSTRAINT project_stars_pkey PRIMARY KEY (project_id, username);

ALTER TABLE public.project_topic_ids
    ADD CONSTRAINT project_topic_ids_name_key UNIQUE (name),
    ADD CONSTRAINT project_topic_ids_pkey PRIMARY KEY (id);

ALTER TABLE public.project_upload_chunks
    ADD CONSTRAINT project_upload_chunks_chunk_no_check CHECK (chunk_no >= 0),
    ADD CONSTRAINT project_upload_chunks_contents_check CHECK (
        (octet_length(contents) >= 1) AND (octet_length(contents) <= 262144)
    ),
    ADD CONSTRAINT project_upload_chunks_pkey PRIMARY KEY (upload_id, chunk_no);

ALTER TABLE public.project_uploads
    ADD CONSTRAINT project_uploads_scope CHECK (
        (num_nonnulls(project_id, group_id) = 1) AND ((group_id IS NULL) OR (internal_issue_id IS NULL))
    ),
    ADD CONSTRAINT project_uploads_secret_check CHECK (secret ~ '^[0-9a-f]{32}$'::text),
    ADD CONSTRAINT project_uploads_sha256_check CHECK (octet_length(sha256) = 32),
    ADD CONSTRAINT project_uploads_size_check CHECK ((size >= 0) AND (size <= 104857600)),
    ADD CONSTRAINT project_uploads_group_id_secret_filename_key UNIQUE (group_id, secret, filename),
    ADD CONSTRAINT project_uploads_pkey PRIMARY KEY (id),
    ADD CONSTRAINT project_uploads_project_id_secret_filename_key UNIQUE (project_id, secret, filename);

ALTER TABLE public.project_webhook_events
    ADD CONSTRAINT project_webhook_events_pkey PRIMARY KEY (id);

ALTER TABLE public.project_webhook_resend_limits
    ADD CONSTRAINT project_webhook_resend_limits_attempts_check CHECK ((attempts >= 1) AND (attempts <= 5)),
    ADD CONSTRAINT project_webhook_resend_limits_pkey PRIMARY KEY (project_id, actor);

ALTER TABLE public.project_webhooks
    ADD CONSTRAINT project_webhooks_branch_filter_strategy_check CHECK (
        branch_filter_strategy IN ('wildcard', 'regex', 'all_branches')
    ),
    ADD CONSTRAINT project_webhooks_pkey PRIMARY KEY (id);

ALTER TABLE public.projects
    ADD CONSTRAINT consistent_deletion_marker CHECK ((deletion_marked_at IS NULL) = (original_slug IS NULL)),
    ADD CONSTRAINT project_ci_visibility_pair CHECK (
        ((public_jobs IS NULL)
        AND (builds_access_level IS NULL))
        OR ((public_jobs IS NOT NULL)
        AND (builds_access_level IS NOT NULL)
        AND builds_access_level IN ('disabled', 'private', 'enabled'))
    ),
    ADD CONSTRAINT project_description_null_check CHECK ((NOT description_is_null) OR (description = ''::text)),
    ADD CONSTRAINT projects_build_timeout_check CHECK ((build_timeout >= 600) AND (build_timeout < 2629746)),
    ADD CONSTRAINT projects_check CHECK ((deletion_marked_at IS NOT NULL) OR (NOT purge_requested)),
    ADD CONSTRAINT projects_container_registry_access_level_check CHECK (
        container_registry_access_level IN ('disabled', 'private', 'enabled')
    ),
    ADD CONSTRAINT projects_feature_flags_minimum_role_check CHECK (
        feature_flags_minimum_role IN ('developer', 'maintainer', 'owner', 'no_one_allowed')
    ),
    ADD CONSTRAINT projects_issues_access_level_check CHECK (issues_access_level IN ('disabled', 'private', 'enabled')),
    ADD CONSTRAINT projects_jobs_cache_index_check CHECK (jobs_cache_index > 0),
    ADD CONSTRAINT projects_merge_method_check CHECK (merge_method IN ('ff', 'merge', 'rebase_merge')),
    ADD CONSTRAINT projects_merge_requests_access_level_check CHECK (
        merge_requests_access_level IN ('enabled', 'private', 'disabled')
    ),
    ADD CONSTRAINT projects_package_registry_level_check CHECK (
        package_registry_level IN ('disabled', 'private', 'enabled', 'public')
    ),
    ADD CONSTRAINT projects_pages_access_level_check CHECK (
        pages_access_level IN ('disabled', 'private', 'enabled', 'public')
    ),
    ADD CONSTRAINT projects_pipeline_variable_role_check CHECK (
        pipeline_variable_role IN ('no_one_allowed', 'developer', 'maintainer', 'owner')
    ),
    ADD CONSTRAINT projects_releases_access_level_check CHECK (releases_access_level IN ('disabled', 'private', 'enabled')),
    ADD CONSTRAINT projects_repository_access_level_check CHECK (
        repository_access_level IN ('enabled', 'private', 'disabled')
    ),
    ADD CONSTRAINT projects_snippets_access_level_check CHECK (snippets_access_level IN ('disabled', 'private', 'enabled')),
    ADD CONSTRAINT projects_squash_option_check CHECK (squash_option IN ('never', 'always', 'default_on', 'default_off')),
    ADD CONSTRAINT projects_visibility_check CHECK (visibility IN ('private', 'internal', 'public')),
    ADD CONSTRAINT projects_wiki_access_level_check CHECK (wiki_access_level IN ('enabled', 'private', 'disabled')),
    ADD CONSTRAINT projects_storage_id_key UNIQUE (storage_id),
    ADD CONSTRAINT projects_id_owner_key UNIQUE (storage_id, owner),
    ADD CONSTRAINT projects_owner_name_key UNIQUE (owner, path),
    ADD CONSTRAINT projects_pages_suffix_key UNIQUE (pages_suffix),
    ADD CONSTRAINT projects_pkey PRIMARY KEY (id);

ALTER TABLE public.push_events
    ADD CONSTRAINT push_events_pkey PRIMARY KEY (id),
    ADD CONSTRAINT push_events_receipt_key UNIQUE (receipt);

ALTER TABLE public.recently_viewed_items
    ADD CONSTRAINT recently_viewed_items_kind_check CHECK (kind IN ('issue', 'review', 'wiki')),
    ADD CONSTRAINT recently_viewed_items_pkey PRIMARY KEY (username, kind, project_id, target_number);

ALTER TABLE public.release_links
    ADD CONSTRAINT release_links_link_type_check CHECK (link_type IN ('other', 'runbook', 'image', 'package')),
    ADD CONSTRAINT release_links_pkey PRIMARY KEY (id),
    ADD CONSTRAINT release_links_release_id_filepath_key UNIQUE (release_id, filepath),
    ADD CONSTRAINT release_links_release_id_name_key UNIQUE (release_id, name),
    ADD CONSTRAINT release_links_release_id_url_key UNIQUE (release_id, url);

ALTER TABLE public.release_milestones
    ADD CONSTRAINT release_milestones_pkey PRIMARY KEY (release_id, milestone_id);

ALTER TABLE public.release_pin_journal
    ADD CONSTRAINT release_pin_journal_pkey PRIMARY KEY (release_id);

ALTER TABLE public.resource_events
    ADD CONSTRAINT resource_events_check CHECK (num_nonnulls(issue_id, review_id) = 1),
    ADD CONSTRAINT resource_events_check1 CHECK (
        CASE
            WHEN (kind = 'state') THEN action IN ('closed', 'reopened', 'merged')
            ELSE action IN ('add', 'remove')
        END
    ),
    ADD CONSTRAINT resource_events_kind_check CHECK (kind IN ('label', 'milestone', 'state')),
    ADD CONSTRAINT resource_events_pkey PRIMARY KEY (id);

ALTER TABLE public.resource_token_bots
    ADD CONSTRAINT resource_token_bots_access_level_check CHECK (access_level = ANY (ARRAY[10, 15, 20, 30, 40, 50])),
    ADD CONSTRAINT resource_token_bots_check CHECK (num_nonnulls(project_id, namespace_id) = 1),
    ADD CONSTRAINT resource_token_bots_pkey PRIMARY KEY (username);

ALTER TABLE public.review_activity
    ADD CONSTRAINT review_activity_action_check CHECK (action IN ('opened', 'accepted')),
    ADD CONSTRAINT review_activity_pkey PRIMARY KEY (id),
    ADD CONSTRAINT review_activity_review_id_action_key UNIQUE (review_id, action);

ALTER TABLE public.review_approvals
    ADD CONSTRAINT review_approvals_head_sha_check CHECK (head_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_approvals_pkey PRIMARY KEY (review_id, username);

ALTER TABLE public.review_assignees
    ADD CONSTRAINT review_assignees_check CHECK (num_nonnulls(member_name, owner_name) = 1),
    ADD CONSTRAINT review_assignees_pkey PRIMARY KEY (project_id, review_iid);

ALTER TABLE public.review_awards
    ADD CONSTRAINT review_awards_pkey PRIMARY KEY (id),
    ADD CONSTRAINT review_awards_review_id_username_name_key UNIQUE (review_id, username, name);

ALTER TABLE public.review_closing_candidates
    ADD CONSTRAINT review_closing_candidates_pkey PRIMARY KEY (review_id, issue_id);

ALTER TABLE public.review_comment_drafts
    ADD CONSTRAINT review_comment_drafts_body_check CHECK ((char_length(body) >= 1) AND (char_length(body) <= 4096)),
    ADD CONSTRAINT review_comment_drafts_check CHECK ((NOT resolve_discussion) OR (discussion_id IS NOT NULL)),
    ADD CONSTRAINT review_comment_drafts_discussion_id_check CHECK (discussion_id ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_comment_drafts_position_check CHECK (
        ("position" IS NULL) OR (jsonb_typeof("position") = 'object')
    ),
    ADD CONSTRAINT review_comment_drafts_pkey PRIMARY KEY (id);

ALTER TABLE public.review_comments
    ADD CONSTRAINT review_comments_check CHECK (("position" IS NULL) OR (thread_id IS NOT NULL)),
    ADD CONSTRAINT review_comments_check1 CHECK (
        (imported_discussion_id IS NULL)
        OR ((imported_discussion_id ~ '^[0-9a-f]{40}$'::text)
        AND ("position" IS NULL)
        AND ((thread_id IS NULL)
        OR (thread_id = imported_discussion_id)))
    ),
    ADD CONSTRAINT review_comments_pkey PRIMARY KEY (id);

ALTER TABLE public.review_context_commits
    ADD CONSTRAINT review_context_commits_sha_check CHECK (sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_context_commits_pkey PRIMARY KEY (id),
    ADD CONSTRAINT review_context_commits_review_id_sha_key UNIQUE (review_id, sha);

ALTER TABLE public.review_counters
    ADD CONSTRAINT review_counters_last_iid_check CHECK (last_iid > 0),
    ADD CONSTRAINT review_counters_pkey PRIMARY KEY (project_id);

ALTER TABLE public.review_diff_versions
    ADD CONSTRAINT review_diff_versions_pkey PRIMARY KEY (id),
    ADD CONSTRAINT review_diff_versions_review_id_event_id_key UNIQUE (review_id, event_id);

ALTER TABLE public.review_labels
    ADD CONSTRAINT review_labels_pkey PRIMARY KEY (project_id, review_iid, label_id);

ALTER TABLE public.review_note_awards
    ADD CONSTRAINT review_note_awards_note_id_username_name_key UNIQUE (note_id, username, name),
    ADD CONSTRAINT review_note_awards_pkey PRIMARY KEY (id);

ALTER TABLE public.review_rebases
    ADD CONSTRAINT review_rebases_base_sha_check CHECK (base_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_rebases_check CHECK ((completed_at IS NULL) = (token_digest IS NOT NULL)),
    ADD CONSTRAINT review_rebases_check1 CHECK ((NOT failed) OR (completed_at IS NOT NULL)),
    ADD CONSTRAINT review_rebases_head_sha_check CHECK (head_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_rebases_result_sha_check CHECK (result_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_rebases_token_digest_check CHECK (octet_length(token_digest) = 32),
    ADD CONSTRAINT review_rebases_pkey PRIMARY KEY (review_id);

ALTER TABLE public.review_reviewers
    ADD CONSTRAINT review_reviewers_pkey PRIMARY KEY (project_id, review_iid);

ALTER TABLE public.review_sources
    ADD CONSTRAINT review_sources_initial_sha_check CHECK (initial_sha ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_sources_pkey PRIMARY KEY (review_id);

ALTER TABLE public.review_threads
    ADD CONSTRAINT review_threads_check CHECK ((resolved_at IS NOT NULL) OR (resolved_by IS NULL)),
    ADD CONSTRAINT review_threads_id_check CHECK (id ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT review_threads_pkey PRIMARY KEY (review_id, id);

ALTER TABLE public.review_work_items
    ADD CONSTRAINT review_work_items_pkey PRIMARY KEY (id),
    ADD CONSTRAINT review_work_items_review_id_issue_id_key UNIQUE (review_id, issue_id);

ALTER TABLE public.reviews
    ADD CONSTRAINT review_description_null_check CHECK ((NOT description_is_null) OR (description = ''::text)),
    ADD CONSTRAINT reviews_imported_state_check CHECK (imported_state IN ('merged', 'closed')),
    ADD CONSTRAINT reviews_time_estimate_check CHECK (time_estimate >= 0),
    ADD CONSTRAINT reviews_api_id_key UNIQUE (api_id),
    ADD CONSTRAINT reviews_pkey PRIMARY KEY (id),
    ADD CONSTRAINT reviews_project_id_iid_key UNIQUE (project_id, iid);

ALTER TABLE public.snippet_awards
    ADD CONSTRAINT snippet_awards_pkey PRIMARY KEY (id),
    ADD CONSTRAINT snippet_awards_snippet_id_username_name_key UNIQUE (snippet_id, username, name);

ALTER TABLE public.snippet_note_awards
    ADD CONSTRAINT snippet_note_awards_note_id_username_name_key UNIQUE (note_id, username, name),
    ADD CONSTRAINT snippet_note_awards_pkey PRIMARY KEY (id);

ALTER TABLE public.snippet_notes
    ADD CONSTRAINT snippet_notes_discussion_id_key UNIQUE (discussion_id),
    ADD CONSTRAINT snippet_notes_pkey PRIMARY KEY (id);

ALTER TABLE public.snippets
    ADD CONSTRAINT personal_snippets_file_count CHECK ((cardinality(file_paths) >= 1) AND (cardinality(file_paths) <= 10)),
    ADD CONSTRAINT personal_snippets_head_check CHECK (head ~ '^[0-9a-f]{40}$'::text),
    ADD CONSTRAINT personal_snippets_visibility_check CHECK (visibility IN ('private', 'internal', 'public')),
    ADD CONSTRAINT personal_snippets_pkey PRIMARY KEY (id),
    ADD CONSTRAINT personal_snippets_repo_id_key UNIQUE (repo_id);

ALTER TABLE public.ssh_keys
    ADD CONSTRAINT ssh_keys_check CHECK ((NOT deploy) OR ((usage_type = 'auth') AND (public_key IS NOT NULL))),
    ADD CONSTRAINT ssh_keys_usage_type_check CHECK (usage_type IN ('auth', 'signing', 'auth_and_signing')),
    ADD CONSTRAINT ssh_keys_api_id_key UNIQUE (api_id),
    ADD CONSTRAINT ssh_keys_fingerprint_key UNIQUE (fingerprint),
    ADD CONSTRAINT ssh_keys_pkey PRIMARY KEY (id);

ALTER TABLE public.system_webhook_deliveries
    ADD CONSTRAINT system_webhook_deliveries_event_type_check CHECK (
        event_type IN ('lifecycle', 'push', 'tag_push', 'merge_request', 'repository_update')
    ),
    ADD CONSTRAINT system_webhook_deliveries_event_id_key UNIQUE (event_id),
    ADD CONSTRAINT system_webhook_deliveries_pkey PRIMARY KEY (id);

ALTER TABLE public.system_webhook_events
    ADD CONSTRAINT system_webhook_events_pkey PRIMARY KEY (id);

ALTER TABLE public.system_webhook_rate_limits
    ADD CONSTRAINT system_webhook_rate_limits_operation_check CHECK (operation IN ('create', 'resend')),
    ADD CONSTRAINT system_webhook_rate_limits_pkey PRIMARY KEY (actor, operation);

ALTER TABLE public.system_webhooks
    ADD CONSTRAINT system_webhooks_branch_filter_strategy_check CHECK (
        branch_filter_strategy IN ('all_branches', 'wildcard', 'regex')
    ),
    ADD CONSTRAINT system_webhooks_pkey PRIMARY KEY (id);

ALTER TABLE public.thread_subscriptions
    ADD CONSTRAINT thread_subscriptions_check CHECK (num_nonnulls(issue_iid, review_iid) = 1),
    ADD CONSTRAINT thread_subscriptions_project_id_issue_iid_review_iid_userna_key UNIQUE NULLS NOT DISTINCT (project_id, issue_iid, review_iid, username);

ALTER TABLE public.timelogs
    ADD CONSTRAINT timelogs_check CHECK (num_nonnulls(issue_id, review_id) = 1),
    ADD CONSTRAINT timelogs_pkey PRIMARY KEY (id);

ALTER TABLE public.user_callout_dismissals
    ADD CONSTRAINT user_callout_dismissals_feature_name_check CHECK (
        feature_name IN ('inline_blame_popover', 'file_tree_browser_popover', 'use_gitlab_locally_homepage_widget', 'merge_request_dashboard_display_preferences_popover', 'merge_request_dashboard_show_drafts')
    ),
    ADD CONSTRAINT user_callout_dismissals_pkey PRIMARY KEY (username, feature_name);

ALTER TABLE public.user_preferences
    ADD CONSTRAINT user_preferences_emoji_skin_tone_check CHECK ((emoji_skin_tone >= 0) AND (emoji_skin_tone <= 5)),
    ADD CONSTRAINT user_preferences_mobile_push_working_hours_check CHECK (
        jsonb_typeof(mobile_push_working_hours) = 'object'
    ),
    ADD CONSTRAINT user_preferences_pkey PRIMARY KEY (id),
    ADD CONSTRAINT user_preferences_user_id_key UNIQUE (user_id);

ALTER TABLE public.user_statuses
    ADD CONSTRAINT user_statuses_availability_check CHECK (availability IN ('not_set', 'busy')),
    ADD CONSTRAINT user_statuses_message_check CHECK (char_length(message) <= 100),
    ADD CONSTRAINT user_statuses_pkey PRIMARY KEY (username);

ALTER TABLE public.wiki_activity
    ADD CONSTRAINT wiki_activity_action_check CHECK (action IN ('created', 'updated', 'deleted')),
    ADD CONSTRAINT wiki_activity_pkey PRIMARY KEY (id),
    ADD CONSTRAINT wiki_activity_seq_slug_key UNIQUE (seq, slug);

ALTER TABLE public.wiki_commits
    ADD CONSTRAINT wiki_commits_pkey PRIMARY KEY (seq),
    ADD CONSTRAINT wiki_commits_project_id_sha_key UNIQUE (project_id, sha);

ALTER TABLE public.wiki_edits
    ADD CONSTRAINT wiki_edits_pkey PRIMARY KEY (seq, slug);

ALTER TABLE public.wiki_notes
    ADD CONSTRAINT wiki_notes_pkey PRIMARY KEY (id);

ALTER TABLE public.wiki_page_subscriptions
    ADD CONSTRAINT wiki_page_subscriptions_pkey PRIMARY KEY (project_id, page_id, username);

ALTER TABLE public.work_item_namespace_preferences
    ADD CONSTRAINT work_item_namespace_preferences_check CHECK (num_nonnulls(project_id, group_id) = 1),
    ADD CONSTRAINT work_item_project_preferences_display_settings_check CHECK (
        (display_settings IS NULL) OR (jsonb_typeof(display_settings) = 'object')
    ),
    ADD CONSTRAINT work_item_project_preferences_work_item_type_id_check CHECK (work_item_type_id >= 0),
    ADD CONSTRAINT work_item_namespace_preferenc_username_project_id_group_id__key UNIQUE NULLS NOT DISTINCT (username, project_id, group_id, work_item_type_id);

ALTER TABLE public.work_item_parent_links
    ADD CONSTRAINT work_item_parent_links_check CHECK (child_id <> parent_id),
    ADD CONSTRAINT work_item_parent_links_pkey PRIMARY KEY (child_id);

ALTER TABLE public.work_item_saved_view_subscriptions
    ADD CONSTRAINT work_item_saved_view_subscriptions_pkey PRIMARY KEY (username, project_id, saved_view_id);

ALTER TABLE public.work_item_saved_views
    ADD CONSTRAINT work_item_saved_views_description_check CHECK (char_length(description) <= 140),
    ADD CONSTRAINT work_item_saved_views_display_settings_check CHECK (jsonb_typeof(display_settings) = 'object'),
    ADD CONSTRAINT work_item_saved_views_filters_check CHECK (jsonb_typeof(filters) = 'object'),
    ADD CONSTRAINT work_item_saved_views_name_check CHECK ((char_length(name) >= 1) AND (char_length(name) <= 140)),
    ADD CONSTRAINT work_item_saved_views_pkey PRIMARY KEY (id),
    ADD CONSTRAINT work_item_saved_views_project_id_id_key UNIQUE (project_id, id);

ALTER TABLE public.work_item_user_preferences
    ADD CONSTRAINT work_item_user_preferences_display_settings_check CHECK (jsonb_typeof(display_settings) = 'object'),
    ADD CONSTRAINT work_item_user_preferences_pkey PRIMARY KEY (username);

CREATE INDEX account_passkeys_username ON public.account_passkeys (username);

CREATE UNIQUE INDEX account_secondary_email_address ON public.account_secondary_emails (lower(email));

CREATE INDEX account_secondary_email_owner ON public.account_secondary_emails (username, id);

CREATE INDEX account_totp_challenge_expiry ON public.account_totp_challenges (expires_at);

CREATE INDEX account_totp_challenge_user ON public.account_totp_challenges (account_id);

CREATE UNIQUE INDEX accounts_primary_email_unique ON public.accounts (lower(primary_email))
    WHERE (primary_email IS NOT NULL);

CREATE UNIQUE INDEX accounts_token_digest ON public.accounts (token_digest);

CREATE INDEX archived_group_namespaces ON public.namespaces (id)
    WHERE archived;

CREATE INDEX board_visits_recent ON public.board_visits (username, visited_at DESC);

CREATE INDEX browser_remember_tokens_owner ON public.browser_remember_tokens (username);

CREATE INDEX browser_sessions_expiration ON public.browser_sessions (expires_at);

CREATE INDEX browser_sessions_user ON public.browser_sessions (username);

CREATE INDEX ci_artifacts_expiry ON public.ci_job_artifacts (expires_at, job_id)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX ci_catalog_stable_versions
    ON public.ci_catalog_versions (project_id, major DESC, minor DESC, patch DESC)
    WHERE (prerelease IS NULL);

CREATE INDEX ci_deployments_environment ON public.ci_deployments (environment_id, id);

CREATE INDEX ci_deployments_project ON public.ci_deployments (project_id, id);

CREATE UNIQUE INDEX ci_downstream_pipeline_bridge ON public.ci_jobs (downstream_pipeline_id)
    WHERE (downstream_pipeline_id IS NOT NULL);

CREATE INDEX ci_environments_auto_stoppable ON public.ci_environments (auto_stop_at, id)
    WHERE ((state = 'available'::text) AND (auto_stop_at IS NOT NULL));

CREATE INDEX ci_environments_project_order ON public.ci_environments (project_id, id);

CREATE UNIQUE INDEX ci_external_statuses_current ON public.ci_external_statuses (pipeline_id, name)
    WHERE (NOT retried);

CREATE INDEX ci_external_statuses_pipeline ON public.ci_external_statuses (pipeline_id, id);

CREATE INDEX ci_freeze_periods_project_order ON public.ci_freeze_periods (project_id, created_at, id);

CREATE INDEX ci_job_cross_sources_producer ON public.ci_job_cross_artifact_sources (producer);

CREATE INDEX ci_job_dotenv_expiry ON public.ci_job_dotenv_reports (expires_at, job_id)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX ci_job_token_allowlist_group ON public.ci_job_token_group_allowlist (group_id);

CREATE INDEX ci_job_token_allowlist_job_project ON public.ci_job_token_project_allowlist (job_project_id);

CREATE INDEX ci_job_triggered_pipelines_source
    ON public.ci_job_triggered_pipelines (source_job_id, pipeline_id);

CREATE UNIQUE INDEX ci_jobs_current_attempt ON public.ci_jobs (pipeline_id, name)
    WHERE (NOT retried);

CREATE INDEX ci_jobs_deadlines ON public.ci_jobs (deadline_at)
    WHERE (status = 'running'::text);

CREATE INDEX ci_jobs_environment ON public.ci_jobs (environment_id)
    WHERE (environment_id IS NOT NULL);

CREATE INDEX ci_jobs_pending ON public.ci_jobs (id)
    WHERE (status = 'pending'::text);

CREATE INDEX ci_jobs_pipeline ON public.ci_jobs (pipeline_id, stage_index, id);

CREATE INDEX ci_jobs_running_runner ON public.ci_jobs (runner_id)
    WHERE (status = 'running'::text);

CREATE INDEX ci_jobs_scheduled ON public.ci_jobs (COALESCE(scheduled_retry_at, scheduled_at), pipeline_id)
    WHERE ((status = 'scheduled'::text) AND (NOT retried) AND (scheduled_denials < 4));

CREATE UNIQUE INDEX ci_jobs_tokens ON public.ci_jobs (job_token_digest)
    WHERE (job_token_digest IS NOT NULL);

CREATE INDEX ci_junit_failures_expiry ON public.ci_junit_failures (failed_at, job_id, test_key);

CREATE INDEX ci_junit_failures_lookup ON public.ci_junit_failures (project_id, test_key, failed_at);

CREATE INDEX ci_merge_request_pipeline_requests_review
    ON public.ci_merge_request_pipeline_requests (merge_request_id, created_at DESC);

CREATE INDEX ci_merge_request_pipeline_requests_waiting
    ON public.ci_merge_request_pipeline_requests (created_at, id)
    WHERE (finished_at IS NULL);

CREATE INDEX ci_pending_bridges ON public.ci_jobs (id)
    WHERE ((bridge_includes IS NOT NULL) AND (status = 'pending'::text) AND (NOT retried));

CREATE INDEX ci_pipeline_commit ON public.ci_pipelines (project_id, sha, id DESC);

CREATE INDEX ci_pipeline_schedules_active_owner ON public.ci_pipeline_schedules (owner, id)
    WHERE active;

CREATE INDEX ci_pipeline_schedules_due ON public.ci_pipeline_schedules (next_run_at, id)
    WHERE active;

CREATE INDEX ci_pipeline_schedules_project ON public.ci_pipeline_schedules (project_id, id);

CREATE INDEX ci_pipeline_trigger_project ON public.ci_pipeline_triggers (project_id, id);

CREATE INDEX ci_pipelines_artifact_ref ON public.ci_pipelines (project_id, branch, tag, id DESC)
    WHERE (child_depth = 0);

CREATE INDEX ci_pipelines_by_trigger ON public.ci_pipelines (project_id, trigger_id, id DESC)
    WHERE (trigger_id IS NOT NULL);

CREATE INDEX ci_pipelines_merge_request ON public.ci_pipelines (merge_request_id, id DESC)
    WHERE (merge_request_id IS NOT NULL);

CREATE INDEX ci_pipelines_project_time ON public.ci_pipelines (project_id, id DESC);

CREATE INDEX ci_pipelines_schedule ON public.ci_pipelines (schedule_id, id)
    WHERE (schedule_id IS NOT NULL);

CREATE INDEX ci_pipelines_successful_artifact_ref
    ON public.ci_pipelines (project_id, COALESCE(merge_request_ref, branch), id DESC)
    WHERE (status = 'success'::text);

CREATE INDEX ci_resource_queue ON public.ci_jobs (resource_group_id, pipeline_id)
    WHERE ((resource_group_id IS NOT NULL) AND (status = ANY (ARRAY['created'::text, 'pending'::text, 'running'::text, 'canceling'::text])));

CREATE INDEX ci_runners_project ON public.ci_project_runners (project_id, id);

CREATE INDEX ci_schedule_owner_checks_pending ON public.ci_schedule_owner_checks (queued_at, owner);

CREATE INDEX ci_secure_files_active_created ON public.ci_secure_files (project_id, created_at DESC, id DESC)
    WHERE (ciphertext IS NOT NULL);

CREATE UNIQUE INDEX ci_secure_files_active_name ON public.ci_secure_files (project_id, name)
    WHERE (ciphertext IS NOT NULL);

CREATE INDEX ci_waiting_bridges ON public.ci_jobs (pipeline_id, downstream_pipeline_id)
    WHERE ((bridge_strategy IS NOT NULL) AND (downstream_pipeline_id IS NOT NULL) AND (NOT retried) AND (NOT bridge_canceled));

CREATE INDEX commit_comments_by_commit ON public.commit_comments (project_id, commit_sha, created_at, id);

CREATE INDEX container_registry_cleanup_due ON public.container_registry_cleanups (run_at);

CREATE INDEX container_registry_expiration_due ON public.container_registry_expiration_policies (next_run_at)
    WHERE ((settings -> 'enabled'::text) = 'true'::jsonb);

CREATE INDEX container_registry_repositories_by_project
    ON public.container_registry_repositories (project_id, id);

-- Keep on-demand observations proportional to the sample, even after years
-- of terminal deliveries. No per-cycle counter writes or cross-worker locks.
CREATE INDEX delivery_effects_uncertain ON public.delivery_effects (destination, updated_at)
    WHERE (state = 'uncertain'::text);

CREATE INDEX deploy_tokens_group ON public.deploy_tokens (namespace_id);

CREATE INDEX deploy_tokens_project ON public.deploy_tokens (project_id);

CREATE INDEX feature_flag_strategies_by_flag ON public.feature_flag_strategies (flag_id, id);

CREATE INDEX feature_flag_strategies_by_list ON public.feature_flag_strategies (user_list_id)
    WHERE (user_list_id IS NOT NULL);

CREATE INDEX generic_package_file_latest ON public.generic_package_files (package_id, path, id DESC);

CREATE INDEX generic_package_file_pending_cleanup ON public.generic_package_files (pending_delete_at, id)
    WHERE (pending_delete_at IS NOT NULL);

CREATE INDEX generic_package_pending_cleanup ON public.generic_packages (pending_delete_at, id)
    WHERE (pending_delete_at IS NOT NULL);

CREATE UNIQUE INDEX generic_packages_installable_identity
    ON public.generic_packages (project_id, package_type, name, version)
    WHERE (status <> 'pending_destruction'::text);

-- Current-user lookups check mappings across all source instances.
CREATE INDEX gitlab_account_imports_by_username ON public.gitlab_account_imports (username);

CREATE INDEX gitlab_generic_package_file_parent
    ON public.gitlab_generic_package_file_imports (target_project, source_instance, source_project, source_package);

CREATE UNIQUE INDEX gitlab_issue_imports_issue_id ON public.gitlab_issue_imports (issue_id)
    WHERE (issue_id IS NOT NULL);

-- Deleting an imported note clears its target ID but retains the receipt.
CREATE INDEX gitlab_issue_note_imports_live_target
    ON public.gitlab_issue_note_imports (target_project, note_id)
    WHERE (note_id IS NOT NULL);

CREATE INDEX gitlab_project_webhook_imports_project ON public.gitlab_project_webhook_imports (target_project);

CREATE INDEX gitlab_review_note_imports_live_target
    ON public.gitlab_review_note_imports (target_project, comment_id)
    WHERE (comment_id IS NOT NULL);

CREATE UNIQUE INDEX gitlab_upload_imports_identified_target ON public.gitlab_upload_imports (upload_id)
    WHERE ((source_upload_id IS NOT NULL) AND (upload_id IS NOT NULL));

CREATE UNIQUE INDEX gitlab_upload_imports_source_id
    ON public.gitlab_upload_imports (project_id, source_upload_id)
    WHERE (source_upload_id IS NOT NULL);

CREATE INDEX group_badges ON public.badges (group_id, id)
    WHERE (group_id IS NOT NULL);

CREATE INDEX group_deletions_due ON public.namespaces (deletion_marked_at)
    WHERE (deletion_marked_at IS NOT NULL);

CREATE INDEX group_group_links_expiry ON public.group_group_links (expires_at, id)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX group_group_links_invited ON public.group_group_links (invited_id, source_id);

CREATE INDEX group_members_by_account ON public.group_members (username, namespace_id);

CREATE INDEX group_members_by_expiry ON public.group_members (expires_at, namespace_id, username)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX group_uploads_created ON public.project_uploads (group_id, created_at DESC, id DESC)
    WHERE (group_id IS NOT NULL);

CREATE INDEX imported_review_states ON public.reviews (project_id, id)
    WHERE (imported_state IS NOT NULL);

CREATE INDEX instance_admin_events_subject ON public.instance_admin_events (subject_id, action, id DESC);

CREATE INDEX integration_delivery_fifo ON public.integration_deliveries (integration_id, id);

CREATE INDEX integration_delivery_project ON public.integration_deliveries (project_id);

CREATE INDEX integration_delivery_ready ON public.integration_deliveries (available_at, id);

CREATE INDEX integration_logs_expiry ON public.integration_hook_logs (created_at, id);

CREATE INDEX integration_logs_recent ON public.integration_hook_logs (project_id, integration_id, id DESC);

CREATE INDEX integration_logs_setting ON public.integration_hook_logs (integration_id);

CREATE INDEX issue_assignees_by_actor
    ON public.issue_assignees (COALESCE(member_name, owner_name), project_id);

CREATE INDEX issue_assignees_by_member ON public.issue_assignees (project_id, member_name);

CREATE INDEX issue_assignments_by_user
    ON public.issue_assignees (COALESCE(member_name, owner_name), project_id, issue_iid);

CREATE INDEX issue_award_votes ON public.issue_awards (issue_id, name);

CREATE INDEX issue_design_actions_by_version ON public.issue_design_actions (version_id);

CREATE INDEX issue_design_discussions_by_design ON public.issue_design_discussions (design_id, version_id);

CREATE INDEX issue_design_notes_by_thread ON public.issue_design_notes (discussion_id, id);

CREATE INDEX issue_edit_events_by_issue ON public.issue_edit_events (issue_id, id);

CREATE UNIQUE INDEX issue_email_participants_address
    ON public.issue_email_participants (issue_id, lower(email));

CREATE INDEX issue_labels_by_label ON public.issue_labels (project_id, label_id, issue_iid);

CREATE UNIQUE INDEX issue_links_pair
    ON public.issue_links (LEAST(source_id, target_id), GREATEST(source_id, target_id));

CREATE INDEX issue_links_source ON public.issue_links (source_id);

CREATE INDEX issue_links_target ON public.issue_links (target_id);

CREATE INDEX issue_note_awards_by_note ON public.issue_note_awards (note_id, id);

CREATE INDEX issue_notes_by_discussion
    ON public.issue_notes (issue_id, COALESCE(thread_id, imported_discussion_id, public.forge_issue_discussion_id(issue_id, id)), id);

CREATE INDEX issue_notes_by_issue ON public.issue_notes (issue_id, id);

CREATE INDEX issue_review_mentions_by_review ON public.issue_review_mentions (review_id);

CREATE INDEX issue_state_events_by_issue ON public.issue_state_events (issue_id, id);

CREATE UNIQUE INDEX issue_state_events_source_by_issue
    ON public.issue_state_events (issue_id, gitlab_source_id)
    WHERE (gitlab_source_id IS NOT NULL);

CREATE INDEX index_issues_on_author_id ON public.issues (author_id);

CREATE INDEX issues_by_milestone ON public.issues (project_id, milestone_id, iid);

CREATE INDEX issues_by_updated ON public.issues (project_id, updated_at, iid);

CREATE INDEX mattermost_command_accounts_by_service ON public.mattermost_command_accounts (integration_id);

CREATE INDEX mattermost_command_accounts_by_user ON public.mattermost_command_accounts (username);

CREATE INDEX members_by_actor_with_expiry ON public.members (username, expires_at)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX members_by_expiry ON public.members (expires_at, project_id, username)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX members_created_by_id ON public.members (created_by_id)
    WHERE (created_by_id IS NOT NULL);

CREATE INDEX membership_requests_user ON public.membership_requests (user_id);

CREATE INDEX merge_closing_links_by_issue ON public.merge_closing_links (issue_id, review_id);

CREATE INDEX merge_issue_jobs_review ON public.merge_issue_jobs (review_id);

CREATE INDEX namespace_package_settings_project ON public.namespace_package_settings (project_id)
    WHERE (project_id IS NOT NULL);

CREATE INDEX namespaces_parent ON public.namespaces (parent_id);

CREATE INDEX namespaces_public_groups ON public.namespaces (full_path, id)
    WHERE ((visibility = 'public'::text) AND (kind = 'group'::text));

CREATE INDEX namespaces_requiring_mfa ON public.namespaces (id)
    WHERE require_two_factor_authentication;

CREATE INDEX namespaces_tree ON public.namespaces USING gin (traversal_ids);

CREATE INDEX notification_due ON public.notification_deliveries (next_attempt, id)
    WHERE (next_attempt IS NOT NULL);

CREATE INDEX npm_package_tags_version ON public.npm_package_tags (package_id);

CREATE INDEX oauth_codes_application ON public.oauth_authorization_codes (application_id);

CREATE INDEX oauth_codes_expiry ON public.oauth_authorization_codes (expires_at);

CREATE INDEX oauth_grants_application ON public.oauth_grants (application_id, username);

CREATE UNIQUE INDEX pages_active ON public.pages_deployments (project_id)
    WHERE (status = 'active'::text);

CREATE INDEX pages_history ON public.pages_deployments (project_id, id DESC);

CREATE INDEX pages_pending ON public.pages_deployments (id)
    WHERE (status = 'pending'::text);

CREATE INDEX pages_purge ON public.pages_deployments (delete_at)
    WHERE (delete_at IS NOT NULL);

CREATE INDEX pages_sessions_expiry ON public.pages_sessions (expires_at);

CREATE INDEX pages_sessions_login ON public.pages_sessions (session_digest);

CREATE INDEX pages_sessions_project ON public.pages_sessions (project_id);

CREATE INDEX pending_removals_due ON public.pending_repository_removals (queued_at);

CREATE INDEX personal_tokens_owner_id ON public.personal_access_tokens (username, id);

CREATE INDEX pipeline_webhook_hook ON public.pipeline_webhook_deliveries (hook_id, id);

CREATE INDEX pipeline_webhook_ready ON public.pipeline_webhook_deliveries (available_at, id);

CREATE INDEX project_badges ON public.badges (project_id, id)
    WHERE (project_id IS NOT NULL);

CREATE INDEX project_board_lists_label ON public.project_board_lists (project_id, label_id);

CREATE UNIQUE INDEX project_board_system_lists ON public.project_board_lists (board_id, kind)
    WHERE (kind <> 'label'::text);

CREATE INDEX project_boards_project_id ON public.project_boards (project_id, id);

CREATE INDEX project_deletions_due ON public.projects (deletion_marked_at)
    WHERE (deletion_marked_at IS NOT NULL);

CREATE INDEX project_deploy_keys_key ON public.project_deploy_keys (key_id);

CREATE INDEX project_export_expiry ON public.project_exports (completed_at)
    WHERE (completed_at IS NOT NULL);

CREATE INDEX project_export_queue ON public.project_exports (requested_at)
    WHERE (completed_at IS NULL);

CREATE INDEX project_export_requests_actor ON public.project_export_requests (actor, requested_at);

CREATE INDEX project_export_requests_expiry ON public.project_export_requests (requested_at);

CREATE INDEX project_forks_parent ON public.project_forks (parent_id, project_id);

CREATE INDEX project_group_links_expiry ON public.project_group_links (expires_at, id)
    WHERE (expires_at IS NOT NULL);

CREATE INDEX project_group_links_group ON public.project_group_links (group_id, project_id);

CREATE INDEX project_redirects_project ON public.project_redirects (project_id);

CREATE INDEX project_stars_by_user ON public.project_stars (username, project_id);

CREATE INDEX project_uploads_created ON public.project_uploads (project_id, created_at DESC, id DESC);

CREATE INDEX project_uploads_internal_issue ON public.project_uploads (internal_issue_id)
    WHERE (internal_issue_id IS NOT NULL);

CREATE INDEX project_webhook_events_expiry ON public.project_webhook_events (created_at, id);

CREATE INDEX project_webhook_events_history
    ON public.project_webhook_events (hook_id, created_at DESC, id DESC);

CREATE INDEX project_webhook_project ON public.project_webhooks (project_id, id);

CREATE INDEX project_webhook_resend_limits_expiry ON public.project_webhook_resend_limits (window_started);

CREATE INDEX projects_namespace ON public.projects (namespace_id);

CREATE INDEX projects_ready_public ON public.projects (id)
    WHERE (ready AND (visibility = 'public'::text));

CREATE INDEX push_events_deleted_ref ON public.push_events (project_id, branch, tag, created_at)
    WHERE ((new_oid IS NULL) AND (old_oid IS NOT NULL));

CREATE INDEX push_events_project_time ON public.push_events (project_id, created_at DESC, id DESC);

CREATE INDEX recent_items_by_time ON public.recently_viewed_items (username, kind, viewed_at DESC);

CREATE UNIQUE INDEX registrations_email_unique ON public.account_registrations (lower(email));

CREATE INDEX release_links_order ON public.release_links (release_id, id DESC);

CREATE INDEX releases_by_date ON public.project_releases (project_id, released_at DESC, tag_name);

CREATE INDEX repository_tasks_due ON public.project_repository_tasks (due_at);

CREATE INDEX resource_events_by_issue ON public.resource_events (issue_id, kind, id)
    WHERE (issue_id IS NOT NULL);

CREATE INDEX resource_events_by_label ON public.resource_events (label_id)
    WHERE (label_id IS NOT NULL);

CREATE INDEX resource_events_by_milestone ON public.resource_events (milestone_id)
    WHERE (milestone_id IS NOT NULL);

CREATE INDEX resource_events_by_review ON public.resource_events (review_id, kind, id)
    WHERE (review_id IS NOT NULL);

CREATE INDEX resource_token_bots_group ON public.resource_token_bots (namespace_id);

CREATE INDEX resource_token_bots_project ON public.resource_token_bots (project_id);

CREATE INDEX review_approvals_by_head ON public.review_approvals (review_id, head_sha);

CREATE INDEX review_assignees_by_actor
    ON public.review_assignees (COALESCE(member_name, owner_name), project_id);

CREATE INDEX review_assignees_by_member ON public.review_assignees (project_id, member_name);

CREATE INDEX review_assignments_by_user
    ON public.review_assignees (COALESCE(member_name, owner_name), project_id, review_iid);

CREATE INDEX review_awards_by_review ON public.review_awards (review_id, id);

CREATE INDEX review_closing_candidates_by_issue ON public.review_closing_candidates (issue_id, review_id);

CREATE INDEX review_comment_drafts_by_author ON public.review_comment_drafts (review_id, author, id);

CREATE INDEX review_comments_by_review ON public.review_comments (review_id, id);

CREATE INDEX review_comments_by_thread ON public.review_comments (review_id, thread_id, id);

CREATE UNIQUE INDEX review_comments_legacy_graphql_id ON public.review_comments (legacy_graphql_id)
    WHERE (legacy_graphql_id IS NOT NULL);

CREATE INDEX review_context_commits_by_review ON public.review_context_commits (review_id, id);

CREATE INDEX review_diff_versions_history
    ON public.review_diff_versions (review_id, created_at DESC, id DESC);

CREATE INDEX review_labels_by_label ON public.review_labels (project_id, label_id, review_iid);

CREATE INDEX review_note_awards_by_note ON public.review_note_awards (note_id, id);

CREATE INDEX review_rebases_pending ON public.review_rebases (queued_at, review_id)
    WHERE (completed_at IS NULL);

CREATE INDEX review_reviewers_by_user ON public.review_reviewers (username);

CREATE INDEX review_sources_project ON public.review_sources (source_project_id, review_id);

CREATE INDEX review_work_items_by_issue ON public.review_work_items (issue_id, review_id);

CREATE INDEX reviews_by_milestone ON public.reviews (project_id, milestone_id, iid);

-- Limit first-contribution checks to the author's reviews in this project.
CREATE INDEX reviews_project_author ON public.reviews (project_id, author);

CREATE INDEX reviews_project_date ON public.reviews (project_id, created_at DESC);

CREATE INDEX snippet_awards_by_snippet ON public.snippet_awards (snippet_id, id);

CREATE INDEX snippet_note_awards_by_note ON public.snippet_note_awards (note_id, id);

CREATE INDEX snippet_notes_by_snippet ON public.snippet_notes (snippet_id, id);

CREATE INDEX snippets_project_id ON public.snippets (project_id, id)
    WHERE (project_id IS NOT NULL);

CREATE INDEX ssh_keys_user ON public.ssh_keys (username);

CREATE INDEX system_webhook_delivery_hook ON public.system_webhook_deliveries (hook_id, id);

CREATE INDEX system_webhook_events_age ON public.system_webhook_events (created_at, id);

CREATE INDEX system_webhook_events_hook ON public.system_webhook_events (hook_id, id DESC);

CREATE INDEX timelogs_by_issue ON public.timelogs (issue_id, id)
    WHERE (issue_id IS NOT NULL);

CREATE INDEX timelogs_by_review ON public.timelogs (review_id, id)
    WHERE (review_id IS NOT NULL);

CREATE UNIQUE INDEX todo_issue_note ON public.personal_todos (username, issue_note_id)
    WHERE (issue_note_id IS NOT NULL);

CREATE INDEX todo_pending_actions ON public.personal_todos (username, action)
    WHERE (done_at IS NULL);

-- Assignment and manual reminders remain unique; distinct notes may mention the same user.
CREATE UNIQUE INDEX todo_pending_issue ON public.personal_todos (username, project_id, issue_iid, action)
    WHERE ((done_at IS NULL) AND (issue_iid IS NOT NULL) AND (issue_note_id IS NULL));

CREATE UNIQUE INDEX todo_pending_review ON public.personal_todos (username, project_id, review_iid, action)
    WHERE ((done_at IS NULL) AND (review_iid IS NOT NULL) AND (review_note_id IS NULL));

CREATE UNIQUE INDEX todo_review_note ON public.personal_todos (username, review_note_id)
    WHERE (review_note_id IS NOT NULL);

CREATE INDEX todos_by_user ON public.personal_todos (username, id DESC);

CREATE UNIQUE INDEX wiki_awards_per_user
    ON public.wiki_awards (page_id, COALESCE(note_id, (0)::bigint), username, name);

CREATE INDEX wiki_edits_by_page ON public.wiki_edits (project_id, page_id, seq DESC);

CREATE INDEX wiki_notes_by_discussion ON public.wiki_notes (discussion_id);

CREATE INDEX wiki_notes_by_page ON public.wiki_notes (page_id, id);

CREATE INDEX wiki_page_history ON public.wiki_edits (project_id, slug, seq DESC);

CREATE INDEX wiki_project_head ON public.wiki_commits (project_id, seq DESC);

CREATE INDEX work_item_children ON public.work_item_parent_links (parent_id, linked_at DESC, child_id DESC);

CREATE INDEX work_item_saved_views_project ON public.work_item_saved_views (project_id, updated_at, id);

CREATE TRIGGER account_primary_email_namespace BEFORE INSERT OR UPDATE OF primary_email ON public.accounts
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_profile_emails();

CREATE TRIGGER account_secondary_email_namespace BEFORE INSERT ON public.account_secondary_emails
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_profile_emails();

CREATE TRIGGER account_updated_at BEFORE UPDATE ON public.accounts FOR EACH ROW WHEN (((old.updated_at = new.updated_at) AND (old.* IS DISTINCT FROM new.*))) EXECUTE FUNCTION public.forge_touch_account();

CREATE TRIGGER check_board_label_scope BEFORE INSERT OR UPDATE OF label_id, project_id, group_id ON public.project_board_lists
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_planning_label();

CREATE TRIGGER check_issue_assignee BEFORE INSERT OR UPDATE ON public.issue_assignees
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_issue_assignee();

CREATE TRIGGER check_issue_label_scope BEFORE INSERT OR UPDATE OF label_id, project_id ON public.issue_labels
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_planning_label();

CREATE TRIGGER check_issue_milestone_scope BEFORE INSERT OR UPDATE OF milestone_id, project_id ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_planning_milestone();

CREATE TRIGGER check_release_milestone_scope BEFORE INSERT OR UPDATE OF milestone_id, project_id ON public.release_milestones
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_planning_milestone();

CREATE TRIGGER check_review_assignee BEFORE INSERT OR UPDATE ON public.review_assignees
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_assignee();

CREATE TRIGGER check_review_label_scope BEFORE INSERT OR UPDATE OF label_id, project_id ON public.review_labels
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_planning_label();

CREATE TRIGGER check_review_milestone_scope BEFORE INSERT OR UPDATE OF milestone_id, project_id ON public.reviews
    FOR EACH ROW EXECUTE FUNCTION public.forge_check_planning_milestone();

CREATE TRIGGER claim_project_path AFTER INSERT OR UPDATE OF full_path ON public.namespace_routes
    FOR EACH ROW EXECUTE FUNCTION public.forge_claim_project_path();

CREATE TRIGGER cleanup_group_grant AFTER DELETE ON public.group_members
    FOR EACH ROW EXECUTE FUNCTION public.forge_cleanup_assignments();

CREATE TRIGGER cleanup_project_grant AFTER DELETE ON public.members
    FOR EACH ROW EXECUTE FUNCTION public.forge_cleanup_assignments();

CREATE TRIGGER deployment_webhook_after_insert AFTER INSERT ON public.ci_deployments
    FOR EACH ROW EXECUTE FUNCTION public.enqueue_deployment_transition();

CREATE TRIGGER deployment_webhook_after_job_change AFTER UPDATE OF status ON public.ci_jobs FOR EACH ROW WHEN (((new.status IS DISTINCT FROM old.status) AND (new.status = ANY (ARRAY['manual'::text, 'running'::text, 'failed'::text, 'canceled'::text])) AND (NOT ((old.status = 'canceling'::text) AND (new.status = 'running'::text))) AND (new.environment_id IS NOT NULL) AND ((new.environment ->> 'action'::text) = 'start'::text))) EXECUTE FUNCTION public.enqueue_deployment_transition();

CREATE TRIGGER expire_group_assignments AFTER UPDATE OF expires_at, access_level ON public.group_members FOR EACH ROW WHEN ((((new.expires_at IS DISTINCT FROM old.expires_at) AND (NOT public.forge_membership_active(new.expires_at))) OR ((old.access_level >= 20) AND (new.access_level = 10)))) EXECUTE FUNCTION public.forge_cleanup_assignments();

CREATE TRIGGER expire_project_assignments AFTER UPDATE OF expires_at, role ON public.members FOR EACH ROW WHEN ((((new.expires_at IS DISTINCT FROM old.expires_at) AND (NOT public.forge_membership_active(new.expires_at))) OR ((old.role <> 'guest'::text) AND (new.role = 'guest'::text)))) EXECUTE FUNCTION public.forge_cleanup_assignments();

CREATE TRIGGER forge_reviewer_approval AFTER INSERT OR DELETE OR UPDATE OF head_sha ON public.review_approvals
    FOR EACH ROW EXECUTE FUNCTION public.forge_reviewers_changed();

CREATE TRIGGER forge_reviewer_assignment AFTER INSERT OR DELETE OR UPDATE OF username, unapproved_sha ON public.review_reviewers
    FOR EACH ROW EXECUTE FUNCTION public.forge_reviewers_changed();

CREATE TRIGGER integration_settings_changed AFTER INSERT OR UPDATE OF updated_at ON public.integrations
    FOR EACH ROW EXECUTE FUNCTION public.clear_integration_deliveries();

CREATE TRIGGER invalidate_integration_hook_logs AFTER INSERT OR UPDATE OF updated_at ON public.integrations FOR EACH ROW WHEN ((new.slug = ANY (ARRAY['jenkins'::text, 'datadog'::text, 'packagist'::text, 'drone-ci'::text, 'buildkite'::text, 'squash-tm'::text]))) EXECUTE FUNCTION public.invalidate_integration_hook_logs();

CREATE TRIGGER invalidate_issue_hook_logs AFTER DELETE OR UPDATE OF confidential ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.invalidate_issue_hook_logs();

CREATE TRIGGER invalidate_mattermost_command_accounts AFTER INSERT OR UPDATE OF updated_at ON public.integrations FOR EACH ROW WHEN ((new.slug = 'mattermost-slash-commands'::text)) EXECUTE FUNCTION public.invalidate_mattermost_command_accounts();

-- UPDATE OF distinguishes an explicitly repeated old value from an omitted column.
-- These guards run in name order before issue_author_sync.
CREATE TRIGGER issue_author_guard_id BEFORE UPDATE OF author_id ON public.issues
    FOR EACH ROW WHEN (NEW.author_id IS NOT DISTINCT FROM OLD.author_id AND NEW.author IS DISTINCT FROM OLD.author)
    EXECUTE FUNCTION public.issue_author_pair('mismatch');

CREATE TRIGGER issue_author_guard_name BEFORE UPDATE OF author ON public.issues
    FOR EACH ROW WHEN (NEW.author IS NOT DISTINCT FROM OLD.author AND NEW.author_id IS DISTINCT FROM OLD.author_id)
    EXECUTE FUNCTION public.issue_author_pair('mismatch');

CREATE TRIGGER issue_author_sync BEFORE INSERT OR UPDATE OF author, author_id ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.issue_author_pair();

CREATE TRIGGER job_webhook_after_change AFTER INSERT OR UPDATE OF status ON public.ci_jobs FOR EACH ROW WHEN (public.forge_live_ci_pipeline(new.pipeline_id)) EXECUTE FUNCTION public.enqueue_job_webhook();

CREATE TRIGGER lock_group_grant BEFORE INSERT OR DELETE OR UPDATE ON public.group_members
    FOR EACH ROW EXECUTE FUNCTION public.forge_lock_grant();

CREATE TRIGGER lock_project_grant BEFORE INSERT OR DELETE OR UPDATE ON public.members
    FOR EACH ROW EXECUTE FUNCTION public.forge_lock_grant();

CREATE TRIGGER move_group_route AFTER UPDATE OF full_path ON public.namespaces FOR EACH ROW WHEN ((old.full_path IS DISTINCT FROM new.full_path)) EXECUTE FUNCTION public.forge_move_group_route();

CREATE TRIGGER move_project_route AFTER UPDATE OF owner, namespace_id, path ON public.projects
    FOR EACH ROW EXECUTE FUNCTION public.forge_move_project_route();

CREATE TRIGGER namespace_path BEFORE INSERT ON public.namespaces
    FOR EACH ROW EXECUTE FUNCTION public.forge_namespace_path();

CREATE TRIGGER namespace_route AFTER INSERT ON public.namespaces
    FOR EACH ROW EXECUTE FUNCTION public.forge_reserve_route();

CREATE TRIGGER personal_namespace AFTER INSERT ON public.accounts
    FOR EACH ROW EXECUTE FUNCTION public.forge_personal_namespace();

CREATE TRIGGER pipeline_integration_after_change AFTER INSERT OR UPDATE OF status ON public.ci_pipelines FOR EACH ROW WHEN (((NOT new.imported_history) AND (new.status = ANY (ARRAY['success'::text, 'failed'::text])))) EXECUTE FUNCTION public.enqueue_pipeline_integration();

CREATE TRIGGER pipeline_retry_result BEFORE UPDATE OF status ON public.ci_pipelines FOR EACH ROW WHEN (((old.status = ANY (ARRAY['success'::text, 'failed'::text])) AND (old.status <> new.status))) EXECUTE FUNCTION public.remember_pipeline_result();

CREATE TRIGGER pipeline_webhook_after_change AFTER INSERT OR UPDATE OF status ON public.ci_pipelines FOR EACH ROW WHEN ((NOT new.imported_history)) EXECUTE FUNCTION public.enqueue_pipeline_webhook();

CREATE TRIGGER project_issue_activity AFTER INSERT OR UPDATE ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.forge_record_project_activity();

CREATE TRIGGER project_namespace BEFORE INSERT OR UPDATE OF owner, namespace_id ON public.projects
    FOR EACH ROW EXECUTE FUNCTION public.forge_project_namespace();

CREATE TRIGGER project_push_activity AFTER INSERT ON public.push_events
    FOR EACH ROW EXECUTE FUNCTION public.forge_record_project_activity();

CREATE TRIGGER project_review_activity AFTER INSERT OR UPDATE ON public.reviews
    FOR EACH ROW EXECUTE FUNCTION public.forge_record_project_activity();

CREATE TRIGGER project_route AFTER INSERT ON public.projects
    FOR EACH ROW EXECUTE FUNCTION public.forge_reserve_route();

CREATE TRIGGER project_topic_ids_after_save AFTER INSERT OR UPDATE OF topics ON public.projects FOR EACH ROW WHEN ((cardinality(new.topics) > 0)) EXECUTE FUNCTION public.register_project_topic_ids();

CREATE TRIGGER project_updated_at BEFORE UPDATE ON public.projects FOR EACH ROW WHEN ((old.* IS DISTINCT FROM new.*)) EXECUTE FUNCTION public.forge_project_updated_at();

CREATE TRIGGER project_visibility BEFORE INSERT OR UPDATE OF owner, namespace_id, visibility ON public.projects
    FOR EACH ROW EXECUTE FUNCTION public.forge_project_visibility();

CREATE TRIGGER queue_ci_schedule_owner_after_group_membership AFTER DELETE OR UPDATE OF access_level, expires_at ON public.group_members
    FOR EACH ROW EXECUTE FUNCTION public.forge_queue_ci_schedule_owner_check();

CREATE TRIGGER queue_ci_schedule_owner_after_project_membership AFTER DELETE OR UPDATE OF role, expires_at ON public.members
    FOR EACH ROW EXECUTE FUNCTION public.forge_queue_ci_schedule_owner_check();

CREATE TRIGGER queue_repository_measurement AFTER INSERT ON public.push_events
    FOR EACH ROW EXECUTE FUNCTION public.forge_queue_repository_measurement();

CREATE TRIGGER queue_wiki_measurement AFTER INSERT ON public.wiki_commits
    FOR EACH ROW EXECUTE FUNCTION public.forge_queue_repository_measurement();

CREATE TRIGGER resource_bot_group_grant BEFORE INSERT OR UPDATE OF username, namespace_id ON public.group_members
    FOR EACH ROW EXECUTE FUNCTION public.forge_resource_bot_grant();

CREATE TRIGGER resource_bot_project_grant BEFORE INSERT OR UPDATE OF username, project_id ON public.members
    FOR EACH ROW EXECUTE FUNCTION public.forge_resource_bot_grant();

CREATE TRIGGER review_activity_updated_at AFTER INSERT ON public.review_activity
    FOR EACH ROW EXECUTE FUNCTION public.forge_touch_review_activity();

CREATE TRIGGER revoke_password_reset AFTER UPDATE OF password_hash, primary_email ON public.accounts
    FOR EACH ROW EXECUTE FUNCTION public.forge_revoke_password_reset();

CREATE TRIGGER revoke_public_issue_deliveries AFTER UPDATE OF confidential ON public.issues FOR EACH ROW WHEN ((new.confidential AND (NOT old.confidential))) EXECUTE FUNCTION public.revoke_public_issue_deliveries();

CREATE TRIGGER system_hook_group_lifecycle AFTER INSERT OR DELETE OR UPDATE OF path ON public.namespaces
    FOR EACH ROW EXECUTE FUNCTION public.forge_system_group_lifecycle();

CREATE TRIGGER system_hook_group_membership AFTER INSERT OR DELETE OR UPDATE OF access_level, expires_at ON public.group_members
    FOR EACH ROW EXECUTE FUNCTION public.forge_system_membership_lifecycle();

CREATE TRIGGER system_hook_key_lifecycle AFTER INSERT OR DELETE ON public.ssh_keys
    FOR EACH ROW EXECUTE FUNCTION public.forge_system_key_lifecycle();

CREATE TRIGGER system_hook_project_lifecycle AFTER INSERT OR DELETE OR UPDATE OF ready, owner, namespace_id, archived ON public.projects
    FOR EACH ROW EXECUTE FUNCTION public.forge_system_project_lifecycle();

CREATE TRIGGER system_hook_project_membership AFTER INSERT OR DELETE OR UPDATE OF role, expires_at ON public.members
    FOR EACH ROW EXECUTE FUNCTION public.forge_system_membership_lifecycle();

CREATE TRIGGER system_hook_user_lifecycle AFTER INSERT OR DELETE OR UPDATE OF username ON public.accounts
    FOR EACH ROW EXECUTE FUNCTION public.forge_system_user_lifecycle();

CREATE TRIGGER touch_group_metadata BEFORE UPDATE ON public.namespaces
    FOR EACH ROW EXECUTE FUNCTION public.forge_touch_namespace();

CREATE TRIGGER track_issue_state BEFORE UPDATE OF is_closed, closed_at ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.bump_issue_state_version();

-- Run after track_issue_state, which computes state_version.
CREATE TRIGGER track_issue_state_time BEFORE UPDATE OF is_closed, closed_at ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.track_last_state_change();

CREATE TRIGGER unshare_group AFTER DELETE ON public.group_group_links
    FOR EACH ROW EXECUTE FUNCTION public.forge_unshare_group();

CREATE TRIGGER unshare_project AFTER DELETE ON public.project_group_links
    FOR EACH ROW EXECUTE FUNCTION public.forge_unshare_project();

ALTER TABLE public.account_avatars
    ADD CONSTRAINT account_avatars_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.account_notification_settings
    ADD CONSTRAINT account_notification_settings_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.account_passkeys
    ADD CONSTRAINT account_passkeys_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.account_password_resets
    ADD CONSTRAINT account_password_resets_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.account_personal_token_feeds
    ADD CONSTRAINT account_personal_token_feeds_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.account_scoped_notification_settings
    ADD CONSTRAINT account_scoped_notification_settings_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT account_scoped_notification_settings_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT account_scoped_notification_settings_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.account_secondary_emails
    ADD CONSTRAINT account_secondary_emails_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.account_totp
    ADD CONSTRAINT account_totp_id_fkey
        FOREIGN KEY (id)
        REFERENCES public.accounts(api_id) ON DELETE CASCADE;

ALTER TABLE public.account_totp_challenges
    ADD CONSTRAINT account_totp_challenges_account_id_fkey
        FOREIGN KEY (account_id)
        REFERENCES public.account_totp(id) ON DELETE CASCADE;

ALTER TABLE public.badges
    ADD CONSTRAINT badges_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT badges_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.board_issue_positions
    ADD CONSTRAINT board_issue_positions_board_id_fkey
        FOREIGN KEY (board_id)
        REFERENCES public.project_boards(id) ON DELETE CASCADE,
    ADD CONSTRAINT board_issue_positions_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.board_visits
    ADD CONSTRAINT board_visits_board_id_fkey
        FOREIGN KEY (board_id)
        REFERENCES public.project_boards(id) ON DELETE CASCADE,
    ADD CONSTRAINT board_visits_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.browser_remember_tokens
    ADD CONSTRAINT browser_remember_tokens_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.browser_sessions
    ADD CONSTRAINT browser_sessions_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.ci_catalog_projects
    ADD CONSTRAINT ci_catalog_projects_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_catalog_versions
    ADD CONSTRAINT ci_catalog_versions_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.ci_catalog_projects(project_id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_catalog_versions_project_id_release_id_fkey
        FOREIGN KEY (project_id, release_id)
        REFERENCES public.project_releases(project_id, id) ON DELETE CASCADE;

ALTER TABLE public.ci_deployment_counters
    ADD CONSTRAINT ci_deployment_counters_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_deployments
    ADD CONSTRAINT ci_deployments_api_actor_fkey
        FOREIGN KEY (api_actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT ci_deployments_environment_id_fkey
        FOREIGN KEY (environment_id)
        REFERENCES public.ci_environments(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_deployments_job_id_fkey
        FOREIGN KEY (job_id)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_deployments_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_environment_stop_requests
    ADD CONSTRAINT ci_environment_stop_requests_environment_id_fkey
        FOREIGN KEY (environment_id)
        REFERENCES public.ci_environments(id) ON DELETE CASCADE;

ALTER TABLE public.ci_environments
    ADD CONSTRAINT ci_environments_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_external_statuses
    ADD CONSTRAINT ci_external_statuses_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT ci_external_statuses_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE CASCADE;

ALTER TABLE public.ci_freeze_periods
    ADD CONSTRAINT ci_freeze_periods_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_group_variables
    ADD CONSTRAINT ci_group_variables_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE;

ALTER TABLE public.ci_job_artifacts
    ADD CONSTRAINT ci_job_artifacts_job_id_fkey
        FOREIGN KEY (job_id)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE;

ALTER TABLE public.ci_job_cross_artifact_sources
    ADD CONSTRAINT ci_job_cross_artifact_sources_consumer_fkey
        FOREIGN KEY (consumer)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_job_cross_artifact_sources_producer_fkey
        FOREIGN KEY (producer)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE;

ALTER TABLE public.ci_job_dotenv_reports
    ADD CONSTRAINT ci_job_dotenv_reports_job_id_fkey
        FOREIGN KEY (job_id)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE;

ALTER TABLE public.ci_job_token_group_allowlist
    ADD CONSTRAINT ci_job_token_group_allowlist_destination_id_fkey
        FOREIGN KEY (destination_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_job_token_group_allowlist_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE;

ALTER TABLE public.ci_job_token_project_allowlist
    ADD CONSTRAINT ci_job_token_project_allowlist_destination_id_fkey
        FOREIGN KEY (destination_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_job_token_project_allowlist_job_project_id_fkey
        FOREIGN KEY (job_project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_job_triggered_pipelines
    ADD CONSTRAINT ci_job_triggered_pipelines_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_job_triggered_pipelines_source_job_id_fkey
        FOREIGN KEY (source_job_id)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE;

ALTER TABLE public.ci_jobs
    ADD CONSTRAINT ci_jobs_downstream_pipeline_id_fkey
        FOREIGN KEY (downstream_pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE SET NULL,
    ADD CONSTRAINT ci_jobs_environment_id_fkey
        FOREIGN KEY (environment_id)
        REFERENCES public.ci_environments(id) ON DELETE SET NULL,
    ADD CONSTRAINT ci_jobs_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_jobs_resource_group_id_fkey
        FOREIGN KEY (resource_group_id)
        REFERENCES public.ci_resource_groups(id) ON DELETE SET NULL,
    ADD CONSTRAINT ci_jobs_retry_actor_fkey
        FOREIGN KEY (retry_actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT ci_jobs_runner_id_fkey
        FOREIGN KEY (runner_id)
        REFERENCES public.ci_project_runners(id) ON DELETE SET NULL;

ALTER TABLE public.ci_junit_failures
    ADD CONSTRAINT ci_junit_failures_job_id_fkey
        FOREIGN KEY (job_id)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_junit_failures_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_junit_history_queue
    ADD CONSTRAINT ci_junit_history_queue_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE CASCADE;

ALTER TABLE public.ci_manual_job_variables
    ADD CONSTRAINT ci_manual_job_variables_job_id_fkey
        FOREIGN KEY (job_id)
        REFERENCES public.ci_jobs(id) ON DELETE CASCADE;

ALTER TABLE public.ci_merge_request_pipeline_requests
    ADD CONSTRAINT ci_merge_request_pipeline_requests_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT ci_merge_request_pipeline_requests_merge_request_id_fkey
        FOREIGN KEY (merge_request_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_merge_request_pipeline_requests_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE SET NULL,
    ADD CONSTRAINT ci_merge_request_pipeline_requests_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_merge_request_pipeline_requests_target_project_id_fkey
        FOREIGN KEY (target_project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipeline_counters
    ADD CONSTRAINT ci_pipeline_counters_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipeline_schedule_plays
    ADD CONSTRAINT ci_pipeline_schedule_plays_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT ci_pipeline_schedule_plays_schedule_id_fkey
        FOREIGN KEY (schedule_id)
        REFERENCES public.ci_pipeline_schedules(id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipeline_schedule_variables
    ADD CONSTRAINT ci_pipeline_schedule_variables_schedule_id_fkey
        FOREIGN KEY (schedule_id)
        REFERENCES public.ci_pipeline_schedules(id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipeline_schedules
    ADD CONSTRAINT ci_pipeline_schedules_owner_fkey
        FOREIGN KEY (owner)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT ci_pipeline_schedules_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipeline_triggers
    ADD CONSTRAINT ci_pipeline_triggers_owner_fkey
        FOREIGN KEY (owner)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT ci_pipeline_triggers_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipeline_variables
    ADD CONSTRAINT ci_pipeline_variables_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE CASCADE;

ALTER TABLE public.ci_pipelines
    ADD CONSTRAINT ci_pipelines_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT ci_pipelines_merge_request_id_fkey
        FOREIGN KEY (merge_request_id)
        REFERENCES public.reviews(id) ON DELETE SET NULL,
    ADD CONSTRAINT ci_pipelines_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT ci_pipelines_project_id_trigger_id_fkey
        FOREIGN KEY (project_id, trigger_id)
        REFERENCES public.ci_pipeline_triggers(project_id, id) ON DELETE SET NULL (trigger_id),
    ADD CONSTRAINT ci_pipelines_push_receipt_fkey
        FOREIGN KEY (push_receipt)
        REFERENCES public.push_events(receipt),
    ADD CONSTRAINT ci_pipelines_schedule_id_fkey
        FOREIGN KEY (schedule_id)
        REFERENCES public.ci_pipeline_schedules(id) ON DELETE SET NULL;

ALTER TABLE public.ci_project_runners
    ADD CONSTRAINT ci_project_runners_creator_fkey
        FOREIGN KEY (creator)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT ci_project_runners_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_project_variables
    ADD CONSTRAINT ci_project_variables_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_resource_groups
    ADD CONSTRAINT ci_resource_groups_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ci_runner_managers
    ADD CONSTRAINT ci_runner_managers_runner_id_fkey
        FOREIGN KEY (runner_id)
        REFERENCES public.ci_project_runners(id) ON DELETE CASCADE;

ALTER TABLE public.ci_schedule_owner_checks
    ADD CONSTRAINT ci_schedule_owner_checks_owner_fkey
        FOREIGN KEY (owner)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.ci_secure_files
    ADD CONSTRAINT ci_secure_files_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.collapsed_board_lists
    ADD CONSTRAINT collapsed_board_lists_list_id_fkey
        FOREIGN KEY (list_id)
        REFERENCES public.project_board_lists(id) ON DELETE CASCADE,
    ADD CONSTRAINT collapsed_board_lists_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.commit_comments
    ADD CONSTRAINT commit_comments_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT commit_comments_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.container_registry_cleanups
    ADD CONSTRAINT container_registry_cleanups_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    ADD CONSTRAINT container_registry_cleanups_repository_id_fkey
        FOREIGN KEY (repository_id)
        REFERENCES public.container_registry_repositories(id) ON DELETE CASCADE;

ALTER TABLE public.container_registry_expiration_policies
    ADD CONSTRAINT container_registry_expiration_policies_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.container_registry_repositories
    ADD CONSTRAINT container_registry_repositories_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.container_registry_tag_rules
    ADD CONSTRAINT container_registry_tag_rules_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.custom_emoji
    ADD CONSTRAINT custom_emoji_creator_fkey
        FOREIGN KEY (creator)
        REFERENCES public.accounts(username) ON DELETE SET NULL,
    ADD CONSTRAINT custom_emoji_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE;

ALTER TABLE public.deploy_tokens
    ADD CONSTRAINT deploy_tokens_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT deploy_tokens_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.feature_flag_scopes
    ADD CONSTRAINT feature_flag_scopes_strategy_id_fkey
        FOREIGN KEY (strategy_id)
        REFERENCES public.feature_flag_strategies(id) ON DELETE CASCADE;

ALTER TABLE public.feature_flag_strategies
    ADD CONSTRAINT feature_flag_strategies_project_id_flag_id_fkey
        FOREIGN KEY (project_id, flag_id)
        REFERENCES public.project_feature_flags(project_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT feature_flag_strategies_project_id_user_list_id_fkey
        FOREIGN KEY (project_id, user_list_id)
        REFERENCES public.feature_flag_user_lists(project_id, id);

ALTER TABLE public.feature_flag_user_list_counters
    ADD CONSTRAINT feature_flag_user_list_counters_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.feature_flag_user_lists
    ADD CONSTRAINT feature_flag_user_lists_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.generic_package_files
    ADD CONSTRAINT generic_package_files_package_id_fkey
        FOREIGN KEY (package_id)
        REFERENCES public.generic_packages(id) ON DELETE CASCADE,
    ADD CONSTRAINT generic_package_files_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE SET NULL;

ALTER TABLE public.generic_packages
    ADD CONSTRAINT generic_packages_creator_fkey
        FOREIGN KEY (creator)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT generic_packages_latest_pipeline_id_fkey
        FOREIGN KEY (latest_pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE SET NULL,
    ADD CONSTRAINT generic_packages_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_account_imports
    ADD CONSTRAINT gitlab_account_imports_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.gitlab_ci_pipeline_imports
    ADD CONSTRAINT gitlab_ci_pipeline_imports_pipeline_id_fkey
        FOREIGN KEY (pipeline_id)
        REFERENCES public.ci_pipelines(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_ci_pipeline_imports_source_project_fkey
        FOREIGN KEY (source_project)
        REFERENCES public.gitlab_repository_import_projects(source_id);

ALTER TABLE public.gitlab_ci_schedule_imports
    ADD CONSTRAINT gitlab_ci_schedule_imports_schedule_id_fkey
        FOREIGN KEY (schedule_id)
        REFERENCES public.ci_pipeline_schedules(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_ci_schedule_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_ci_variable_imports
    ADD CONSTRAINT gitlab_ci_variable_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_ci_variable_imports_variable_id_fkey
        FOREIGN KEY (variable_id)
        REFERENCES public.ci_project_variables(id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_deploy_key_grant_imports
    ADD CONSTRAINT gitlab_deploy_key_grant_impor_source_instance_source_proje_fkey
        FOREIGN KEY (source_instance, source_project)
        REFERENCES public.gitlab_deploy_key_import_projects(source_instance, source_project),
    ADD CONSTRAINT gitlab_deploy_key_grant_imports_source_instance_source_key_fkey
        FOREIGN KEY (source_instance, source_key)
        REFERENCES public.gitlab_deploy_key_imports(source_instance, source_key);

ALTER TABLE public.gitlab_deploy_key_import_projects
    ADD CONSTRAINT gitlab_deploy_key_import_projects_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_deploy_key_imports
    ADD CONSTRAINT gitlab_deploy_key_imports_key_id_fkey
        FOREIGN KEY (key_id)
        REFERENCES public.ssh_keys(id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_fork_imports
    ADD CONSTRAINT gitlab_fork_imports_parent_id_fkey
        FOREIGN KEY (parent_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_fork_imports_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_generic_package_file_imports
    ADD CONSTRAINT gitlab_generic_package_file_i_target_project_source_instan_fkey
        FOREIGN KEY (target_project, source_instance, source_project, source_package)
        REFERENCES public.gitlab_generic_package_imports(target_project, source_instance, source_project, source_package) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_generic_package_file_imports_file_id_fkey
        FOREIGN KEY (file_id)
        REFERENCES public.generic_package_files(id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_generic_package_imports
    ADD CONSTRAINT gitlab_generic_package_imports_package_id_fkey
        FOREIGN KEY (package_id)
        REFERENCES public.generic_packages(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_generic_package_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_group_imports
    ADD CONSTRAINT gitlab_group_imports_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_group_nodes
    ADD CONSTRAINT gitlab_group_nodes_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_group_nodes_root_namespace_id_fkey
        FOREIGN KEY (root_namespace_id)
        REFERENCES public.gitlab_group_imports(namespace_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_issue_imports
    ADD CONSTRAINT gitlab_issue_imports_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_issue_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_issue_note_imports
    ADD CONSTRAINT gitlab_issue_note_imports_note_id_fkey
        FOREIGN KEY (note_id)
        REFERENCES public.issue_notes(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_issue_note_imports_target_project_source_project_so_fkey
        FOREIGN KEY (target_project, source_project, source_issue)
        REFERENCES public.gitlab_issue_imports(target_project, source_project, source_issue) ON DELETE CASCADE;

ALTER TABLE public.gitlab_label_imports
    ADD CONSTRAINT gitlab_label_imports_label_id_fkey
        FOREIGN KEY (label_id)
        REFERENCES public.project_labels(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_label_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_member_imports
    ADD CONSTRAINT gitlab_member_imports_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_member_imports_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_member_imports_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.gitlab_milestone_imports
    ADD CONSTRAINT gitlab_milestone_imports_milestone_id_fkey
        FOREIGN KEY (milestone_id)
        REFERENCES public.project_milestones(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_milestone_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_project_merge_settings
    ADD CONSTRAINT gitlab_project_merge_settings_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_project_policy_imports
    ADD CONSTRAINT gitlab_project_policy_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_project_webhook_imports
    ADD CONSTRAINT gitlab_project_webhook_imports_target_hook_fkey
        FOREIGN KEY (target_hook)
        REFERENCES public.project_webhooks(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_project_webhook_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_release_imports
    ADD CONSTRAINT gitlab_release_imports_release_id_fkey
        FOREIGN KEY (release_id)
        REFERENCES public.project_releases(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_release_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_repository_import_projects
    ADD CONSTRAINT gitlab_repository_import_projects_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_review_approvals
    ADD CONSTRAINT gitlab_review_approvals_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_review_approvals_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.gitlab_review_closures
    ADD CONSTRAINT gitlab_review_closures_event_id_fkey
        FOREIGN KEY (event_id)
        REFERENCES public.resource_events(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_review_closures_target_project_source_project_sourc_fkey
        FOREIGN KEY (target_project, source_project, source_review)
        REFERENCES public.gitlab_review_imports(target_project, source_project, source_review) ON DELETE CASCADE;

ALTER TABLE public.gitlab_review_external_diffs
    ADD CONSTRAINT gitlab_review_external_diffs_version_id_fkey
        FOREIGN KEY (version_id)
        REFERENCES public.review_diff_versions(id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_review_history
    ADD CONSTRAINT gitlab_review_history_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_review_imports
    ADD CONSTRAINT gitlab_review_imports_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_review_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.gitlab_review_note_imports
    ADD CONSTRAINT gitlab_review_note_imports_comment_id_fkey
        FOREIGN KEY (comment_id)
        REFERENCES public.review_comments(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_review_note_imports_target_project_source_project_s_fkey
        FOREIGN KEY (target_project, source_project, source_review)
        REFERENCES public.gitlab_review_imports(target_project, source_project, source_review) ON DELETE CASCADE;

ALTER TABLE public.gitlab_ssh_key_imports
    ADD CONSTRAINT gitlab_ssh_key_imports_key_id_fkey
        FOREIGN KEY (key_id)
        REFERENCES public.ssh_keys(id) ON DELETE SET NULL,
    ADD CONSTRAINT gitlab_ssh_key_imports_source_instance_source_user_fkey
        FOREIGN KEY (source_instance, source_user)
        REFERENCES public.gitlab_account_imports(source_instance, source_user);

ALTER TABLE public.gitlab_upload_imports
    ADD CONSTRAINT gitlab_upload_imports_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT gitlab_upload_imports_upload_id_fkey
        FOREIGN KEY (upload_id)
        REFERENCES public.project_uploads(id) ON DELETE SET NULL;

ALTER TABLE public.gitlab_wiki_imports
    ADD CONSTRAINT gitlab_wiki_imports_target_project_fkey
        FOREIGN KEY (target_project)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.group_group_links
    ADD CONSTRAINT group_group_links_invited_id_fkey
        FOREIGN KEY (invited_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT group_group_links_source_id_fkey
        FOREIGN KEY (source_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE;

ALTER TABLE public.group_members
    ADD CONSTRAINT group_members_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT group_members_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.group_milestone_counters
    ADD CONSTRAINT group_milestone_counters_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE;

ALTER TABLE public.group_transfer_requests
    ADD CONSTRAINT group_transfer_requests_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT group_transfer_requests_requested_by_fkey
        FOREIGN KEY (requested_by)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.incoming_note_messages
    ADD CONSTRAINT incoming_note_messages_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.integration_deliveries
    ADD CONSTRAINT integration_deliveries_integration_id_fkey
        FOREIGN KEY (integration_id)
        REFERENCES public.integrations(id) ON DELETE CASCADE,
    ADD CONSTRAINT integration_deliveries_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.integration_hook_logs
    ADD CONSTRAINT integration_hook_logs_integration_id_fkey
        FOREIGN KEY (integration_id)
        REFERENCES public.integrations(id) ON DELETE CASCADE,
    ADD CONSTRAINT integration_hook_logs_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.integrations
    ADD CONSTRAINT integrations_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT integrations_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.issue_assignees
    ADD CONSTRAINT issue_assignees_member_name_fkey
        FOREIGN KEY (member_name)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issue_assignees_owner_name_fkey
        FOREIGN KEY (owner_name)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issue_assignees_project_id_issue_iid_fkey
        FOREIGN KEY (project_id, issue_iid)
        REFERENCES public.issues(project_id, iid) ON DELETE CASCADE;

ALTER TABLE public.issue_awards
    ADD CONSTRAINT issue_awards_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.issue_counters
    ADD CONSTRAINT issue_counters_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.issue_design_actions
    ADD CONSTRAINT issue_design_actions_issue_id_design_id_fkey
        FOREIGN KEY (issue_id, design_id)
        REFERENCES public.issue_designs(issue_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_design_actions_issue_id_version_id_fkey
        FOREIGN KEY (issue_id, version_id)
        REFERENCES public.issue_design_versions(issue_id, id) ON DELETE CASCADE;

ALTER TABLE public.issue_design_discussions
    ADD CONSTRAINT issue_design_discussions_issue_id_design_id_fkey
        FOREIGN KEY (issue_id, design_id)
        REFERENCES public.issue_designs(issue_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_design_discussions_issue_id_version_id_fkey
        FOREIGN KEY (issue_id, version_id)
        REFERENCES public.issue_design_versions(issue_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_design_discussions_resolved_by_fkey
        FOREIGN KEY (resolved_by)
        REFERENCES public.accounts(username) ON UPDATE CASCADE;

ALTER TABLE public.issue_design_notes
    ADD CONSTRAINT issue_design_notes_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON UPDATE CASCADE,
    ADD CONSTRAINT issue_design_notes_discussion_id_fkey
        FOREIGN KEY (discussion_id)
        REFERENCES public.issue_design_discussions(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_design_notes_editor_fkey
        FOREIGN KEY (editor)
        REFERENCES public.accounts(username) ON UPDATE CASCADE;

ALTER TABLE public.issue_design_versions
    ADD CONSTRAINT issue_design_versions_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON UPDATE CASCADE,
    ADD CONSTRAINT issue_design_versions_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issue_designs
    ADD CONSTRAINT issue_designs_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issue_edit_events
    ADD CONSTRAINT issue_edit_events_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issue_edit_events_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issue_email_participants
    ADD CONSTRAINT issue_email_participants_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issue_labels
    ADD CONSTRAINT issue_labels_label_id_fkey
        FOREIGN KEY (label_id)
        REFERENCES public.project_labels(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_labels_project_id_issue_iid_fkey
        FOREIGN KEY (project_id, issue_iid)
        REFERENCES public.issues(project_id, iid) ON DELETE CASCADE;

ALTER TABLE public.issue_links
    ADD CONSTRAINT issue_links_source_id_fkey
        FOREIGN KEY (source_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_links_target_id_fkey
        FOREIGN KEY (target_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issue_note_awards
    ADD CONSTRAINT issue_note_awards_note_id_fkey
        FOREIGN KEY (note_id)
        REFERENCES public.issue_notes(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_note_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.issue_notes
    ADD CONSTRAINT issue_notes_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issue_notes_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_notes_last_edited_by_id_fkey
        FOREIGN KEY (last_edited_by_id)
        REFERENCES public.accounts(api_id) ON DELETE SET NULL,
    ADD CONSTRAINT issue_notes_resolved_by_fkey
        FOREIGN KEY (resolved_by)
        REFERENCES public.accounts(username);

ALTER TABLE public.issue_review_mentions
    ADD CONSTRAINT issue_review_mentions_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issue_review_mentions_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT issue_review_mentions_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.issue_state_events
    ADD CONSTRAINT issue_state_events_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issue_state_events_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issue_zoom_meetings
    ADD CONSTRAINT issue_zoom_meetings_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.issues
    ADD CONSTRAINT issues_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issues_author_id_fkey
        FOREIGN KEY (author_id)
        REFERENCES public.accounts(api_id),
    ADD CONSTRAINT issues_closed_by_fkey
        FOREIGN KEY (closed_by)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT issues_milestone_id_fkey
        FOREIGN KEY (milestone_id)
        REFERENCES public.project_milestones(id) ON DELETE SET NULL,
    ADD CONSTRAINT issues_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.label_subscriptions
    ADD CONSTRAINT label_subscriptions_label_id_fkey
        FOREIGN KEY (label_id)
        REFERENCES public.project_labels(id) ON DELETE CASCADE,
    ADD CONSTRAINT label_subscriptions_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT label_subscriptions_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.mattermost_command_accounts
    ADD CONSTRAINT mattermost_command_accounts_integration_id_fkey
        FOREIGN KEY (integration_id)
        REFERENCES public.integrations(id) ON DELETE CASCADE,
    ADD CONSTRAINT mattermost_command_accounts_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT mattermost_command_accounts_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.members
    ADD CONSTRAINT members_created_by_id_fkey
        FOREIGN KEY (created_by_id)
        REFERENCES public.accounts(api_id) ON DELETE SET NULL,
    ADD CONSTRAINT members_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT members_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.membership_invitations
    ADD CONSTRAINT membership_invitations_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT membership_invitations_invited_by_fkey
        FOREIGN KEY (invited_by)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT membership_invitations_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.membership_requests
    ADD CONSTRAINT membership_requests_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT membership_requests_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT membership_requests_user_id_fkey
        FOREIGN KEY (user_id)
        REFERENCES public.accounts(api_id) ON DELETE CASCADE;

ALTER TABLE public.merge_closing_links
    ADD CONSTRAINT merge_closing_links_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT merge_closing_links_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.merge_issue_jobs
    ADD CONSTRAINT merge_issue_jobs_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT merge_issue_jobs_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.merge_issue_targets
    ADD CONSTRAINT merge_issue_targets_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT merge_issue_targets_job_id_fkey
        FOREIGN KEY (job_id)
        REFERENCES public.merge_issue_jobs(id) ON DELETE CASCADE;

ALTER TABLE public.migration_checkpoints
    ADD CONSTRAINT migration_checkpoints_source_instance_fkey
        FOREIGN KEY (source_instance)
        REFERENCES public.migration_runs(source_instance) ON DELETE CASCADE;

ALTER TABLE public.milestone_counters
    ADD CONSTRAINT milestone_counters_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.namespace_package_settings
    ADD CONSTRAINT namespace_package_settings_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT namespace_package_settings_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.namespace_routes
    ADD CONSTRAINT namespace_routes_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT namespace_routes_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.namespaces
    ADD CONSTRAINT namespaces_deletion_marked_by_fkey
        FOREIGN KEY (deletion_marked_by)
        REFERENCES public.accounts(username) ON DELETE SET NULL,
    ADD CONSTRAINT namespaces_parent_id_fkey
        FOREIGN KEY (parent_id)
        REFERENCES public.namespaces(id),
    ADD CONSTRAINT namespaces_personal_owner_fkey
        FOREIGN KEY (personal_owner)
        REFERENCES public.accounts(username);

ALTER TABLE public.navigation_namespace_visits
    ADD CONSTRAINT navigation_namespace_visits_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT navigation_project_visits_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT navigation_project_visits_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.navigation_pins
    ADD CONSTRAINT navigation_pins_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT notification_deliveries_issue_note_id_fkey
        FOREIGN KEY (issue_note_id)
        REFERENCES public.issue_notes(id) ON DELETE CASCADE,
    ADD CONSTRAINT notification_deliveries_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT notification_deliveries_project_id_issue_iid_fkey
        FOREIGN KEY (project_id, issue_iid)
        REFERENCES public.issues(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT notification_deliveries_project_id_review_iid_fkey
        FOREIGN KEY (project_id, review_iid)
        REFERENCES public.reviews(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT notification_deliveries_review_note_id_fkey
        FOREIGN KEY (review_note_id)
        REFERENCES public.review_comments(id) ON DELETE CASCADE,
    ADD CONSTRAINT notification_deliveries_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.npm_package_tags
    ADD CONSTRAINT npm_package_tags_package_id_fkey
        FOREIGN KEY (package_id)
        REFERENCES public.generic_packages(id) ON DELETE CASCADE,
    ADD CONSTRAINT npm_package_tags_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.oauth_authorization_codes
    ADD CONSTRAINT oauth_authorization_codes_application_id_fkey
        FOREIGN KEY (application_id)
        REFERENCES public.oauth_applications(id) ON DELETE CASCADE,
    ADD CONSTRAINT oauth_authorization_codes_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.oauth_grants
    ADD CONSTRAINT oauth_grants_application_id_fkey
        FOREIGN KEY (application_id)
        REFERENCES public.oauth_applications(id) ON DELETE CASCADE,
    ADD CONSTRAINT oauth_grants_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.package_protection_rules
    ADD CONSTRAINT package_protection_rules_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.pages_deployments
    ADD CONSTRAINT pages_deployments_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.pages_files
    ADD CONSTRAINT pages_files_deployment_id_fkey
        FOREIGN KEY (deployment_id)
        REFERENCES public.pages_deployments(id) ON DELETE CASCADE;

ALTER TABLE public.pages_sessions
    ADD CONSTRAINT pages_sessions_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT pages_sessions_session_digest_fkey
        FOREIGN KEY (session_digest)
        REFERENCES public.browser_sessions(digest) ON DELETE CASCADE;

ALTER TABLE public.personal_access_tokens
    ADD CONSTRAINT personal_access_tokens_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.personal_todos
    ADD CONSTRAINT personal_todos_author_name_fkey
        FOREIGN KEY (author_name)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT personal_todos_issue_note_id_fkey
        FOREIGN KEY (issue_note_id)
        REFERENCES public.issue_notes(id) ON DELETE CASCADE,
    ADD CONSTRAINT personal_todos_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT personal_todos_project_id_issue_iid_fkey
        FOREIGN KEY (project_id, issue_iid)
        REFERENCES public.issues(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT personal_todos_project_id_review_iid_fkey
        FOREIGN KEY (project_id, review_iid)
        REFERENCES public.reviews(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT personal_todos_review_note_id_fkey
        FOREIGN KEY (review_note_id)
        REFERENCES public.review_comments(id) ON DELETE CASCADE,
    ADD CONSTRAINT personal_todos_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.pipeline_webhook_deliveries
    ADD CONSTRAINT pipeline_webhook_deliveries_hook_id_fkey
        FOREIGN KEY (hook_id)
        REFERENCES public.project_webhooks(id) ON DELETE CASCADE;

ALTER TABLE public.project_avatars
    ADD CONSTRAINT project_avatars_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_board_lists
    ADD CONSTRAINT project_board_lists_group_id_board_id_fkey
        FOREIGN KEY (group_id, board_id)
        REFERENCES public.project_boards(group_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT project_board_lists_label_id_fkey
        FOREIGN KEY (label_id)
        REFERENCES public.project_labels(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_board_lists_project_id_board_id_fkey
        FOREIGN KEY (project_id, board_id)
        REFERENCES public.project_boards(project_id, id) ON DELETE CASCADE;

ALTER TABLE public.project_boards
    ADD CONSTRAINT project_boards_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_boards_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_daily_fetches
    ADD CONSTRAINT project_daily_fetches_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_deploy_keys
    ADD CONSTRAINT project_deploy_keys_key_id_fkey
        FOREIGN KEY (key_id)
        REFERENCES public.ssh_keys(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_deploy_keys_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_design_bundles
    ADD CONSTRAINT project_design_bundles_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_export_requests
    ADD CONSTRAINT project_export_requests_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT project_export_requests_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_exports
    ADD CONSTRAINT project_exports_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT project_exports_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_feature_flags
    ADD CONSTRAINT project_feature_flags_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_forks
    ADD CONSTRAINT project_forks_creator_fkey
        FOREIGN KEY (creator)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT project_forks_parent_id_fkey
        FOREIGN KEY (parent_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT project_forks_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_group_links
    ADD CONSTRAINT project_group_links_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_group_links_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_labels
    ADD CONSTRAINT project_labels_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_labels_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_milestones
    ADD CONSTRAINT project_milestones_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_milestones_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_redirects
    ADD CONSTRAINT project_redirects_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_releases
    ADD CONSTRAINT project_releases_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT project_releases_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_repository_health
    ADD CONSTRAINT project_repository_health_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_repository_tasks
    ADD CONSTRAINT project_repository_tasks_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_repository_usage
    ADD CONSTRAINT project_repository_usage_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_stars
    ADD CONSTRAINT project_stars_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT project_stars_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.project_upload_chunks
    ADD CONSTRAINT project_upload_chunks_upload_id_fkey
        FOREIGN KEY (upload_id)
        REFERENCES public.project_uploads(id) ON DELETE CASCADE;

ALTER TABLE public.project_uploads
    ADD CONSTRAINT project_uploads_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_uploads_internal_issue_id_fkey
        FOREIGN KEY (internal_issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT project_uploads_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT project_uploads_uploaded_by_fkey
        FOREIGN KEY (uploaded_by)
        REFERENCES public.accounts(username) ON DELETE SET NULL;

ALTER TABLE public.project_webhook_events
    ADD CONSTRAINT project_webhook_events_hook_id_fkey
        FOREIGN KEY (hook_id)
        REFERENCES public.project_webhooks(id) ON DELETE CASCADE;

ALTER TABLE public.project_webhook_resend_limits
    ADD CONSTRAINT project_webhook_resend_limits_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT project_webhook_resend_limits_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.project_webhooks
    ADD CONSTRAINT project_webhooks_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.projects
    ADD CONSTRAINT projects_deletion_marked_by_fkey
        FOREIGN KEY (deletion_marked_by)
        REFERENCES public.accounts(username) ON DELETE SET NULL,
    ADD CONSTRAINT projects_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id),
    ADD CONSTRAINT projects_owner_fkey
        FOREIGN KEY (owner)
        REFERENCES public.namespaces(full_path) ON UPDATE CASCADE;

ALTER TABLE public.push_events
    ADD CONSTRAINT push_events_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT push_events_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.recently_viewed_items
    ADD CONSTRAINT recently_viewed_items_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT recently_viewed_items_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.release_links
    ADD CONSTRAINT release_links_release_id_fkey
        FOREIGN KEY (release_id)
        REFERENCES public.project_releases(id) ON DELETE CASCADE;

ALTER TABLE public.release_milestones
    ADD CONSTRAINT release_milestones_milestone_id_fkey
        FOREIGN KEY (milestone_id)
        REFERENCES public.project_milestones(id) ON DELETE CASCADE,
    ADD CONSTRAINT release_milestones_project_id_release_id_fkey
        FOREIGN KEY (project_id, release_id)
        REFERENCES public.project_releases(project_id, id) ON DELETE CASCADE;

ALTER TABLE public.release_pin_journal
    ADD CONSTRAINT release_pin_journal_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.resource_events
    ADD CONSTRAINT resource_events_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON UPDATE CASCADE,
    ADD CONSTRAINT resource_events_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT resource_events_label_id_fkey
        FOREIGN KEY (label_id)
        REFERENCES public.project_labels(id) ON DELETE SET NULL,
    ADD CONSTRAINT resource_events_milestone_id_fkey
        FOREIGN KEY (milestone_id)
        REFERENCES public.project_milestones(id) ON DELETE SET NULL,
    ADD CONSTRAINT resource_events_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(api_id) ON DELETE CASCADE;

ALTER TABLE public.resource_token_bots
    ADD CONSTRAINT resource_token_bots_namespace_id_fkey
        FOREIGN KEY (namespace_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT resource_token_bots_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT resource_token_bots_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.review_activity
    ADD CONSTRAINT review_activity_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT review_activity_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_approvals
    ADD CONSTRAINT review_approvals_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_approvals_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.review_assignees
    ADD CONSTRAINT review_assignees_member_name_fkey
        FOREIGN KEY (member_name)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT review_assignees_owner_name_fkey
        FOREIGN KEY (owner_name)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT review_assignees_project_id_review_iid_fkey
        FOREIGN KEY (project_id, review_iid)
        REFERENCES public.reviews(project_id, iid) ON DELETE CASCADE;

ALTER TABLE public.review_awards
    ADD CONSTRAINT review_awards_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(api_id) ON DELETE CASCADE,
    ADD CONSTRAINT review_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.review_closing_candidates
    ADD CONSTRAINT review_closing_candidates_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_closing_candidates_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_comment_drafts
    ADD CONSTRAINT review_comment_drafts_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT review_comment_drafts_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_comments
    ADD CONSTRAINT review_comments_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT review_comments_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_comments_review_id_thread_id_fkey
        FOREIGN KEY (review_id, thread_id)
        REFERENCES public.review_threads(review_id, id);

ALTER TABLE public.review_context_commits
    ADD CONSTRAINT review_context_commits_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_counters
    ADD CONSTRAINT review_counters_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.review_diff_versions
    ADD CONSTRAINT review_diff_versions_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_labels
    ADD CONSTRAINT review_labels_label_id_fkey
        FOREIGN KEY (label_id)
        REFERENCES public.project_labels(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_labels_project_id_review_iid_fkey
        FOREIGN KEY (project_id, review_iid)
        REFERENCES public.reviews(project_id, iid) ON DELETE CASCADE;

ALTER TABLE public.review_note_awards
    ADD CONSTRAINT review_note_awards_note_id_fkey
        FOREIGN KEY (note_id)
        REFERENCES public.review_comments(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_note_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.review_rebases
    ADD CONSTRAINT review_rebases_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    ADD CONSTRAINT review_rebases_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_reviewers
    ADD CONSTRAINT review_reviewers_project_id_review_iid_fkey
        FOREIGN KEY (project_id, review_iid)
        REFERENCES public.reviews(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT review_reviewers_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.review_sources
    ADD CONSTRAINT review_sources_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_sources_source_project_id_fkey
        FOREIGN KEY (source_project_id)
        REFERENCES public.projects(storage_id);

ALTER TABLE public.review_threads
    ADD CONSTRAINT review_threads_resolved_by_fkey
        FOREIGN KEY (resolved_by)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT review_threads_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.review_work_items
    ADD CONSTRAINT review_work_items_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT review_work_items_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.reviews
    ADD CONSTRAINT reviews_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT reviews_last_edited_by_id_fkey
        FOREIGN KEY (last_edited_by_id)
        REFERENCES public.accounts(api_id) ON DELETE SET NULL,
    ADD CONSTRAINT reviews_milestone_id_fkey
        FOREIGN KEY (milestone_id)
        REFERENCES public.project_milestones(id) ON DELETE SET NULL,
    ADD CONSTRAINT reviews_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT reviews_updated_by_id_fkey
        FOREIGN KEY (updated_by_id)
        REFERENCES public.accounts(api_id) ON DELETE SET NULL;

ALTER TABLE public.snippet_awards
    ADD CONSTRAINT snippet_awards_snippet_id_fkey
        FOREIGN KEY (snippet_id)
        REFERENCES public.snippets(id) ON DELETE CASCADE,
    ADD CONSTRAINT snippet_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.snippet_note_awards
    ADD CONSTRAINT snippet_note_awards_note_id_fkey
        FOREIGN KEY (note_id)
        REFERENCES public.snippet_notes(id) ON DELETE CASCADE,
    ADD CONSTRAINT snippet_note_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.snippet_notes
    ADD CONSTRAINT snippet_notes_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON UPDATE CASCADE,
    ADD CONSTRAINT snippet_notes_snippet_id_fkey
        FOREIGN KEY (snippet_id)
        REFERENCES public.snippets(id) ON DELETE CASCADE;

ALTER TABLE public.snippets
    ADD CONSTRAINT personal_snippets_owner_fkey
        FOREIGN KEY (owner)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    ADD CONSTRAINT snippets_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.ssh_keys
    ADD CONSTRAINT ssh_keys_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username);

ALTER TABLE public.system_webhook_deliveries
    ADD CONSTRAINT system_webhook_deliveries_hook_id_fkey
        FOREIGN KEY (hook_id)
        REFERENCES public.system_webhooks(id) ON DELETE CASCADE;

ALTER TABLE public.system_webhook_events
    ADD CONSTRAINT system_webhook_events_hook_id_fkey
        FOREIGN KEY (hook_id)
        REFERENCES public.system_webhooks(id) ON DELETE CASCADE;

ALTER TABLE public.system_webhook_rate_limits
    ADD CONSTRAINT system_webhook_rate_limits_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.thread_subscriptions
    ADD CONSTRAINT thread_subscriptions_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT thread_subscriptions_project_id_issue_iid_fkey
        FOREIGN KEY (project_id, issue_iid)
        REFERENCES public.issues(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT thread_subscriptions_project_id_review_iid_fkey
        FOREIGN KEY (project_id, review_iid)
        REFERENCES public.reviews(project_id, iid) ON DELETE CASCADE,
    ADD CONSTRAINT thread_subscriptions_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.timelogs
    ADD CONSTRAINT timelogs_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username),
    ADD CONSTRAINT timelogs_issue_id_fkey
        FOREIGN KEY (issue_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT timelogs_review_id_fkey
        FOREIGN KEY (review_id)
        REFERENCES public.reviews(id) ON DELETE CASCADE;

ALTER TABLE public.user_callout_dismissals
    ADD CONSTRAINT user_callout_dismissals_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.user_preferences
    ADD CONSTRAINT user_preferences_user_id_fkey
        FOREIGN KEY (user_id)
        REFERENCES public.accounts(api_id) ON DELETE CASCADE;

ALTER TABLE public.user_statuses
    ADD CONSTRAINT user_statuses_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.wiki_activity
    ADD CONSTRAINT wiki_activity_actor_fkey
        FOREIGN KEY (actor)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE,
    ADD CONSTRAINT wiki_activity_seq_slug_fkey
        FOREIGN KEY (seq, slug)
        REFERENCES public.wiki_edits(seq, slug) ON DELETE CASCADE;

ALTER TABLE public.wiki_awards
    ADD CONSTRAINT wiki_awards_note_id_fkey
        FOREIGN KEY (note_id)
        REFERENCES public.wiki_notes(id) ON DELETE CASCADE,
    ADD CONSTRAINT wiki_awards_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT wiki_awards_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.wiki_commits
    ADD CONSTRAINT wiki_commits_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.wiki_edits
    ADD CONSTRAINT wiki_edits_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT wiki_edits_seq_fkey
        FOREIGN KEY (seq)
        REFERENCES public.wiki_commits(seq) ON DELETE CASCADE;

ALTER TABLE public.wiki_notes
    ADD CONSTRAINT wiki_notes_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON UPDATE CASCADE,
    ADD CONSTRAINT wiki_notes_last_edited_by_fkey
        FOREIGN KEY (last_edited_by)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE SET NULL,
    ADD CONSTRAINT wiki_notes_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT wiki_notes_resolved_by_fkey
        FOREIGN KEY (resolved_by)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE SET NULL;

ALTER TABLE public.wiki_page_subscriptions
    ADD CONSTRAINT wiki_page_subscriptions_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT wiki_page_subscriptions_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE public.work_item_namespace_preferences
    ADD CONSTRAINT work_item_namespace_preferences_group_id_fkey
        FOREIGN KEY (group_id)
        REFERENCES public.namespaces(id) ON DELETE CASCADE,
    ADD CONSTRAINT work_item_project_preferences_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE,
    ADD CONSTRAINT work_item_project_preferences_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.work_item_parent_links
    ADD CONSTRAINT work_item_parent_links_child_id_fkey
        FOREIGN KEY (child_id)
        REFERENCES public.issues(id) ON DELETE CASCADE,
    ADD CONSTRAINT work_item_parent_links_parent_id_fkey
        FOREIGN KEY (parent_id)
        REFERENCES public.issues(id) ON DELETE CASCADE;

ALTER TABLE public.work_item_saved_view_subscriptions
    ADD CONSTRAINT work_item_saved_view_subscription_project_id_saved_view_id_fkey
        FOREIGN KEY (project_id, saved_view_id)
        REFERENCES public.work_item_saved_views(project_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT work_item_saved_view_subscriptions_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;

ALTER TABLE public.work_item_saved_views
    ADD CONSTRAINT work_item_saved_views_author_fkey
        FOREIGN KEY (author)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT work_item_saved_views_last_updated_by_fkey
        FOREIGN KEY (last_updated_by)
        REFERENCES public.accounts(username) ON DELETE CASCADE,
    ADD CONSTRAINT work_item_saved_views_project_id_fkey
        FOREIGN KEY (project_id)
        REFERENCES public.projects(storage_id) ON DELETE CASCADE;

ALTER TABLE public.work_item_user_preferences
    ADD CONSTRAINT work_item_user_preferences_username_fkey
        FOREIGN KEY (username)
        REFERENCES public.accounts(username) ON DELETE CASCADE;
