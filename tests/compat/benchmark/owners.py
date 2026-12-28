"""Route pinned IDs to drivers and workload owners without inferring support."""

import re

EXPECTED = {
    "qa": (368, 12, "T01"),
    "rest": (1544, 311, "T02"),
    "graphql_operations": (991, 193, "T03"),
    "graphql_roots": (953, 30, "T03"),
    "web_state": (145, 55, "T04"),
    "page_entry": (358, None, "T04"),
    "gap": (21, None, None),
}
# Capability names must retain the spelling found in coverage.json.missing.
GAPS = {
    "transfer of populated projects": ("T02", "W02"),
    "administrative changes beyond the default project limit": ("T02", "W11"),
    "LFS": ("T05", "W03"),
    "protected refs": ("T05", "W03"),
    "boards": ("T04", "W04"),
    "merge requests": ("T02", "W05"),
    "reviews": ("T04", "W05"),
    "search": ("T02", "W06"),
    "wiki": ("T04", "W06"),
    "snippets": ("T02", "W06"),
    "releases": ("T02", "W09"),
    "attachments": ("T05", "W06"),
    "environments": ("T02", "W09"),
    "Pages": ("T05", "W09"),
    "integrations": ("T05", "W10"),
    "webhooks": ("T05", "W10"),
    "notifications": ("T05", "W10"),
    "background jobs": ("T05", "W11"),
    "import/export": ("T05", "W11"),
    "full paired page inventory": ("T04", "W11"),
    "native QA and schemas": ("T01", "W11"),
}

# Specific work before container names, e.g. /projects/:id/issues and
# /groups/:id/packages. W11 receives unresolved cases for manual review.
RULES = [
    (
        "W11",
        r"admin|administration|metrics|metadata|analytics|errors|features|geo|instance settings?|application settings?|migrations?|imports?|exports?|sidekiq|storage moves?|maintenance|housekeeping|usage data|broadcast messages?|databases?|cells|rate limits?|abuse reports?|spam",
    ),
    (
        "W08",
        r"packages?|registr(?:y|ies)|dependency prox(?:y|ies)|nuget|npm|debian|conan|helm|maven|pypi|rubygems|rpm|cargo|composer|container repositor(?:y|ies)|container cache|container upstream|ml models?|model versions?|experiments?",
    ),
    (
        "W10",
        r"web ?hooks?|hooks?|system hooks?|integrations?|notifications?|mailers?|emails? on push|alerts?|incidents?|service desk|slack|jira|error tracking|feature flags?|mattermost|prometheus|mcp|oncall|escalation|google cloud logging",
    ),
    (
        "W09",
        r"environments?|deployments?|releases?|pages|domains?|k8s|agents?|flux|devfile|auto stop|clusters?|kubernetes|terraform|freeze periods?|auto devops|protected environments?|rollouts?|serverless",
    ),
    (
        "W07",
        r"ci|cd|pipelines?|runners?|jobs?|artifacts?|builds?|triggers?|lint|variables?|schedules?|bridges?|secure files?|resource groups?|catalog|downstream|dast|stages?",
    ),
    (
        "W05",
        r"merge requests?|mr|mrs|reviews?|reviewers?|approvals?|draft notes?|suggestions?|diffs?|rebase|squash|merge trains?|auto merge|approved by|merge widgets?|merge checks|merge time",
    ),
    (
        "W04",
        r"issues?|issuables?|epics?|work items?|boards?|milestones?|labels?|iterations?|sprints?|plans?|planning|weight|designs?|timelogs?|time logs?|saved views?|linked items?|child items?|requirements?",
    ),
    (
        "W06",
        r"wiki(?:s)?|snippets?|search|todos?|to dos?|reactions?|emojis?|saved repl(?:y|ies)|uploads?|attachments?|markdown|topics?|stars?|unstar|starrers?|follows?|following|followers?|achievements?|activity|events?|notes?|discussions?|comments?|glql|templates?|announcements?",
    ),
    (
        "W03",
        r"git|gitaly|readme|repositor(?:y|ies)|files?|blobs?|branches|branch|tags?|refs?|commits?|cherry pick|trees?|blame|forks?|lfs|deploy keys?|web ide|vscode|compare|ide|submodules?|push rules?|languages?|code owners?",
    ),
    (
        "W01",
        r"access tokens?|tokens?|credentials?|identit(?:y|ies)|impersonation|oauth|omniauth|ldap|iam|auth|authentication|passkeys?|sessions?|sign in|login|recovery|registrations?|ssh|gpg|mfa|passwords?|two factor|profiles?|preferences?|emails?|keys?|avatars?|accounts?|applications?",
    ),
    (
        "W02",
        r"groups?|subgroups?|projects?|members?|memberships?|invites?|invitations?|namespaces?|organizations?|sharing|settings?|badges?|access requests?",
    ),
    ("W01", r"users?|current user|signup|statuses|personal|status"),
]
PATTERNS = [(name, re.compile(r"\b(?:" + rule + r")\b")) for name, rule in RULES]
QA_DEFAULT = {
    "1": "W02",
    "2": "W04",
    "3": "W03",
    "4": "W07",
    "5": "W08",
    "6": "W09",
    "8": "W10",
}


# Explicit CE folders disambiguate generic names like action, getState,
# lockState, getCurrentPage, createModel and getPermissions. Do not assign
# files from graphql_shared or sidebar on the strength of the folder alone.
BY_COMPONENT = {
    "W01": "access_tokens personal_access_tokens oauth_application profile users",
    "W02": "members groups_projects organizations group_settings",
    "W03": "editor repository repositories deploy_keys commits blob",
    "W04": "work_items burndown_chart boards crm issuable issues time_tracking labels milestones",
    "W05": "vue_merge_request_widget merge_requests merge_request_dashboard batch_comments diffs",
    "W06": "custom_emoji emoji notes search snippet snippets todos wikis stars achievements",
    "W07": "ci artifacts_settings ci_settings_pipeline_triggers pipeline_wizard pipelines jobs",
    "W08": "ml packages_and_registries container_registry",
    "W09": "environments releases terraform clusters clusters_list kubernetes_dashboard deployments gitlab_pages",
    "W10": "alerts_settings alert_management incidents error_tracking integrations jira_connect",
    "W11": "admin import_entities jira_import import usage_quotas",
}
BY_FOLDER = {folder: name for name, subjects in BY_COMPONENT.items() for folder in subjects.split()}


def operation_domain(path):
    parts = path.split("/")[3:]
    if parts[0] == "mcp":
        parts = parts[1:]
    folder = parts[0]
    if folder in BY_FOLDER:
        return BY_FOLDER[folder], "ce/" + folder
    if parts[:2] == ["analytics", "usage_trends"]:
        return "W11", "ce/usage_trends"
    if parts[:2] == ["analytics", "merge_request_analytics"]:
        return "W05", "ce/merge_request_analytics"
    if parts[:2] == ["explore", "analytics_dashboards"]:
        return "W11", "ce/analytics_dashboards"
    if parts[:3] in (
        ["projects", "settings", "repository"],
        ["projects", "settings", "branch_rules"],
    ):
        return "W03", "ce/" + parts[2]
    return None


# Keep instance administration, licence and capability triage distinct from
# confirmed product support. Catalog field names alone never establish CE access.
ROOT_RULES = [
    ("W08", r"container (?:expiration|protection)"),
    ("W09", r"^cd |^workspaces?$|^workspace (?:update|create)|gitpod"),
    (
        "W07",
        r"configure (?:sast|secret detection|container scanning|dependency scanning)|license scanning|cvs for .* scanning",
    ),
    ("W03", r"pre receive secret detection|secret push protection"),
    ("W04", r"customer relations|custom fields?|test case"),
    ("W02", r"restricted visibility levels|standard roles?"),
    (
        "W11",
        r"ai |duo |credits|current license|license history|add on purchases|trial usage|subscription (?:usage|future entries)|gitlab subscription|secrets manager|openbao health",
    ),
    (
        "W11",
        r"echo|query complexity|value stream|usage trends|custom (?:system )?dashboards?|compliance|govern policy",
    ),
    (
        "W11",
        r"vulnerabilit(?:y|ies)|security (?:attribute|category|finding|training|configuration|dashboard|policies)|policy violations",
    ),
]
ROOT_PATTERNS = [(name, re.compile(r"(?:^| )(?:" + rule + r")")) for name, rule in ROOT_RULES]


def normalize(route):
    return re.sub(r"([:*])[A-Za-z_][A-Za-z0-9_]*", r"\1", route)


# Operations with ambiguous names. Route by the selected CE field, not by
# the first generic term in the operation name.
OP_FIELDS = {
    "RecentlyViewedItems": ("W06", "recentlyViewedItems"),
    "getAsyncSuperSidebarData": ("W02", "namespace.sidebar"),
    "updateSidebarNavigationMode": ("W01", "userPreferencesUpdate"),
    "securityReportDownloadPaths": ("W07", "headPipeline.jobs.artifacts"),
    "getSecurityTrainingProviders": ("W02", "project.securityTrainingProviders"),
    "getSecurityTrainingUrls": ("W02", "project.securityTrainingUrls"),
    "updateSecurityTraining": ("W02", "securityTrainingUpdate"),
    "configureSast": ("W07", "configureSast"),
    "configureSastIac": ("W07", "configureSastIac"),
    "configureSecretDetection": ("W07", "configureSecretDetection"),
    "SetPreReceiveSecretDetection": ("W03", "setPreReceiveSecretDetection"),
    "SetSecretPushProtection": ("W03", "setSecretPushProtection"),
    "SetValidityChecks": ("W02", "setValidityChecks"),
    "SetLicenseConfigurationSource": ("W02", "setLicenseConfigurationSource"),
}


# These IDs need field or client context. In particular getPageInfo is an
# Apollo @client query consumed by the environments list.
REVIEWED = {
    "getPageInfo": "W09",
    "Mutation.ascpComponentCreate": "W07",
    "Mutation.ascpScanCreate": "W07",
    "Mutation.ascpSecurityContextCreate": "W07",
    "Mutation.corpusCreate": "W08",
    "Mutation.createFunctionalVerificationWorkflow": "W11",
    "Mutation.deleteConversationThread": "W06",
    "Mutation.orbitInstanceStartTrial": "W11",
    "Mutation.orbitStartTrial": "W02",
    "Mutation.orbitUpdate": "W02",
    "Mutation.refreshStandardsAdherenceChecks": "W02",
    "Mutation.securityUpdateTrackedContextQuota": "W11",
    "Query.dependency": "W08",
    "Query.orbit": "W11",
    "Query.secretPermissions": "W01",
    "Query.spdxLicenses": "W06",
    "pages.root": "W06",
}


# Reviewed CE source roots for otherwise unclassified declarations. A narrower
# component (e.g. GraphQL authorization) takes precedence over its parent.
SOURCE_COMPONENTS = {
    "W01": """
        app/models/authz app/models/doorkeeper app/services/authz app/services/webauthn
        config/authz/permissions config/authz/roles lib/authn lib/authz lib/tasks/gitlab/permissions
        lib/gitlab/external_authorization lib/gitlab/graphql/authorize lib/gitlab/graphql/authz
        lib/gitlab/graphql/expose_permissions
        lib/gitlab/middleware/internal_api_authenticator lib/gitlab/middleware/same_site_cookies
        lib/gitlab/middleware/rack_attack_headers
        lib/gitlab/rack_attack lib/gitlab/x509
        app/policies/authz app/policies/concerns/authz app/views/devise app/views/doorkeeper
        lib/gitlab/doorkeeper_secret_storing lib/api/helpers/authz
        spec/support/shared_examples/authz spec/support/helpers/authn spec/fixtures/authz
        app/graphql/types/permission_types app/models/concerns/authz
    """,
    "W02": """
        lib/gitlab/org_mover lib/gitlab/visibility_level app/assets/javascripts/visibility_level
        app/services/routes app/models/concerns/gitlab/tenant_container_lifecycle
        app/components/onboarding app/controllers/onboarding app/services/onboarding lib/onboarding
        lib/gitlab/current app/controllers/concerns/onboarding
    """,
    "W03": """
        app/models/remote_mirror app/services/remote_mirrors lib/api/remote_mirrors
        app/assets/javascripts/editor lib/gitlab/checks lib/gitlab/push_options
        app/assets/javascripts/code_navigation app/assets/javascripts/mirrors app/assets/javascripts/sourcegraph
        app/models/remote_mirrors app/workers/object_pool app/models/network lib/gitlab/internal_post_receive lib/gitlab/shell
        lib/api/entities/internal_post_receive app/assets/javascripts/vue_shared/components/code_dropdown
    """,
    "W04": """
        app/models/concerns/relative_positioning app/models/concerns/time_trackable
        app/models/concerns/timebox app/services/quick_actions lib/gitlab/quick_actions
        lib/gitlab/relative_positioning
        app/assets/javascripts/sidebar/components/assignees app/assets/javascripts/sidebar/components/confidential
        app/assets/javascripts/sidebar/components/time_tracking app/assets/javascripts/sidebar/components/date
        app/assets/javascripts/sidebar/components/severity
    """,
    "W05": "app/assets/javascripts/merge_conflicts",
    "W06": """
        app/assets/javascripts/content_editor app/assets/javascripts/highlight_js
        app/controllers/banzai app/services/markup lib/banzai lib/kramdown lib/rouge
        lib/gitlab/asciidoc lib/gitlab/gfm lib/gitlab/markup_helper lib/gitlab/reference_extractor
        lib/gitlab/help lib/gitlab/dependency_linker lib/gitlab/collaborative_editing
        lib/gitlab/sanitizers/svg app/models/concerns/mentionable app/channels/collaborative_editing
        app/assets/javascripts/collaborative_editing app/assets/javascripts/pdf app/assets/javascripts/drawio
        app/assets/javascripts/homepage app/assets/javascripts/whats_new app/assets/javascripts/sidebar/components/participants
        app/assets/javascripts/vue_shared/components/content_viewer app/assets/javascripts/vue_shared/components/help_page_link
        app/assets/stylesheets/highlight app/views/help app/views/dashboard app/views/kaminari
        lib/sidebars/your_work lib/sidebars/explore spec/fixtures/lib/kramdown spec/fixtures/lib/elasticsearch
        spec/fixtures/whats_new
        spec/support/shared_examples/lib/banzai app/controllers/concerns/autocomplete_sources
        app/assets/javascripts/vue_shared/components/resource_lists
        app/assets/javascripts/vue_shared/components/pagination app/assets/javascripts/vue_shared/components/pagination_bar
    """,
    "W07": "lib/gitlab/config/entry app/assets/javascripts/vue_shared/security_configuration",
    "W07R": """
        spec/fixtures/junit spec/fixtures/cobertura spec/fixtures/jacoco spec/fixtures/trace
        spec/fixtures/security_reports app/assets/javascripts/vue_shared/security_reports
        app/graphql/types/security/codequality_reports_comparer
    """,
    "W08": """
        app/models/ml app/models/container_expiration_policy app/services/ml
        app/services/container_expiration_policies lib/api/ml lib/api/go_proxy lib/gitlab/harbor
        app/graphql/types/ml app/graphql/resolvers/ml app/graphql/mutations/container_expiration_policies
        lib/api/entities/ml lib/supply_chain lib/api/supply_chain lib/api/entities/supply_chain
        app/uploaders/supply_chain app/models/supply_chain spec/fixtures/supply_chain
        app/presenters/ml spec/fixtures/api/schemas/ml app/validators/json_schemas/slsa
    """,
    "W09": """
        lib/gitlab/kas lib/gitlab/lets_encrypt app/services/cloud_seed lib/gitlab/slug
        app/assets/javascripts/google_cloud app/assets/javascripts/deploy_freeze app/workers/google_cloud
        lib/gitlab/changelog spec/fixtures/dns
        lib/google_api/cloud_platform app/controllers/google_api app/serializers/evidences spec/fixtures/api/schemas/evidences
    """,
    "W10": """
        lib/api/mobile_push_subscriptions lib/gitlab/mobile_push lib/gitlab/mail_room
        lib/gitlab/chat lib/gitlab/slash_commands lib/gitlab/zentao lib/grafana lib/microsoft_teams lib/atlassian
        lib/gitlab/octokit lib/gitlab/faraday lib/gitlab/url_blockers lib/gitlab/observability
        lib/observability app/controllers/concerns/observability app/assets/javascripts/observability
        app/assets/javascripts/sentry app/assets/javascripts/sidebar/components/subscriptions
        app/views/notify spec/fixtures/sentry spec/fixtures/grafana
        spec/fixtures/api/schemas/unleash app/presenters/observability app/assets/javascripts/vue_shared/components/metric_images
    """,
    "W11": """
        app/controllers/graphql_controller app/graphql/gitlab_schema app/models/appearance
        app/services/click_house app/services/service_ping lib/click_house lib/service_ping
        lib/system_check lib/gitlab/audit lib/gitlab/cache lib/gitlab/etag_caching
        lib/gitlab/graphql lib/gitlab/health_checks lib/gitlab/instrumentation
        lib/gitlab/memory lib/gitlab/middleware lib/gitlab/pagination lib/gitlab/redis
        lib/gitlab/topology_service_client lib/gitlab/tracking lib/gitlab/usage
        lib/gitlab/workhorse lib/peek
        lib/gitlab/pdf/security lib/gitlab/i18n lib/gitlab/fp lib/gitlab/grape_logging
        lib/gitlab/content_security_policy lib/gitlab/counters lib/gitlab/background_operation
        lib/gitlab/config/loader lib/gitlab/view/presenter lib/gitlab/action_cable lib/gitlab/webpack
        lib/gitlab/performance_bar lib/gitlab/spamcheck lib/gitlab/circuit_breaker lib/gitlab/doctor
        lib/gitlab/rest_api lib/gitlab/robots_txt lib/gitlab/endpoint_attributes lib/gitlab/exclusive_lease_helpers
        lib/gitlab/process_memory_cache lib/gitlab/serializer lib/gitlab/consul lib/gitlab/form_builders
        lib/gitlab/http_router lib/gitlab/bullet lib/gitlab/puma lib/gitlab/logging lib/gitlab/json
        lib/gitlab/lograge lib/gitlab/puma_logging lib/support/systemd lib/support/nginx lib/support/init.d
        lib/api/validations/types lib/api/validations/validators lib/feature
        lib/generators/gitlab/click_house lib/tasks/gitlab/siphon lib/tasks/gitlab/openapi bin/lib/feature_generator
        app/models/dev_ops_report app/models/service_ping app/models/concerns/enums/abuse
        app/models/concerns/redis_cacheable app/services/captcha app/services/custom_attributes
        app/controllers/concerns/spammable_actions app/controllers/external_redirect
        app/workers/click_house app/workers/chaos app/workers/concurrency_limit app/workers/pause_control
        app/workers/concerns/limited_capacity app/workers/gitlab/version app/workers/counters
        app/presenters/dev_ops_report app/helpers/nav
        app/components/pajamas app/components/layouts app/views/layouts app/views/sandbox
        app/assets/stylesheets/framework app/assets/stylesheets/layouts lib/sidebars/concerns
        app/assets/javascripts/security_configuration app/assets/javascripts/contributors
        app/assets/javascripts/performance_bar app/assets/javascripts/usage_quotas
        app/assets/javascripts/captcha app/assets/javascripts/tracking app/assets/javascripts/performance
        app/assets/javascripts/gitlab_version_check app/assets/javascripts/locale app/assets/javascripts/pinia
        app/assets/javascripts/lib/utils/vue3compat app/assets/javascripts/lib/utils/datetime
        app/assets/javascripts/lib/utils/path_helpers app/assets/javascripts/lib/apollo app/assets/javascripts/lib/logger
        app/assets/javascripts/vue_shared/spa
        app/assets/javascripts/vue_shared/components/confirm_danger app/assets/javascripts/vue_shared/components/entity_select
        app/assets/javascripts/vue_shared/components/resizable_chart app/assets/javascripts/vue_shared/components/color_picker
        app/assets/javascripts/vue_shared/components/expandable_rows app/assets/javascripts/vue_shared/components/datetime
        app/assets/javascripts/vue_shared/components/dropdown app/assets/javascripts/vue_shared/components/listbox_input
        app/assets/javascripts/vue_shared/components/focus_carousel app/assets/javascripts/vue_shared/components/wizard_stepper
        app/assets/javascripts/vue_shared/components/list_selector app/assets/javascripts/vue_shared/components/list_actions
        app/assets/javascripts/vue_shared/directives app/assets/javascripts/super_sidebar/components
        spec/frontend/vue3migration spec/frontend/scripts/infection_scanner spec/frontend/scripts/frontend
        spec/frontend/__helpers__/dom_shims spec/frontend/__helpers__/matchers spec/frontend/__helpers__/fake_date
        spec/rubocop/cop/gitlab spec/rubocop/cop/api spec/rubocop/cop/rspec spec/rubocop/cop/graphql
        spec/rubocop/cop/code_reuse spec/rubocop/cop/performance spec/rubocop/cop/qa spec/rubocop/cop/scalability
        spec/rubocop/cop/gettext spec/rubocop/cop/rails spec/rubocop/cop/rake spec/rubocop/cop/style
        spec/tooling/lib/tooling spec/tooling/danger spec/tooling/graphql/docs spec/tooling/frontend/eslint-config
        spec/tooling/ai_harness spec/tooling/quality spec/support/shared_examples/redis
        spec/support/helpers/graphql spec/support/helpers/redis_commands spec/support_specs/graphql
    """,
    "D01": """
        lib/backup lib/tasks/gitlab/backup lib/object_storage lib/gitlab/cleanup lib/gitlab/verify
        app/uploaders/object_storage app/models/storage
    """,
    "D02": """
        lib/gitlab/sql lib/gitlab/query_limiting lib/unnested_in_filters lib/tasks/gitlab/db
        lib/gitlab/reflections app/models/postgresql
    """,
}
SOURCE_OWNERS = {root: area for area, roots in SOURCE_COMPONENTS.items() for root in roots.split()}


# Standalone Ruby units must not claim similarly named directories or helpers elsewhere.
RUBY_UNITS = {
    "bin": {"W11": "dedicated-feature saas-feature"},
    "lib": {"W11": "gitlab gitlab_edition static_model"},
    "lib/security": {"W07R": "report_schema_version_matcher", "W11": "policy_availability"},
    "lib/gitlab/data_builder": {"W03": "push", "W07R": "archive_trace"},
    "lib/gitlab/pdf": {"W11": "header"},
    "lib/gitlab/security": {"W07": "scan_configuration"},
    "lib/gitlab/scheduling": {"W11": "task_executor"},
    "lib/gitlab": {
        "W01": """
            access jwt_authenticatable request_forgery_protection crypto_helper
            identifier allowable devise_failure gl_id base_doorkeeper_controller
        """,
        "W02": "visibility_level_checker path_regex resource_lookup update_path_error",
        "W03": """
            changes_list code_navigation_path repo_path protocol_access reference_counter shell_adapter contributor
        """,
        "W04": "time_tracking_formatter",
        "W06": """
            asset_proxy encoding_helper highlight other_markup render_timeout hotlinking_detector
            tab_width contributions_calendar heading_slug kroki plantuml string_placeholder_replacer unicode
        """,
        "W08": "golang",
        "W09": "route_map",
        "W10": "http_io http_response_parser http url_sanitizer zoom_link_extractor encrypted_smtp_command",
        "W11": """
            instrumentation_helper process_supervisor exclusive_lease task_helpers encrypted_configuration
            color setup_helper daemon js_routes pagination_delegate multi_destination_logger
            process_management set_cache encrypted_command_base request_context runtime telemetry_endpoint
            themes throttle color_schemes chaos logger multi_collection_paginator
            safe_request_loader bootsnap_cache_store click_house color_modes feature_categories json_logger
            profiler request_cost routing safe_csv_validator safe_request_purger shard_health_cache
            resource_usage_limiter seeder silent_mode tcp_checker temporarily_allow background_task
            batch_worker_context exception_log_formatter exceptions_app favicon popen polling_interval
            encrypted_redis_command mimir_client request_endpoints stack_prof app_logger backtrace_cleaner
            gon_helper reactive_cache_set_cache recaptcha reloadable_subscribers subscription_portal
            source global_anonymous_id global_id path_traversal abuse app_text_logger config_helper console
            fips log_timestamp_formatter no_cache_headers qa rack_load_balancing_helpers safe_device_detector
            url_helpers url_builder app_json_logger audit_json_logger deprecation_json_logger graphql_logger
            loggable pdf regex class_attributes lazy abstract_method_error filter_evaluator sentence relative_date
        """,
        "D01": "externally_stored_field backup_logger hashed_path",
        "D02": "object_hierarchy optimistic_locking query_logs timeless",
    },
    "lib/gitlab/ai": {"W11": "custom_instructions_resolver software_factory"},
    "lib/gitlab/active_context": {"W11": "logger"},
    "lib/gitlab/assets": {"W11": "js_compressor"},
    "lib/gitlab/backup": {"D01": "json_logger"},
    "lib/gitlab/elasticsearch": {"W06": "logger"},
    "lib/gitlab/faker": {"W11": "internet"},
    "lib/gitlab/global_id": {"W11": "deprecations"},
    "lib/gitlab/nav": {"W11": "top_nav_menu_item"},
    "lib/gitlab/regex": {"W11": "sem_ver"},
    "lib/gitlab/services": {"W11": "logger"},
    "lib/gitlab/patch": {
        "D02": "postgresql_adapter_returning_values",
        "W11": """
            action_cable_subscription_adapter_identifier connection_pool_extended_stat global_id
            redis_cache_store redis_client redis_store_factory uri puma_io_thread_exit
        """,
    },
    "lib/gitlab/sanitizers": {"W06": "exif", "W11": "exception_message"},
    "lib/gitlab/utils": {"W11": "measuring redis_throttle", "W06": "mime_type"},
    "lib/sidebars": {
        "W11": "menu panel menu_item nil_menu_item uncategorized_menu context static_menu",
    },
    "lib/api": {
        "W01": "api_guard scope",
        "W04": "time_tracking_endpoints", "W10": "unleash subscriptions",
        "W11": "helpers base api appearance custom_attributes_endpoints pagination_params",
    },
    "lib/api/helpers": {
        "W09": "kas_helpers",
        "W11": """
            internal_helpers pagination_strategies caching common_helpers version
            related_resources_helpers headers_helpers performance_bar_helpers custom_attributes
            custom_attributes_helpers graphql_helpers pagination presentable rate_limiter
        """,
    },
    "lib/api/internal": {
        "W02": "org_mover", "W03": "shellhorse", "W10": "mail_room", "W11": "base workhorse service_ping",
    },
    "lib/api/entities": {
        "W01": "granular_scope x509_certificate x509_issuer x509_signature",
        "W02": "access_requester", "W03": "pull_mirror changed_path remote_mirror contributor",
        "W04": "list", "W08": "go_module_version", "W08O": "container_expiration_policy", "W09": "changelog",
        "W10": "metric_image mobile_push_subscription unleash_feature unleash_legacy_strategy unleash_strategy",
        "W11": """
            entity_helpers appearance basic_success batched_background_operation custom_attribute
            feature feature_gate license license_basic
        """,
    },
    "lib/generators/gitlab": {"W11": "usage_metric_definition_generator usage_metric_generator"},
    "app/models": {
        "W01": "ability x509_certificate x509_issuer term_agreement system_access",
        "W02": "route redirect_route current",
        "W03": "protectable_dropdown", "W04": "list", "W06": "description_version",
        "W10": "chat_name chat_team zoom_meeting observability subscription",
        "W11": "instance_configuration vulnerability",
        "D02": "internal_id shard",
    },
    "app/models/concerns": {
        "W01": "x509_serial_number_attribute signature_type",
        "W02": "routable featurable access_requestable update_highest_role",
        "W04": "milestoneish taskable linkable_item",
        "W05": "approvable",
        "W06": """
            referable awardable participable noteable pg_full_text_searchable
            editable sanitizable versioned_description
        """,
        "W10": "subscribable metric_image_uploading",
        "W11": """
            reactive_caching cacheable_attributes spammable schedulable cron_schedulable
            vulnerability_finding_helpers vulnerability_finding_signature_helpers feature_gate
            limitable ttl_expirable safe_url usage_statistics
        """,
        "D02": """
            counter_attribute atomic_internal_id bulk_insert_safe sha_attribute reportable_changes
            bulk_insertable_associations case_sensitivity chronic_duration_attribute fast_destroy_all
            enum_inheritance has_check_constraints shardable transactions each_batch ignorable_columns
            partitioned_table strip_attribute where_composite batch_delete_dependent_associations
            batch_destroy_dependent_associations batch_nullify_dependent_associations
            blocks_unsafe_serialization loose_index_scan nullify_if_blank
            as_cte delete_with_limit from_set_operator legacy_bulk_insert manual_inverse_association
            safely_change_column_default skip_load_balancer subquery throttled_touch valid_attribute
            closed_at_filterable created_at_filterable updated_at_filterable
        """,
        "D06": "deprecated_assignee exportable",
    },
    "app/models/concerns/enums": {
        "W11": "vulnerability sbom security data_visualization_palette", "D02": "internal_id",
    },
    "app/models/concerns/gitlab": {
        "D02": "encrypted_attribute sensitive_serializable_hash sensitive_attributes",
    },
    "app/policies": {
        "W01": "global_policy base_policy", "W04": "timebox_policy list_policy",
        "W06": "description_version_policy", "W10": "zoom_meeting_policy", "W11": "custom_attribute_policy",
    },
    "app/policies/concerns": {"W01": "policy_actor"},
    "app/services": {
        "W01": "gravatar_service x509_certificate_revoke_service", "W02": "base_container_service",
        "W03": "post_receive_service", "W06": "task_list_toggle_service base_renderer",
        "W11": "service_response base_count_service cohorts_service base_service",
    },
    "app/services/security": {"W07R": "merge_reports_service", "W11": "vulnerability_uuid"},
    "app/services/concerns": {
        "W02": "update_visibility_level", "W05": "suggestible",
        "W11": "exclusive_lease_guard rate_limited_service base_service_utility akismet_methods",
    },
    "app/controllers": {
        "W01": "jwt_controller jwks_controller confirmations_controller",
        "W06": "help_controller whats_new_controller dashboard_controller root_controller",
        "W09": "acme_challenges_controller",
        "W11": "chaos_controller sandbox_controller health_controller pwa_controller base_action_controller",
    },
    "app/controllers/concerns": {
        "W01": "jwt_authenticatable", "W02": "routable_actions", "W03": "sourcegraph_decorator",
        "W09": "kas_cookie", "W10": "toggle_subscription_action",
        "W11": """
            internal_redirect paginated_collection requires_allowlisted_monitoring_client render_service_results
            with_performance_bar workhorse_authorization continue_params floc_opt_out gitlab_recaptcha
            hotlink_interceptor static_object_external_storage check_initial_setup
            params_backward_compatibility request_payload_logger strong_pagination_params workhorse_authenticatable
        """,
    },
    "app/workers": {
        "W01": "x509_issuer_crl_check_worker x509_certificate_revoke_worker",
        "W02": "update_highest_role_worker", "W03": "post_receive", "W05": "merge_worker",
        "W08O": "container_expiration_policy_worker",
        "W11": "gitlab_service_ping_worker gitlab_performance_bar_stats_worker flush_counter_increments_worker",
    },
    "app/workers/concerns": {
        "W11": """
            worker_attributes worker_context reenqueuer each_shard_worker click_house_worker
            reactive_cacheable_worker cronjob_queue loop_with_runtime_limit
        """,
    },
    "app/helpers/routing": {"W11": "pseudonymization_helper"},
    "app/helpers": {
        "W01": "x509_helper cookies_helper", "W02": "visibility_level_helper",
        "W03": "mirror_helper graph_helper sourcegraph_helper", "W04": "timeboxes_helper",
        "W06": "sorting_titles_values_helper sorting_helper markup_helper whats_new_helper dashboard_helper explore_helper",
        "W08O": "container_expiration_policies_helper",
        "W11": """
            sidebars_helper appearances_helper page_layout_helper icons_helper tab_helper breadcrumbs_helper
            dropdowns_helper ai_context_helper button_helper dev_ops_report_helper webpack_helper
            form_helper instance_configuration_helper nav_helper pagination_helper time_zone_helper
            vite_helper workhorse_helper startupjs_helper stat_anchors_helper version_check_helper
            numbers_helper terms_helper time_helper tracking_helper
            colors_helper components_helper external_link_helper favicon_helper keyset_helper license_helper
            performance_bar_helper recaptcha_helper safe_params_helper url_helper
        """,
    },
    "app/graphql": {"W11": "cached_introspection_query"},
    "app/finders": {"W06": "uploader_finder", "D02": "union_finder"},
    "app/finders/autocomplete": {"W06": "routes_finder"},
    "app/finders/concerns": {
        "W05": "merged_at_filter",
        "W06": "finder_methods time_frame_filter created_at_filter updated_at_filter valid_or_default",
        "W11": "custom_attributes_filter",
    },
    "app/serializers": {"W11": "base_serializer entity_date_helper entity_request request_aware_entity"},
    "app/presenters": {
        "W09": "clusterable_presenter instance_clusterable_presenter",
        "W10": "sentry_error_presenter",
    },
    "app/graphql/types/security": {
        "W02": "configuration_type preferred_license_source_configuration_enum",
        "W07": "feature_type scan_feature_type secondary_feature_type",
        "W07R": "codequality_reports_comparer_type report_type_enum",
    },
    "app/graphql/types": {
        "W01": "access_level_type",
        "W06": "noteable_type todoable_interface",
        "W11": """
            base_field base_argument base_object base_enum countable_connection_type global_id_type
            query_type color_type date_type duration_type limited_countable_connection_type
            mutation_operation_mode_enum range_input_type time_type untrusted_regexp
            base_interface base_union countable_connection_helper query_complexity_type
            resolvable_interface timestamp_range_input_type
        """,
    },
    "app/graphql/resolvers": {
        "W06": "down_votes_count_resolver up_votes_count_resolver",
        "W07R": "codequality_reports_comparer_resolver",
        "W11": "base_resolver echo_resolver nil_resolver",
    },
    "app/graphql/resolvers/concerns": {
        "W10": "sentry_field_call_limit",
        "W11": "caching_array_resolver looks_ahead time_frame_helpers resolves_ids time_frame_arguments",
    },
    "app/graphql/mutations": {"W11": "base_mutation echo"},
    "app/graphql/mutations/concerns/mutations": {
        "W02": "resolves_resource_parent", "W04": "assignable validate_time_estimate",
        "W10": "resolves_subscription",
    },
    "app/channels": {"W11": "graphql_channel"},
    "app/uploaders": {
        "W06": "gitlab_uploader content_type_whitelist uploader_helper",
        "W10": "metric_image_uploader", "W11": "favicon_uploader", "D01": "deleted_object_uploader",
    },
    "app/validators": {
        "W01": "certificate_fingerprint_validator certificate_validator",
        "W03": "sha_validator", "W05": "line_code_validator", "W06": "html_safety_validator",
        "W11": """
            addressable_url_validator ip_cidr_validator ip_address_validator ip_cidr_array_validator
            cron_timezone_validator cron_validator public_url_validator untrusted_regexp_validator
        """,
        "D02": """
            json_schema_validator custom_uniqueness_validator exactly_one_present_validator
            abstract_path_validator nested_attributes_duplicates_validator any_field_validator
            bytesize_validator color_validator duration_validator future_date_validator iso8601_date_validator
        """,
    },
}
GITLAB_TASKS = {
    "W01": "bulk_add_permission",
    "W03": "keep_around praefect shell",
    "W06": "banzai",
    "W10": "smtp",
    "W11": """
        assets check cleanup color_schemes exclusive_lease feature_categories graphql
        graphql_introspection helpers info js_routes redis seed setup tcp_check workhorse
    """,
    "D01": "backup",
    "D02": "db",
}
FILE_OWNERS = {
    f"{directory}/{name}.rb": area
    for directory, groups in RUBY_UNITS.items()
    for area, names in groups.items()
    for name in names.split()
}
FILE_OWNERS.update({
    f"lib/tasks/gitlab/{task}.rake": area
    for area, tasks in GITLAB_TASKS.items()
    for task in tasks.split()
})
APP_SPECS = {
    "channels", "components", "controllers", "finders", "graphql", "helpers", "models", "policies",
    "presenters", "serializers", "services", "uploaders", "validators", "views", "workers",
}


def component_root(path):
    while path:
        if path in SOURCE_OWNERS:
            return SOURCE_OWNERS[path], "ce_component/" + path
        path = path.rpartition("/")[0]
    return None


def source_component(path):
    spec = path.startswith("spec/")
    exact = not spec or path.endswith("_spec.rb")
    if spec:
        # A Jest helper or development tool can have its own root with no implementation mirror.
        if direct := component_root(path):
            return direct
        if path.startswith("spec/tasks/gitlab/"):
            path = "lib/" + path.removeprefix("spec/")
            if path.endswith("_rake_spec.rb"):
                path = path.removesuffix("_rake_spec.rb") + ".rake"
        elif path.startswith("spec/lib/"):
            path = path.removeprefix("spec/")
        elif path.startswith("spec/frontend/"):
            path = "app/assets/javascripts/" + path.removeprefix("spec/frontend/")
        elif path.split("/")[1] in APP_SPECS:
            path = "app/" + path.removeprefix("spec/")
        if path.endswith("_spec.rb"):
            path = path.removesuffix("_spec.rb") + ".rb"
    if exact and path in FILE_OWNERS:
        return FILE_OWNERS[path], "ce_file/" + path
    return component_root(path.removesuffix(".rb")) or ("W11", "unclassified")


def domain(kind, key, op_paths):
    if key in REVIEWED:
        return REVIEWED[key], "reviewed"
    if kind == "graphql_operations":
        if key in OP_FIELDS:
            owner, field = OP_FIELDS[key]
            return owner, "ce_field/" + field
        by_source = operation_domain(op_paths[key])
        if by_source:
            return by_source
    if kind == "graphql_roots":
        value = key.split(".", 1)[1]
        if value in ("lifecycleCreate", "lifecycleDelete", "lifecycleUpdate"):
            return "W04", "ce_type/WorkItemLifecycle"
        if value in ("createAnnotation", "deleteAnnotation"):
            return "W11", "ce_type/MetricsDashboardAnnotation"
        if value in (
            "setValidityChecks",
            "setLicenseConfigurationSource",
            "securityTrainingUpdate",
            "securityConfiguration",
        ):
            return "W02", "ce_field/project_configuration"
    else:
        value = key
    if key in (
        "home/dashboard",
        "pages.dashboard.home",
        "pages.help.index",
        "pages.help.show",
    ):
        return "W06", "dashboard_or_help"
    fallback = "W11"
    if kind == "qa":
        stage, value = key.split("/", 6)[5:]
        fallback = QA_DEFAULT.get(stage.split("_")[0], "W11")
        subject = value.split("/")[0]
        if "/" in value:
            value = subject
    elif kind == "page_entry":
        value = key.removeprefix("pages.")
    elif kind == "rest":
        value = normalize(key)
        if "/ml/mlflow/" in value:
            return "W08", "mlflow"
        if "/feature_flags/" in value:
            return "W10", "feature_flags"
        if "/remote_mirrors" in value:
            return "W03", "remote_mirrors"
        # Protocol namespaces override embedded /projects, /files or /tags.
        if re.search(r"/(packages|registry|dependency_proxy)(?:/|$)", value):
            return "W08", "registry"
        if re.search(r"/(integrations|hooks)(?:/|$)", value):
            return "W10", "integration"
        if entity := re.search(r"/(merge_requests|issues|repository)(?:/|$)", value):
            root = entity[1]
            return {"merge_requests": "W05", "issues": "W04", "repository": "W03"}[root], root
        if re.match(r"[A-Z]+ /(?:admin|internal|application|version)(?:/|$)", value):
            return "W11", "administration"
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    text = re.sub("[^a-z0-9]+", " ", value.lower()).strip()
    if kind == "graphql_roots":
        for owner, pattern in ROOT_PATTERNS:
            if matched := pattern.search(text):
                return owner, "root/" + matched[0].strip()
    if re.search(r"\b(?:crm|customer relations|test case)\b", text):
        return "W04", "crm" if "test case" not in text else "test case"
    if re.search(r"\bwikis?\b", text):
        return "W06", "wiki"
    if "value stream" in text:
        return "W11", "value stream"
    for area, pattern in PATTERNS:
        match = pattern.search(text)
        if match:
            return area, match[0]
    return fallback, "qa_stage" if kind == "qa" else "unclassified"


GAP_ANCHORS = {
    "transfer of populated projects": "app/services/projects/transfer_service.rb",
    "administrative changes beyond the default project limit": "app/models/application_setting.rb",
    "LFS": "app/models/lfs_object.rb",
    "protected refs": "lib/api/protected_branches.rb",
    "boards": "lib/api/boards.rb",
    "merge requests": "lib/api/merge_requests.rb",
    "reviews": "app/services/merge_requests/approval_service.rb",
    "search": "lib/api/search.rb",
    "wiki": "lib/api/wikis.rb",
    "snippets": "lib/api/project_snippets.rb",
    "releases": "lib/api/releases.rb",
    "attachments": "app/uploaders/attachment_uploader.rb",
    "environments": "lib/api/environments.rb",
    "Pages": "lib/api/pages.rb",
    "integrations": "app/models/integration.rb",
    "webhooks": "lib/api/project_hooks.rb",
    "notifications": "app/services/notification_service.rb",
    "background jobs": "app/workers/concerns/application_worker.rb",
    "import/export": "lib/api/group_import.rb",
    "full paired page inventory": "app/assets/javascripts/pages/root/index.js",
    "native QA and schemas": "qa/qa/specs/features/api/3_create/merge_request/view_merge_requests_spec.rb",
}

LEGS = ["A", "B", "C", "converted_forward", "converted_reverse", "rollback"]


def contract(kind, key, anchor, owner, suite=None, hint="reviewed"):
    if owner in ("W07", "W08"):
        subject = key + " " + (anchor.split("#")[0] if kind == "graphql_operations" else "")
        words = re.sub(r"([a-z])([A-Z])", r"\1 \2", subject).lower()
        name = " " + re.sub("[^a-z0-9]+", " ", words) + " "
        if owner == "W07" and re.search(
            r" (?:runners?|jobs?|artifacts?|secure files?|traces?) ", name
        ):
            owner, hint = "W07R", "runner/" + hint
        if owner == "W08" and re.search(
            r" (?:containers?|oci|docker|registry repositories|registry repository|registry tags) ",
            name,
        ):
            owner, hint = "W08O", "oci/" + hint
    required = kind != "page_entry" and not kind.startswith("ce_")
    return {
        "kind": kind,
        "id": key,
        "suite": suite or EXPECTED[kind][2],
        "domain": owner,
        "routing_hint": hint,
        "ce_source": anchor,
        "candidate_source": None,
        "implementation": "needs_review",
        "scenario_ids": [],
        "fixture": None,
        "clients": [],
        "roles": [],
        "data_states": [],
        "disposition": "required" if required else "needs_review",
        "required_legs": LEGS if required else [],
        "severity": "P0",
        "exclusion": None,
    }
