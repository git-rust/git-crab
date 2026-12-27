"""Evidence and roadmap links for the installed REST route inventory."""

from collections import defaultdict
import json
import re
import subprocess

from public_tracking import followup


CE_REVISION = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
HTTP_METHODS = "GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS"
ROUTE_REFERENCE = re.compile(rf"\b({HTTP_METHODS}) +(/?[a-zA-Z][^\s\"'`?]+)")
SPEC_REFERENCE = re.compile(rf"\b(?:describe|context)\s+['\"](?:{HTTP_METHODS}) /")


# A probe names the client actually exercised and the exact CE routes it calls.
# These are source references, not pass results for an arbitrary Forge revision.
PROBES = (
    ("tests/server/merge_request_versions/rebase.rs", "Rust paired same-project rebase", "rebase", (
        "PUT /projects/:/merge_requests/:/rebase", "GET /projects/:/merge_requests/:",
        "GET /projects/:/merge_requests/:/versions", "GET /projects/:/repository/commits/:",
        "GET /projects/:/repository/branches/:", "GET /projects/:/repository/tree",
        "GET /projects/:/repository/files/:", "GET /projects/:/pipelines", "GET /projects/:/events",
    )),
    ("tests/compat/route_observations.py", "Synthetic integration client", "integrations", (
        "PUT /projects/:/integrations/asana", "PUT /groups/:/integrations/asana",
    )),
    ("tests/compat/route_observations.py", "Synthetic slash-ref client", "ci_artifacts_and_variables", (
        "GET /projects/:/jobs/artifacts/:/raw/*",
    )),
    ("tests/compat/route_observations.py", "Synthetic repository metadata client", "repository_history", (
        "HEAD /projects/:/repository/files/:",
    )),
    ("tests/server/integration_trackers.rs", "Rust issue tracker links and permissions", "integrations", (
        "POST /markdown", "PUT /groups/:/integrations/redmine", "DELETE /groups/:/integrations/:",
        "PUT /projects/:/integrations/bugzilla", "PUT /projects/:/integrations/clickup",
        "PUT /projects/:/integrations/custom-issue-tracker", "PUT /projects/:/integrations/ewm",
        "PUT /projects/:/integrations/linear", "PUT /projects/:/integrations/phorge",
        "PUT /projects/:/integrations/redmine", "PUT /projects/:/integrations/youtrack",
        "PUT /groups/:/integrations/zentao",
        "DELETE /projects/:/integrations/:",
    )),
    ("tests/server/integration_services.rs", "Rust CI and issue service delivery", "integrations", (
        "PUT /projects/:/integrations/jenkins", "PUT /projects/:/integrations/drone-ci",
        "PUT /projects/:/integrations/buildkite", "PUT /projects/:/integrations/packagist",
        "PUT /projects/:/integrations/squash-tm",
        "PUT /projects/:/integrations/bamboo", "PUT /projects/:/integrations/teamcity",
        "PUT /projects/:/integrations/diffblue-cover", "PUT /projects/:/integrations/harbor",
    )),
    ("tests/server/integration_tasks.rs", "Rust push integrations and inheritance", "integrations", (
        "PUT /projects/:/integrations/asana", "PUT /groups/:/integrations/asana",
        "PUT /projects/:/integrations/assembla", "PUT /groups/:/integrations/assembla",
        "PUT /projects/:/integrations/pivotaltracker", "PUT /groups/:/integrations/pivotaltracker",
    )),
    ("tests/server/integration_mobile.rs", "Rust protected release credentials", "integrations", (
        "PUT /projects/:/integrations/apple-app-store", "PUT /projects/:/integrations/google-play",
    )),
    ("tests/server/integration_delivery.rs", "Rust chat delivery", "integrations", (
        "PUT /projects/:/integrations/telegram", "PUT /projects/:/integrations/matrix",
        "PUT /projects/:/integrations/campfire",
    )),
    ("tests/server/integration_mail.rs", "Rust email delivery", "integrations", (
        "PUT /projects/:/integrations/emails-on-push", "PUT /projects/:/integrations/pipelines-email",
    )),
    ("tests/server/integration_irker.rs", "Rust Irker TCP delivery", "integrations", (
        "PUT /projects/:/integrations/irker",
    )),
    ("tests/server/integration_datadog.rs", "Rust Datadog events", "integrations", (
        "PUT /projects/:/integrations/datadog",
    )),
    ("tests/server/integration_jira.rs", "Rust Jira links and transitions", "integrations", (
        "PUT /projects/:/integrations/jira", "PUT /groups/:/integrations/jira",
    )),
    ("tests/server/integration_commands.rs", "Rust Mattermost command authorization", "integrations", (
        "PUT /projects/:/integrations/mattermost-slash-commands",
        "POST /projects/:/integrations/mattermost_slash_commands/trigger",
        "POST /projects/:/services/mattermost_slash_commands/trigger",
    )),
    ("tests/server/commit_statuses.rs", "Rust commit status integration", "integrations", (
        "GET /projects/:/repository/commits/:/statuses", "POST /projects/:/statuses/:",
    )),
    ("tests/server/integrations.rs", "Rust client integration settings", "integrations", (
        "GET /projects/:/integrations", "GET /projects/:/integrations/:",
        "GET /projects/:/services/:", "DELETE /projects/:/services/:",
        "PUT /projects/:/services/slack", "PUT /projects/:/integrations/mattermost",
        "PUT /groups/:/integrations/mattermost",
    )),
    ("tests/server/graphql_projects.rs", "Rust REST and GraphQL integration", "rest_contracts", (
        "GET /metadata", "GET /version", "GET /user", "POST /projects", "GET /projects/:", "PUT /projects/:",
        "POST /projects/:/members",
        "DELETE /projects/:/members/:", "POST /users/:/personal_access_tokens",
    )),
    ("tests/server/time_tracking.rs", "Rust REST and GraphQL integration", "rest_contracts", (
        "GET /projects/:/issues/:/time_stats", "POST /projects/:/issues/:/time_estimate",
        "POST /projects/:/issues/:/reset_time_estimate", "POST /projects/:/issues/:/add_spent_time",
        "POST /projects/:/issues/:/reset_spent_time", "GET /projects/:/merge_requests/:/time_stats",
        "POST /projects/:/merge_requests/:/time_estimate", "POST /projects/:/merge_requests/:/reset_time_estimate",
        "POST /projects/:/merge_requests/:/add_spent_time", "POST /projects/:/merge_requests/:/reset_spent_time",
    )),
    ("tests/compat/paired_fixture.py", "Python urllib REST", "replacement_audit", (
        "GET /version", "POST /groups", "GET /groups/:", "GET /groups/:/subgroups",
        "POST /groups/:/members", "POST /projects", "GET /projects/:", "GET /projects/:/members/all",
        "POST /projects/:/issues", "GET /projects/:/issues/:", "GET /projects/:/issues/:/notes",
        "POST /projects/:/issues/:/notes", "POST /projects/:/merge_requests",
        "GET /projects/:/merge_requests", "GET /projects/:/merge_requests/:",
        "GET /projects/:/merge_requests/:/notes", "GET /projects/:/merge_requests/:/notes/:",
        "POST /projects/:/merge_requests/:/notes", "POST /projects/:/pipeline",
    )),
    ("tests/compat/run.py", "Python urllib REST and original CE schemas", "native_qa", (
        "GET /projects", "POST /projects",
        "GET /projects/:/repository/branches", "GET /projects/:/repository/branches/:",
        "GET /projects/:/repository/commits", "GET /projects/:/repository/commits/:",
        "GET /projects/:/repository/tags", "GET /projects/:/repository/tags/:",
        "POST /projects/:/repository/tags", "GET /projects/:/issues",
        "POST /projects/:/issues", "GET /projects/:/issues/:",
        "GET /projects/:/milestones", "POST /projects/:/milestones", "GET /projects/:/milestones/:",
        "GET /projects/:/releases", "POST /projects/:/releases", "GET /projects/:/releases/:",
    )),
    ("tests/compat/native.py", "Original GitLab QA (--suite api)", "native_qa", (
        "GET /projects/:/repository/branches", "POST /projects/:/repository/branches",
        "DELETE /projects/:/repository/branches/:",
    )),
    ("tests/namespaces.py", "python-gitlab", "membership", (
        "POST /groups", "GET /groups/:", "PUT /groups/:",
        "GET /groups/:/subgroups", "GET /groups/:/descendant_groups", "GET /groups/:/projects",
        "GET /groups/:/members", "POST /groups/:/members", "GET /groups/:/members/all",
        "GET /projects/:", "GET /projects/:/members", "GET /projects/:/members/all",
    )),
    ("tests/compat/mr_reviewers.py", "Python urllib REST", "merge_requests", (
        "GET /projects/:/merge_requests", "POST /projects/:/merge_requests",
        "PUT /projects/:/merge_requests/:", "GET /projects/:/merge_requests/:/reviewers",
        "GET /projects/:/merge_requests/:/participants",
        "POST /projects/:/merge_requests/:/approve", "POST /projects/:/merge_requests/:/unapprove",
    )),
    ("tests/compat/create_migration_fixture.py", "Python urllib REST", "project_transfer_and_publication", (
        "POST /projects/:/export", "GET /projects/:/export", "GET /projects/:/export/download",
        "POST /projects/:/issues/:/notes", "POST /projects/:/merge_requests/:/notes",
    )),
    ("tests/compat/ci_input_regex.py", "Python urllib REST", "ci_configuration", (
        "POST /projects/:/ci/lint",
    )),
    ("tests/compat/ci_pipeline_inputs.py", "Python urllib REST", "pipeline", (
        "POST /projects/:/pipeline", "GET /projects/:/pipelines",
        "POST /projects/:/pipeline_schedules", "GET /projects/:/pipeline_schedules",
        "GET /projects/:/pipeline_schedules/:", "PUT /projects/:/pipeline_schedules/:",
        "DELETE /projects/:/pipeline_schedules/:",
    )),
    ("tests/compat/ci_schedule_project_transfer.py", "Python urllib REST", "pipeline_schedules", (
        "POST /projects/:/pipeline_schedules/:/take_ownership",
        "GET /projects/:/pipeline_schedules/:/pipelines",
    )),
    ("tests/compat/ci_deployments.py", "Python urllib REST and original CE schemas", "deployment", (
        "GET /projects/:/environments", "GET /projects/:/environments/:",
        "GET /projects/:/deployments", "GET /projects/:/deployments/:",
        "GET /projects/:/pipelines/:", "GET /projects/:/pipelines/:/jobs",
        "GET /projects/:/jobs/:/trace",
    )),
    ("tests/compat/ci_artifact_access.py", "Python urllib REST", "ci_artifacts_and_variables", (
        "GET /projects/:/jobs/:/artifacts", "DELETE /projects/:/jobs/:/artifacts",
    )),
    ("tests/compat/runner_registration.py", "Python urllib REST", "runner", (
        "POST /user/runners", "GET /projects/:/runners", "DELETE /runners/:", "GET /user",
    )),
    ("tests/compat/runner_registration.py", "Official GitLab Runner register and verify", "runner", (
        "POST /runners/verify",
    )),
    ("tests/ci_job_protocol.py", "Python Runner protocol fixture", "runner", (
        "POST /jobs/request", "PATCH /jobs/:/trace", "PUT /jobs/:",
    )),
    ("tests/compat/generic_packages.py", "Python urllib binary HTTP, curl and wget", "package_registry", (
        "GET /projects/:/packages/generic/:/*/(*/):", "PUT /projects/:/packages/generic/:/*/(*/):",
    )),
    ("tests/compat/generic_packages.py", "Python urllib REST", "package_registry", (
        "GET /projects/:/packages", "GET /projects/:/packages/:",
        "GET /projects/:/packages/:/package_files", "GET /projects/:/packages/:/package_files/:/download",
        "DELETE /projects/:/packages/:", "DELETE /projects/:/packages/:/package_files/:",
    )),
    ("tests/compat/npm_project_registry.py", "npm", "package_registry", (
        "GET /projects/:/packages/npm/*", "GET /projects/:/packages/npm/*/-/*", "PUT /projects/:/packages/npm/:",
    )),
)

# Resource names from the normalized URI, with the tracking level made explicit
# in the output. A resource family does not establish that its callers are known.
RESOURCE_FAMILIES = (
    ("membership", "members invitations invited_groups access_requests share share_locations"),
    ("credentials", "personal_access_tokens access_tokens applications oauth iam impersonation_tokens keys gpg_keys "
     "deploy_keys deploy_tokens service_accounts project_deploy_keys"),
    ("git_transport", "lfs"),
    ("branch_tag_protection", "protected_branches protected_tags branches merged_branches tags"),
    ("repository_history", "commits tree blobs files blame contributors languages changed_paths changelog "
     "diff_stats diverging_commits repository health web_commits"),
    ("profile", "status avatar emails preferences"),
    ("work_items", "issues work_items issue_links issues_statistics"),
    ("repository_lifecycle", "fork forks archive compare merge_base housekeeping repository_size "
     "statistics transfer restore remote_mirrors repository_storage_moves project_repository_storage_moves"),
    ("webhooks", "hooks"),
    ("merge_requests", "merge_requests approvals approval_rules"),
    ("ci_configuration", "ci templates catalog"),
    ("container_registry", "registry container_registry container_registry_event"),
    ("pipeline", "pipeline pipelines triggers statuses resource_groups"),
    ("package_registry", "packages dependency_proxy debian_distributions"),
    ("integrations", "integrations services external_status_checks alert_management_alerts error_tracking slack mcp "
     "feature_flags feature_flags_user_lists feature_flags_settings"),
    ("instance_administration", "admin internal organizations sidekiq broadcast_messages databases features "
     "application custom_attributes settings usage_data"),
    ("runner", "jobs job runners runner_managers"),
    ("pipeline_schedules", "pipeline_schedules"),
    ("notifications", "notification_settings todos events"),
    ("ci_artifacts_and_variables", "artifacts variables secure_files job_token_scope"),
    ("planning_metadata", "labels milestones boards iterations glql"),
    ("deployment", "environments deployments freeze_periods cluster_agents clusters discover-cert-based-clusters "
     "terraform"),
    ("project_content", "wikis wiki_pages snippets releases uploads search"),
    ("project_transfer_and_publication", "pages pages_access import imports export export_relations "
     "relation-imports bulk_imports offline_imports offline_exports geo vscode ml"),
)

FAMILIES = {resource: subsystem for subsystem, resources in RESOURCE_FAMILIES
            for resource in resources.split()}


def normalize_ce_path(path):
    path = re.sub(r":[A-Za-z_][A-Za-z0-9_]*", ":", path)
    return re.sub(r"\*[A-Za-z_][A-Za-z0-9_]*", "*", path)


def route_aliases(routes):
    aliases = defaultdict(set)
    for method, template in routes:
        forms = [template]
        for group in re.findall(r"\(([^()]+)\)", template):
            forms = [form.replace(f"({group})", value, 1) for form in forms for value in ("", group)]
        for form in forms + [template]:
            aliases[(method, form)].add((method, template))
    return aliases


def route_patterns(aliases):
    patterns = defaultdict(list)
    for (method, template), signatures in aliases.items():
        expression = re.escape(template).replace(":", "[^/]+").replace(r"\*", ".+")
        score = (template.count("*"), template.count(":"))
        patterns[method].append((re.compile(expression), score, signatures))
    return patterns


def match_observed_route(patterns, method, path):
    candidates = [(score, signatures) for pattern, score, signatures in patterns[method]
                  if pattern.fullmatch(path)]
    if candidates:
        strongest = min(score for score, _ in candidates)
        signatures = set().union(*(entries for score, entries in candidates if score == strongest))
        if len(signatures) == 1:
            return next(iter(signatures))
    return None


def upstream_evidence(checkout, routes):
    """Find method/path examples and request spec groups in the pinned CE tree."""
    revision = subprocess.check_output(
        ["git", "-C", checkout, "rev-parse", f"{CE_REVISION}^{{commit}}"], text=True,
    ).strip()
    if revision != CE_REVISION:
        raise ValueError(f"Unexpected source revision {revision}")
    references = subprocess.run(
        ["git", "-C", checkout, "grep", "-nIE", rf"({HTTP_METHODS}) /?[a-zA-Z]", CE_REVISION,
         "--", "doc/api", "spec/requests", "qa/qa/specs"],
        text=True, capture_output=True, check=True,
    ).stdout
    spec_calls = subprocess.run(
        ["git", "-C", checkout, "grep", "-nIE", r"(get|post|put|delete|patch|head|options) +api\(['\"]/",
         CE_REVISION, "--", "spec/requests"], text=True, capture_output=True, check=True,
    ).stdout
    call = re.compile(r"\b(get|post|put|delete|patch|head|options) +api\((['\"])(/[^\r\n]+?)\2")
    aliases = route_aliases(routes)
    patterns = route_patterns(aliases)
    evidence = defaultdict(dict)

    def collect(source_file, line, method, path, kind, client, concrete=False):
        path = "/" + path.lstrip("/")
        if path.startswith("/api/v4/"):
            path = path.removeprefix("/api/v4")
        path = re.sub(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", ":", path)
        template = normalize_ce_path(path.rstrip(".,;"))
        candidates = aliases.get((method, template), ())
        signature = next(iter(candidates)) if len(candidates) == 1 else None
        if not signature and concrete:
            signature = match_observed_route(patterns, method, template)
        if signature:
            probe = {"kind": kind, "source": source_file, "line": int(line), "client": client}
            evidence[signature].setdefault((kind, source_file), probe)

    for record in references.splitlines():
        _, source_file, line, contents = record.split(":", 3)
        if source_file.startswith("doc/api/") and source_file.endswith(".md"):
            kind, client = "documented_request", "GitLab CE REST API (documented request)"
        elif source_file.endswith("_spec.rb") and SPEC_REFERENCE.search(contents):
            kind, client = "upstream_request_spec", "RSpec request client"
        else:
            continue
        for method, path in ROUTE_REFERENCE.findall(contents):
            collect(source_file, line, method, path, kind, client)

    for record in spec_calls.splitlines():
        _, source_file, line, contents = record.split(":", 3)
        for method, _, path in call.findall(contents):
            path = re.sub(r"#\{[^{}]+\}", ":", path).split("?", 1)[0]
            collect(source_file, line, method.upper(), path, "upstream_request_spec", "RSpec request client", True)

    source_file = "doc/api/openapi/openapi_v3.yaml"
    specification = subprocess.check_output(
        ["git", "-C", checkout, "show", f"{CE_REVISION}:{source_file}"], text=True,
    )
    # Read only the generated document's path and method keys at their fixed indentation.
    path_key = re.compile(r'  "(/api/v4/[^"\n]+)":')
    operation_key = re.compile(rf"    ({HTTP_METHODS.lower()}):")
    current_path = None
    in_paths = False
    for line, text in enumerate(specification.splitlines(), start=1):
        if text == "paths:":
            in_paths = True
        elif in_paths and text and not text.startswith(" "):
            break
        elif in_paths and text.startswith("  ") and len(text) > 2 and text[2] != " ":
            match = path_key.fullmatch(text)
            current_path = match[1] if match else None
        elif in_paths and current_path and (match := operation_key.fullmatch(text)):
            collect(source_file, line, match[1].upper(), current_path, "openapi_operation", "GitLab CE REST API (OpenAPI)")

    return {signature: list(probes.values()) for signature, probes in evidence.items()}


def browser_evidence(capture, routes):
    """Map observed API requests from the synthetic CE browser fixture."""
    report = json.loads(capture.read_text())
    if report["side"] != "ce" or report["revision"] not in {CE_REVISION, CE_REVISION[:11]}:
        raise ValueError(f"Unexpected CE browser fixture revision in {capture}")
    namespace = "/namespaces/$user/" + report["fixture"]["path"].split("/", 1)[1]
    patterns = route_patterns(route_aliases(routes))
    evidence = defaultdict(set)
    for row in report["results"]:
        for method, path, status, *_ in row["contract"]["requests"]:
            if not path.startswith("/api/v4/"):
                continue
            path = path.removeprefix("/api/v4")
            # The capture decodes the URL-encoded fixture namespace before redacting its owner.
            request = re.sub(rf"^{re.escape(namespace)}(?=/|$)", "/namespaces/$project_id", path)
            signature = match_observed_route(patterns, method, request)
            if signature:
                evidence[signature].add((row["page"], row["viewport"], status))
    return {signature: [{"client": "GitLab CE frontend in Chromium", "page": page,
                         "viewport": viewport, "status": status}
                        for page, viewport, status in sorted(observations)]
            for signature, observations in evidence.items()}


def protocol_client(method, path):
    package_clients = {
        "cargo": "Cargo", "composer": "Composer", "conan": "Conan", "debian": "APT",
        "go": "Go module client", "helm": "Helm", "maven": "Maven", "npm": "npm",
        "nuget": "NuGet", "pypi": "pip and Twine", "rpm": "RPM package client", "rubygems": "RubyGems and Bundler",
        "terraform": "Terraform", "generic": "Generic package HTTP client",
    }
    package = re.search(r"(?:^|/)packages/([a-z]+)(?:/|$)", path)
    if package and package[1] in package_clients:
        return package_clients[package[1]], "Package Registry"
    if path == "/runners" and method in {"POST", "DELETE"}:
        return "GitLab Runner", "Runner"
    protocols = (
        (r"^/jobs/", "GitLab Runner", "Runner"),
        (r"^/runners/(managers|router/discovery|reset_authentication_token|verify)$", "GitLab Runner", "Runner"),
        (r"^/job(/|$)", "CI job REST client", "CI job token"),
        (r"/vscode/settings_sync", "Visual Studio Code", "VS Code settings sync"),
        (r"/ml/mlflow/api/", "MLflow", "Model Registry"),
        (r"/feature_flags/unleash/", "Unleash SDK", "Feature Flags"),
        (r"^/mcp$", "MCP client", "GitLab MCP server"),
        (r"^/container_registry_event(/|$)", "Container Registry", "Container Registry"),
        (r"/dependency_proxy/", "Container client", "Dependency Proxy"),
        (r"/(integrations|services)/mattermost_slash_commands/trigger$", "Mattermost", "Slash Commands"),
        (r"^/slack/trigger$", "Slack", "Slash Commands"),
    )
    for expression, client, feature in protocols:
        if re.search(expression, path):
            return client, feature
    return None


def internal_client(path):
    clients = (
        ("/internal/agents/", "GitLab Agent Server"),
        ("/internal/kubernetes/", "GitLab Agent Server"),
        ("/internal/pages", "GitLab Pages"),
        ("/internal/ci/", "GitLab Runner or CI service"),
        ("/internal/gitaly/", "Gitaly"),
        ("/internal/workhorse/", "GitLab Workhorse"),
        ("/internal/mail_room/", "Mailroom"),
        ("/internal/org_mover/", "GitLab organization migration service"),
        ("/internal/shellhorse/", "GitLab Shell and Workhorse"),
    )
    for prefix, client in clients:
        if path.startswith(prefix):
            return client
    if re.fullmatch(r"/internal/(allowed|authorized_certs|authorized_keys|check|discover|lfs|"
                    r"lfs_authenticate|personal_access_token|post_receive|pre_receive|two_factor_\w+)", path):
        return "GitLab Shell or Gitaly"
    return None


def tracking(path, section):
    """Classify the resource named by the URI without inferring a caller."""
    segments = path.strip("/").replace("(-/)", "").split("/")
    scope = segments[0]
    if scope in {"jobs", "job"} and "artifacts" in segments:
        return FAMILIES["artifacts"]
    if scope in {"projects", "groups", "group", "users", "user", "namespaces"}:
        resources = [part for part in segments[1:] if part not in {":", "-", ""}]
        if resources and resources[0] in {"archive", "unarchive", "restore"}:
            return "namespace_lifecycle"
        if resources and resources[0] == "repository" and len(resources) > 1:
            resources = resources[1:]
        if "artifacts" in resources and resources[0] == "jobs":
            return FAMILIES["artifacts"]
        if resources and resources[0] == "packages" and len(resources) > 1:
            if resources[1] in {"composer", "conan", "maven", "nuget", "pypi", "rubygems"}:
                return "package_registry"
        if resources and resources[0] in FAMILIES:
            return FAMILIES[resources[0]]
    elif scope in FAMILIES:
        if scope == "packages" and len(segments) > 1 and segments[1] in {
            "composer", "conan", "maven", "nuget", "pypi", "rubygems",
        }:
            return "package_registry"
        return FAMILIES[scope]
    if section in {"groups_namespaces", "users_credentials", "admin_internal"}:
        return section
    if path in {"/projects", "/projects/:"}:
        return "project_lifecycle"
    return section


def route_evidence(ce, repository):
    evidence = defaultdict(list)
    for file, client, key, routes in PROBES:
        if not (repository / file).is_file():
            raise ValueError(f"Missing REST evidence source: {file}")
        for signature in routes:
            method, path = signature.split(" ", 1)
            if (method, path) not in ce:
                raise ValueError(f"Evidence refers to a route outside the CE registry: {signature}")
            evidence[(method, path)].append({"test": file, "client": client, **followup(key)})
    return evidence
