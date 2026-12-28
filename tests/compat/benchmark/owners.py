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
    """,
    "W02": "lib/gitlab/org_mover lib/gitlab/visibility_level",
    "W03": """
        app/models/remote_mirror app/services/remote_mirrors lib/api/remote_mirrors
        app/assets/javascripts/editor lib/gitlab/checks lib/gitlab/push_options
    """,
    "W04": """
        app/models/concerns/relative_positioning app/models/concerns/time_trackable
        app/models/concerns/timebox app/services/quick_actions lib/gitlab/quick_actions
        lib/gitlab/relative_positioning
    """,
    "W06": """
        app/assets/javascripts/content_editor app/assets/javascripts/highlight_js
        app/controllers/banzai app/services/markup lib/banzai lib/kramdown lib/rouge
        lib/gitlab/asciidoc lib/gitlab/gfm lib/gitlab/markup_helper lib/gitlab/reference_extractor
    """,
    "W07": "lib/gitlab/config/entry",
    "W08": """
        app/models/ml app/models/container_expiration_policy app/services/ml
        app/services/container_expiration_policies lib/api/ml lib/api/go_proxy lib/gitlab/harbor
    """,
    "W09": "lib/gitlab/kas lib/gitlab/lets_encrypt app/services/cloud_seed",
    "W10": """
        lib/api/mobile_push_subscriptions lib/gitlab/mobile_push lib/gitlab/mail_room
        lib/gitlab/chat lib/gitlab/slash_commands lib/gitlab/zentao lib/grafana lib/microsoft_teams lib/atlassian
    """,
    "W11": """
        app/controllers/graphql_controller app/graphql/gitlab_schema app/models/appearance
        app/services/click_house app/services/service_ping lib/click_house lib/service_ping
        lib/system_check lib/gitlab/audit lib/gitlab/cache lib/gitlab/etag_caching
        lib/gitlab/graphql lib/gitlab/health_checks lib/gitlab/instrumentation
        lib/gitlab/memory lib/gitlab/middleware lib/gitlab/pagination lib/gitlab/redis
        lib/gitlab/topology_service_client lib/gitlab/tracking lib/gitlab/usage
        lib/gitlab/workhorse lib/peek
    """,
    "D01": "lib/backup lib/tasks/gitlab/backup lib/object_storage",
    "D02": "lib/gitlab/sql lib/gitlab/query_limiting lib/unnested_in_filters lib/tasks/gitlab/db",
}
SOURCE_OWNERS = {root: area for area, roots in SOURCE_COMPONENTS.items() for root in roots.split()}


def source_component(path):
    if path.startswith("spec/") and path.endswith("_spec.rb"):
        path = path.removesuffix("_spec.rb")
    if path.startswith("spec/lib/"):
        path = path.removeprefix("spec/")
    elif path.startswith("spec/frontend/"):
        path = "app/assets/javascripts/" + path.removeprefix("spec/frontend/")
    elif path.startswith(("spec/models/", "spec/services/", "spec/controllers/", "spec/graphql/")):
        path = "app/" + path.removeprefix("spec/")
    path = path.removesuffix(".rb")
    while path:
        if path in SOURCE_OWNERS:
            return SOURCE_OWNERS[path], "ce_component/" + path
        path = path.rpartition("/")[0]
    return "W11", "unclassified"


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
