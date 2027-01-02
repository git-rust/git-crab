-- GitLab FOSS CE 19.6.2, db/structure.sql:11, 19385–19410, 26104–26234, 59144–59145, 61178–61179, 62678–62679.
-- https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L19385-19410
-- https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L26104-26234
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

CREATE TABLE public.compliance_management_frameworks (
    id bigint NOT NULL,
    name text NOT NULL,
    description text NOT NULL,
    color text NOT NULL,
    namespace_id bigint NOT NULL,
    pipeline_configuration_full_path text,
    created_at timestamp with time zone,
    updated_at timestamp with time zone,
    source_id bigint,
    template_id text,
    template_version integer,
    CONSTRAINT check_08cd34b2c2 CHECK ((char_length(color) <= 10)),
    CONSTRAINT check_1617e0b87e CHECK ((char_length(description) <= 255)),
    CONSTRAINT check_ab00bc2193 CHECK ((char_length(name) <= 255)),
    CONSTRAINT check_e7a9972435 CHECK ((char_length(pipeline_configuration_full_path) <= 255))
);

CREATE SEQUENCE public.compliance_management_frameworks_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.compliance_management_frameworks_id_seq OWNED BY public.compliance_management_frameworks.id;

ALTER TABLE ONLY public.compliance_management_frameworks ALTER COLUMN id SET DEFAULT nextval('public.compliance_management_frameworks_id_seq'::regclass);

ALTER TABLE public.compliance_management_frameworks
    ADD CONSTRAINT check_dbba6ffa2a CHECK ((char_length(template_id) <= 255)) NOT VALID;

ALTER TABLE ONLY public.compliance_management_frameworks
    ADD CONSTRAINT compliance_management_frameworks_pkey PRIMARY KEY (id);

CREATE INDEX i_compliance_frameworks_on_id_and_created_at ON public.compliance_management_frameworks USING btree (id, created_at, pipeline_configuration_full_path);

CREATE UNIQUE INDEX idx_on_compliance_management_frameworks_namespace_id_name ON public.compliance_management_frameworks USING btree (namespace_id, name);

CREATE INDEX index_compliance_frameworks_id_where_frameworks_not_null ON public.compliance_management_frameworks USING btree (id) WHERE (pipeline_configuration_full_path IS NOT NULL);

CREATE INDEX index_compliance_management_frameworks_on_name_trigram ON public.compliance_management_frameworks USING gin (name public.gin_trgm_ops);

ALTER TABLE ONLY public.compliance_management_frameworks
    ADD CONSTRAINT fk_b74c45b71f FOREIGN KEY (namespace_id) REFERENCES public.namespaces(id) ON DELETE CASCADE;

CREATE TABLE public.namespace_settings (
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    namespace_id bigint NOT NULL,
    prevent_forking_outside_group boolean DEFAULT false NOT NULL,
    allow_mfa_for_subgroups boolean DEFAULT true NOT NULL,
    default_branch_name text,
    repository_read_only boolean DEFAULT false NOT NULL,
    resource_access_token_creation_allowed boolean DEFAULT true NOT NULL,
    prevent_sharing_groups_outside_hierarchy boolean DEFAULT false NOT NULL,
    new_user_signups_cap integer,
    setup_for_company boolean,
    jobs_to_be_done smallint,
    runner_token_expiration_interval integer,
    subgroup_runner_token_expiration_interval integer,
    project_runner_token_expiration_interval integer,
    show_diff_preview_in_email boolean DEFAULT true NOT NULL,
    enabled_git_access_protocol smallint DEFAULT 0 NOT NULL,
    unique_project_download_limit smallint DEFAULT 0 NOT NULL,
    unique_project_download_limit_interval_in_seconds integer DEFAULT 0 NOT NULL,
    unique_project_download_limit_allowlist text[] DEFAULT '{}'::text[] NOT NULL,
    auto_ban_user_on_excessive_projects_download boolean DEFAULT false NOT NULL,
    only_allow_merge_if_pipeline_succeeds boolean DEFAULT false NOT NULL,
    allow_merge_on_skipped_pipeline boolean DEFAULT false NOT NULL,
    only_allow_merge_if_all_discussions_are_resolved boolean DEFAULT false NOT NULL,
    default_compliance_framework_id bigint,
    runner_registration_enabled boolean DEFAULT true,
    allow_runner_registration_token boolean DEFAULT true NOT NULL,
    unique_project_download_limit_alertlist integer[] DEFAULT '{}'::integer[] NOT NULL,
    emails_enabled boolean DEFAULT true NOT NULL,
    experiment_features_enabled boolean DEFAULT false NOT NULL,
    default_branch_protection_defaults jsonb DEFAULT '{}'::jsonb NOT NULL,
    service_access_tokens_expiration_enforced boolean DEFAULT true NOT NULL,
    product_analytics_enabled boolean DEFAULT false NOT NULL,
    allow_merge_without_pipeline boolean DEFAULT false NOT NULL,
    enforce_ssh_certificates boolean DEFAULT false NOT NULL,
    math_rendering_limits_enabled boolean,
    lock_math_rendering_limits_enabled boolean DEFAULT false NOT NULL,
    duo_features_enabled boolean,
    lock_duo_features_enabled boolean DEFAULT false NOT NULL,
    disable_personal_access_tokens boolean DEFAULT false NOT NULL,
    early_access_program_participant boolean DEFAULT false NOT NULL,
    remove_dormant_members boolean DEFAULT false NOT NULL,
    remove_dormant_members_period integer DEFAULT 90 NOT NULL,
    early_access_program_joined_by_id bigint,
    seat_control smallint DEFAULT 0 NOT NULL,
    last_dormant_member_review_at timestamp with time zone,
    enterprise_users_extensions_marketplace_opt_in_status smallint DEFAULT 0 NOT NULL,
    spp_repository_pipeline_access boolean,
    lock_spp_repository_pipeline_access boolean DEFAULT false NOT NULL,
    archived boolean DEFAULT false NOT NULL,
    token_expiry_notify_inherited boolean DEFAULT true NOT NULL,
    resource_access_token_notify_inherited boolean,
    lock_resource_access_token_notify_inherited boolean DEFAULT false NOT NULL,
    pipeline_variables_default_role smallint DEFAULT 2 NOT NULL,
    force_pages_access_control boolean DEFAULT false NOT NULL,
    extended_grat_expiry_webhooks_execute boolean DEFAULT false NOT NULL,
    jwt_ci_cd_job_token_enabled boolean DEFAULT false NOT NULL,
    jwt_ci_cd_job_token_opted_out boolean DEFAULT false NOT NULL,
    require_dpop_for_manage_api_endpoints boolean DEFAULT false NOT NULL,
    job_token_policies_enabled boolean DEFAULT false NOT NULL,
    security_policies jsonb DEFAULT '{}'::jsonb NOT NULL,
    duo_nano_features_enabled boolean,
    model_prompt_cache_enabled boolean,
    lock_model_prompt_cache_enabled boolean DEFAULT false NOT NULL,
    disable_invite_members boolean DEFAULT false NOT NULL,
    web_based_commit_signing_enabled boolean,
    lock_web_based_commit_signing_enabled boolean DEFAULT false NOT NULL,
    allow_enterprise_bypass_placeholder_confirmation boolean DEFAULT false NOT NULL,
    enterprise_bypass_expires_at timestamp with time zone,
    hide_email_on_profile boolean DEFAULT false NOT NULL,
    allow_personal_snippets boolean DEFAULT true NOT NULL,
    auto_duo_code_review_enabled boolean,
    lock_auto_duo_code_review_enabled boolean DEFAULT false NOT NULL,
    step_up_auth_required_oauth_provider text,
    duo_remote_flows_enabled boolean,
    lock_duo_remote_flows_enabled boolean DEFAULT false NOT NULL,
    disable_ssh_keys boolean DEFAULT false NOT NULL,
    duo_foundational_flows_enabled boolean,
    lock_duo_foundational_flows_enabled boolean DEFAULT false NOT NULL,
    usage_billing jsonb DEFAULT '{}'::jsonb NOT NULL,
    built_in_project_templates_enabled boolean,
    lock_built_in_project_templates_enabled boolean DEFAULT false NOT NULL,
    tool_approval_for_session_enabled boolean,
    lock_tool_approval_for_session_enabled boolean DEFAULT false NOT NULL,
    duo_custom_flows_enabled boolean,
    lock_duo_custom_flows_enabled boolean DEFAULT false NOT NULL,
    duo_custom_agents_enabled boolean,
    lock_duo_custom_agents_enabled boolean DEFAULT false NOT NULL,
    mcp_server_enabled boolean DEFAULT true,
    duo_external_agents_enabled boolean,
    lock_duo_external_agents_enabled boolean DEFAULT false NOT NULL,
    enable_duo_code_review_by_default smallint DEFAULT 0 NOT NULL,
    personal_access_token_settings jsonb DEFAULT '{}'::jsonb NOT NULL,
    require_sha_for_merge boolean,
    lock_require_sha_for_merge boolean DEFAULT false NOT NULL,
    admin_locked_duo_features_enabled boolean DEFAULT false NOT NULL,
    ai_audit_events_storage_enabled boolean,
    lock_ai_audit_events_storage_enabled boolean DEFAULT false NOT NULL,
    dependency_firewall_enabled boolean DEFAULT false NOT NULL,
    policy_store_experiment_enabled boolean DEFAULT false NOT NULL,
    enterprise_user_settings jsonb DEFAULT '{}'::jsonb NOT NULL,
    seat_assignment_model_enabled boolean DEFAULT false NOT NULL,
    ai_custom_instructions text,
    auto_duo_code_review_on_push_enabled boolean,
    lock_auto_duo_code_review_on_push_enabled boolean DEFAULT false NOT NULL,
    duo_auto_mode_enabled boolean,
    lock_duo_auto_mode_enabled boolean DEFAULT false NOT NULL,
    duo_code_review_decisions_enabled boolean,
    lock_duo_code_review_decisions_enabled boolean DEFAULT false NOT NULL,
    duo_code_review_approval_counts_enabled boolean,
    lock_duo_code_review_approval_counts_enabled boolean DEFAULT false NOT NULL,
    ai_governance_enabled boolean,
    lock_ai_governance_enabled boolean DEFAULT false NOT NULL,
    ai_agent_governance_enforcement smallint,
    lock_ai_agent_governance_enforcement boolean DEFAULT false NOT NULL,
    duo_scheduled_triggers_enabled boolean,
    lock_duo_scheduled_triggers_enabled boolean DEFAULT false NOT NULL,
    duo_code_review_depth_allowed boolean,
    lock_duo_code_review_depth_allowed boolean DEFAULT false NOT NULL,
    duo_code_review_default_depth smallint,
    lock_duo_code_review_default_depth boolean DEFAULT false NOT NULL,
    CONSTRAINT check_0ba93c78c7 CHECK ((char_length(default_branch_name) <= 255)),
    CONSTRAINT check_d9644d516f CHECK ((char_length(step_up_auth_required_oauth_provider) <= 255)),
    CONSTRAINT check_namespace_settings_enterprise_user_settings_is_hash CHECK ((jsonb_typeof(enterprise_user_settings) = 'object'::text)),
    CONSTRAINT check_namespace_settings_pat_settings_is_hash CHECK ((jsonb_typeof(personal_access_token_settings) = 'object'::text)),
    CONSTRAINT check_namespace_settings_security_policies_is_hash CHECK ((jsonb_typeof(security_policies) = 'object'::text)),
    CONSTRAINT check_namespace_settings_usage_billing_is_hash CHECK ((jsonb_typeof(usage_billing) = 'object'::text)),
    CONSTRAINT namespace_settings_unique_project_download_limit_alertlist_size CHECK ((cardinality(unique_project_download_limit_alertlist) <= 100)),
    CONSTRAINT namespace_settings_unique_project_download_limit_allowlist_size CHECK ((cardinality(unique_project_download_limit_allowlist) <= 100))
);

ALTER TABLE public.namespace_settings
    ADD CONSTRAINT check_939de199cb CHECK ((char_length(ai_custom_instructions) <= 2000)) NOT VALID;

ALTER TABLE public.namespace_settings
    ADD CONSTRAINT default_branch_protection_defaults_size_constraint CHECK ((octet_length((default_branch_protection_defaults)::text) <= 1024)) NOT VALID;

ALTER TABLE ONLY public.namespace_settings
    ADD CONSTRAINT namespace_settings_pkey PRIMARY KEY (namespace_id);

CREATE UNIQUE INDEX idx_namespace_settings_on_default_compliance_framework_id ON public.namespace_settings USING btree (default_compliance_framework_id);

CREATE INDEX idx_namespace_settings_on_last_dormant_members_review_at ON public.namespace_settings USING btree (last_dormant_member_review_at) WHERE (remove_dormant_members = true);

CREATE INDEX idx_namespace_settings_on_ns_id_where_ai_audit_storage_enabled ON public.namespace_settings USING btree (namespace_id) WHERE (ai_audit_events_storage_enabled = true);

CREATE INDEX index_namespace_settings_on_duo_features ON public.namespace_settings USING btree (duo_features_enabled, lock_duo_features_enabled) INCLUDE (namespace_id) WHERE (duo_features_enabled IS NOT NULL);

CREATE INDEX index_namespace_settings_on_namespace_id_where_archived_true ON public.namespace_settings USING btree (namespace_id) WHERE (archived = true);

CREATE INDEX tmp_index_namespace_settings_on_experiment_features_enabled ON public.namespace_settings USING btree (namespace_id) WHERE (experiment_features_enabled IS TRUE);

ALTER TABLE ONLY public.namespace_settings
    ADD CONSTRAINT fk_20cf0eb2f9 FOREIGN KEY (default_compliance_framework_id) REFERENCES public.compliance_management_frameworks(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.namespace_settings
    ADD CONSTRAINT fk_rails_3896d4fae5 FOREIGN KEY (namespace_id) REFERENCES public.namespaces(id) ON DELETE CASCADE;

LOCK TABLE public.namespaces IN SHARE MODE;

CREATE FUNCTION public.forge_namespace_job_code(job text) RETURNS smallint
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    jobs CONSTANT jsonb := '{"basics":0,"move_repository":1,"code_storage":2,"exploring":3,"ci":4,"other":5}';
BEGIN
    IF NOT (jobs ? job) THEN
        RAISE EXCEPTION 'Unsupported namespaces.jobs_to_be_done for namespace_settings' USING ERRCODE='22023';
    END IF;
    RETURN (jobs ->> job)::smallint;
END $$;

INSERT INTO public.namespace_settings (
    namespace_id, created_at, updated_at, archived, default_branch_name,
    allow_mfa_for_subgroups, setup_for_company, jobs_to_be_done
)
SELECT id, created_at, updated_at, archived, default_branch_name,
       allow_mfa_for_subgroups, setup_for_company, public.forge_namespace_job_code(jobs_to_be_done)
FROM public.namespaces;

CREATE FUNCTION public.forge_sync_namespace_settings() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='INSERT' THEN
        INSERT INTO public.namespace_settings (
            namespace_id, created_at, updated_at, archived, default_branch_name,
            allow_mfa_for_subgroups, setup_for_company, jobs_to_be_done
        ) VALUES (
            NEW.id, NEW.created_at, NEW.updated_at, NEW.archived, NEW.default_branch_name,
            NEW.allow_mfa_for_subgroups, NEW.setup_for_company, public.forge_namespace_job_code(NEW.jobs_to_be_done)
        );
    ELSIF (OLD.archived, OLD.default_branch_name, OLD.allow_mfa_for_subgroups, OLD.setup_for_company, OLD.jobs_to_be_done)
       IS DISTINCT FROM
          (NEW.archived, NEW.default_branch_name, NEW.allow_mfa_for_subgroups, NEW.setup_for_company, NEW.jobs_to_be_done)
    THEN
        -- Preserve independent CE edits to settings the namespace update did not change.
        UPDATE public.namespace_settings SET
            updated_at = NEW.updated_at,
            archived = CASE WHEN OLD.archived <> NEW.archived THEN NEW.archived ELSE archived END,
            default_branch_name = CASE WHEN OLD.default_branch_name IS DISTINCT FROM NEW.default_branch_name
                                       THEN NEW.default_branch_name ELSE default_branch_name END,
            allow_mfa_for_subgroups = CASE WHEN OLD.allow_mfa_for_subgroups <> NEW.allow_mfa_for_subgroups
                                            THEN NEW.allow_mfa_for_subgroups ELSE allow_mfa_for_subgroups END,
            setup_for_company = CASE WHEN OLD.setup_for_company IS DISTINCT FROM NEW.setup_for_company
                                     THEN NEW.setup_for_company ELSE setup_for_company END,
            jobs_to_be_done = CASE WHEN OLD.jobs_to_be_done IS DISTINCT FROM NEW.jobs_to_be_done
                                   THEN public.forge_namespace_job_code(NEW.jobs_to_be_done) ELSE jobs_to_be_done END
        WHERE namespace_id=NEW.id;
        IF NOT FOUND THEN
            RAISE foreign_key_violation USING MESSAGE='Missing settings for namespace';
        END IF;
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER sync_namespace_settings
AFTER INSERT OR UPDATE OF archived, default_branch_name, allow_mfa_for_subgroups, setup_for_company, jobs_to_be_done
ON public.namespaces FOR EACH ROW EXECUTE FUNCTION public.forge_sync_namespace_settings();
