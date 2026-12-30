"""Plan GitLab FOSS 19.6.2 examples from the pinned original RSpec declarations."""
import hashlib
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / "tests/fixtures/ce-19.6.2"
IDS = FIXTURES / "ce-19.6.2-contract-ids.json"
DECLARATIONS = HERE / "declarations.json"
DECLARATIONS_SHA256 = "e87c7c5e99da4dca1cbe27d792caa28fefbcc0c48716e693d16b25859bd35d61"

# Upstream :only gates with empty CI_PROJECT_NAME, CI_JOB_NAME and QA_RUN_TYPE
# on a local host. Submit these examples too. RSpec determines their actual status.
LOCAL_PENDING = {
    "gitlab_migration_large_project", "import_large_github_repo",  # import-metrics
    "rate_limits",  # e2e-test-on-omnibus
    "pull_container_registry_image",  # staging subdomain
}


# Files whose original examples create a project or group Runner. QA does this
# even for shell jobs via docker run --privileged. The Docker executor also
# mounts the host socket (qa/qa/service/docker_run/gitlab_runner.rb:43–44).
SHELL_RUNNER = {
    "clone_using_deploy_key", "custom_variable", "deprecated_registration_token",
    "deprecated_unregister_runner", "endpoint_coverage", "expose_job_artifacts_in_mr",
    "file_variable", "file_variable_downstream_pipeline", "group_runner_counts",
    "group_runner_status_counts", "include_multiple_files_from_a_project",
    "include_multiple_files_from_multiple_projects", "job_artifacts_access_keyword",
    "job_downloads_artifacts", "merge_mr_when_pipline_is_blocked",
    "merge_request_set_to_auto_merge", "parent_child_pipelines_dependent_relationship",
    "parent_child_pipelines_independent_relationship",
    "pass_dotenv_variables_to_downstream_via_bridge", "pipeline_status_emails",
    "pipeline_with_protected_variable", "push_options_mwps", "raw_variables_defined_in_yaml",
    "register_group_runner", "register_project_runner", "run_component_in_project_pipeline",
    "run_pipeline_with_manual_jobs", "trigger_child_pipeline_with_manual", "trigger_matrix",
    "unlocking_job_artifacts_across_parent_child_pipelines", "unregister_runner",
    "user_can_bulk_delete_artifacts",
}
DOCKER_RUNNER = {
    "composer_registry", "conan_repository", "container_registry", "dependency_proxy",
    "generic_repository", "maven_group_level", "maven_project_level", "new_static_page",
    "nuget_group_level", "nuget_project_level", "pypi_repository", "release_with_glab",
    "release_with_release_cli", "rubygems_registry", "terraform_module_registry",
}
CI_TOKEN_ONLY = {
    "helm_registry", "maven_gradle_repository", "npm_group_level", "npm_instance_level",
    "npm_project_level",
}


def runner_services(path, name, index):
    if name == "create_project_with_auto_devops" or (
            name == "container_registry" and "/browser_ui/5_package/container_registry/saas/" in path):
        return ["runner", "instance_runner"]
    if name in SHELL_RUNNER or (name == "webhook_events" and index == "1:1:8"):
        return ["runner", "privileged_runner"]
    if name in DOCKER_RUNNER or (name in CI_TOKEN_ONLY and index == "1:1:1:1"):
        return ["runner", "privileged_runner", "docker_executor"]
    return []


def ordinary(path, name, tags):
    if "/9_tenant_scale/cells/" in path:
        if name in {"cell_uniqueness", "project_exists"}:
            return ["gdk_cells"], "Requires two local GDK installations with separate cell databases"
        if name == "login_across_multiple_cells":
            return ["gdk_cells"], "QA creates its own two GitLab cells instead of exercising the selected target"
        return ["gdk_cells"], "Requires two connected GDK cell endpoints on separate ports"
    if name == "create_project_with_auto_devops":
        return ["gcloud"], "Requires a Google Cloud Kubernetes cluster and a GitLab agent"
    if name == "terraform_module_registry":
        return ["external_gitlab"], "Imports the terraform-module-test repository from GitLab.com"
    if "oauth" in tags:
        return ["oauth_consumer"], "Requires a second GitLab configured as the OAuth and OIDC consumer"
    if "requires_praefect" in tags:
        return ["praefect"], "Requires a named Praefect repository storage"
    if name == "jenkins_build_status":
        return ["jenkins"], "QA requires a private third-party registry image for Jenkins"
    if name == "pull_container_registry_image":
        return ["staging_registry"], ""
    if name == "container_registry" and "/browser_ui/" in path:
        return ["registry", "dind"], "Requires a SaaS instance runner with Docker-in-Docker and registry metadata"
    return [], ""


def orchestrated(path, name, index, tags):
    if "smtp" in tags:
        return "smtp", "Test::Integration::SMTP", ["smtp", "mailhog"], ""
    if name == "webhook_events":
        return "webhooks", "Test::Integration::Integrations", ["smocker"], ""
    if name == "metrics":
        return "metrics", "Test::Integration::Metrics", ["puma_metrics", "sidekiq_metrics"], ""
    if name == "service_ping_disabled":
        return "service_ping_disabled", "Test::Integration::ServicePingDisabled", ["service_ping_disabled"], ""
    if "/1_manage/migration/" in path:
        if name == "gitlab_migration_user_contribution_reassignment":
            return "migrations", "Test::Integration::ImportWithSMTP", ["source_gitlab", "smtp", "mailhog"], ""
        return "migrations", "Test::Integration::Import", ["source_gitlab"], ""
    if "repository_storage" in tags:
        services = ["gitaly", "secondary_storage"]
        reason = "Requires a second configured Gitaly storage for the fork"
        if name == "changing_repository_storage" and index != "1:1:1:1:1":
            services.append("praefect")
            reason = "Requires a Gitaly cluster behind Praefect and standalone storage for the move"
        elif name != "move_project_create_fork":
            reason = "Requires two Gitaly storages and access to the gitlab container's Gitaly replication log"
        return "repository_storage", "Test::Instance::RepositoryStorage", services, reason
    if "gitaly_cluster" in tags:
        return ("gitaly", "Test::Integration::GitalyCluster", ["gitaly_cluster", "praefect"],
                "Requires Praefect and independently controllable Gitaly replicas")
    if name == "gitaly_mtls":
        return ("gitaly", "Test::Integration::Mtls", ["gitaly", "mtls"],
                "Requires a separate Gitaly node with mutual TLS and trusted client certificates")
    if name == "settings_sync_web_ide":
        return ("webide", "Test::Integration::Mtls", ["https", "mtls"],
                "Web IDE extension settings require a trusted secure browser context in the mTLS scenario")
    if name == "dependency_proxy":
        return ("registry", "Test::Integration::Registry", ["registry", "dependency_proxy", "dind"],
                "Requires the Dependency Proxy, Docker-in-Docker and calls to Docker Hub")
    if name == "container_registry":
        if "registry" in tags:
            return ("registry", "Test::Integration::Registry", ["registry", "dind"],
                    "Requires a configured container registry and Docker-in-Docker")
        return ("registry", "Test::Integration::RegistryTLS", ["registry", "dind", "tls"],
                "Requires a TLS registry trusted by the Docker-in-Docker service")
    if "github" in tags:
        return ("integrations", "Test::Integration::Import", ["github", "smocker", "tls"],
                "Requires the upstream GitHub import fixtures served by Smocker over isolated TLS")
    if "jira" in tags:
        return ("integrations", "Test::Integration::Jira", ["jira"],
                "Requires an isolated Jira server with the upstream project and users")
    if name in {"register", "log_into_gitlab_via_ldap"}:
        return ("identity", "Test::Integration::LDAPNoTLS", ["ldap"],
                "Requires a configured LDAP directory seeded with the GitLab QA users")
    if name == "login_via_instance_wide_saml_sso":
        return ("identity", "Test::Integration::InstanceSAML", ["saml"],
                "Requires a SAML identity provider and instance-wide SSO configuration")
    if name == "new_static_page":
        return ("pages", "Test::Instance::GitlabPages", ["pages"],
                "Requires GitLab Pages and sandbox hostname routing to the Pages server")
    if "geo" in tags:
        return ("geo", "QA::EE::Scenario::Test::Geo", ["geo_primary", "geo_secondary"],
                "GitLab FOSS lacks the EE Geo scenario and its replicated secondary site")
    raise ValueError(f"Unmapped orchestrated QA example in {path}")


def catalog() -> list[dict]:
    ids = json.loads(IDS.read_bytes())["qa"]
    reference = json.loads((FIXTURES / "ce-qa-19.6.2.json").read_bytes())
    digest = hashlib.sha256(("\n".join(ids) + "\n").encode()).hexdigest()
    if (ids != sorted(set(ids)) or len(ids) != reference["counts"]["declared"]
            or digest != reference["declaration_ids_sha256"]):
        raise ValueError("Pinned QA inventory is inconsistent")
    raw = DECLARATIONS.read_bytes()
    if hashlib.sha256(raw).hexdigest() != DECLARATIONS_SHA256:
        raise ValueError("Pinned QA metadata changed")
    rows = json.loads(raw)
    if [row["id"] for row in rows] != ids:
        raise ValueError("QA examples do not match the pinned inventory")

    cases = []
    for row in rows:
        path, _, suffix = row["id"].removeprefix("./").partition("[")
        index = suffix.removesuffix("]")
        name = Path(path).name.removesuffix("_spec.rb")
        category = "api" if "/api/" in path else "browser"
        tags = row["declared_tags"]
        if "orchestrated" in tags:
            profile, scenario, services, reason = orchestrated(path, name, index, tags)
        else:
            profile = "pending" if name in LOCAL_PENDING else "ordinary"
            scenario = "Test::Instance::All"
            services, reason = ordinary(path, name, tags)
        services.extend(runner_services(path, name, index))
        if "docker_executor" in services and not reason:
            reason = "The upstream Docker executor requires mounting the host Docker socket"
        cases.append(dict(id=row["id"], title=row["full_description"], path=path, category=category,
                          profile=profile, scenario=scenario, services=services, reason=reason))
    return cases
