use super::{
    bad_request,
    ci_visibility::{self, Level},
    find,
    groups::shared_runners,
    input::NestedInput,
};
use crate::{
    App,
    access::{
        Permission, WebError, WebResult, authenticated_v4, identify_v4, internal, lock_token,
    },
    default_branch,
    projects::{Creation, create_for},
    repository::Repo,
};
use axum::{
    Json,
    extract::State,
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};

pub(super) enum WriteError {
    Setting(ci_visibility::WriteError),
    Validation(Value),
    ProjectLimit(i32),
}

impl From<ci_visibility::WriteError> for WriteError {
    fn from(error: ci_visibility::WriteError) -> Self {
        Self::Setting(error)
    }
}

impl From<WebError> for WriteError {
    fn from(error: WebError) -> Self {
        if matches!(
            error,
            WebError(StatusCode::BAD_REQUEST, "Namespace is not valid")
        ) {
            return Self::Validation(json!({"message":{"namespace":["is not valid"]}}));
        }
        if matches!(
            error,
            WebError(StatusCode::BAD_REQUEST, shared_runners::PROJECT_DENIED)
        ) {
            return Self::Validation(
                json!({"message":{"shared_runners_enabled":[shared_runners::PROJECT_DENIED]}}),
            );
        }
        Self::Setting(error.into())
    }
}

impl IntoResponse for WriteError {
    fn into_response(self) -> Response {
        match self {
            Self::Setting(error) => error.into_response(),
            Self::ProjectLimit(limit) => {
                let reason = if limit == 0 {
                    super::admin_accounts::PROJECT_LIMIT.to_owned()
                } else {
                    format!(
                        "You've reached your limit of {limit} projects created. Contact your GitLab administrator."
                    )
                };
                (StatusCode::FORBIDDEN, Json(json!({"message":[reason]}))).into_response()
            }
            Self::Validation(errors) => (
                StatusCode::BAD_REQUEST,
                [(header::CACHE_CONTROL, "no-store")],
                Json(errors),
            )
                .into_response(),
        }
    }
}

fn access_setting(
    input: Option<Option<Value>>,
    error: &'static str,
) -> Result<Option<Level>, WriteError> {
    input
        .map(|value| Level::from_value(value.as_ref(), error))
        .transpose()
        .map_err(Into::into)
}

fn issues_setting(
    input: Option<Option<Value>>,
    enabled: Option<bool>,
) -> Result<Option<Level>, WriteError> {
    Ok(
        access_setting(input, "issues_access_level does not have a valid value")?.or_else(|| {
            enabled.map(|flag| {
                if flag {
                    Level::Enabled
                } else {
                    Level::Disabled
                }
            })
        }),
    )
}

fn validate_repository_children(
    repository: Level,
    builds: Level,
    merge_requests: Level,
) -> Result<(), WriteError> {
    let rank = |level| match level {
        Level::Disabled => 0,
        Level::Private => 1,
        Level::Enabled => 2,
    };
    let mut errors = serde_json::Map::new();
    for (level, field) in [
        (builds, "project_feature.builds_access_level"),
        (
            merge_requests,
            "project_feature.merge_requests_access_level",
        ),
    ] {
        if rank(level) > rank(repository) {
            errors.insert(
                field.to_owned(),
                json!(["cannot have higher visibility level than repository access level"]),
            );
        }
    }
    if errors.is_empty() {
        Ok(())
    } else {
        Err(WriteError::Validation(json!({"message":errors})))
    }
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Input {
    #[serde(default, deserialize_with = "super::present")]
    issues_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    issues_enabled: Option<bool>,
    wiki_enabled: Option<bool>,
    pages_access_level: Option<crate::package_policy::Level>,
    wiki_access_level: Option<super::wiki::Level>,
    snippets_enabled: Option<bool>,
    snippets_access_level: Option<super::wiki::Level>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    lfs_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    shared_runners_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    remove_source_branch_after_merge: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    request_access_enabled: Option<bool>,
    packages_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::present")]
    public_jobs: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    builds_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    merge_requests_access_level: Option<Option<Value>>,
    merge_requests_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::present")]
    repository_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    releases_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    container_registry_access_level: Option<Option<Value>>,
    package_registry_access_level: Option<crate::package_policy::Level>,
    #[serde(default)]
    auto_devops_enabled: bool,
    #[serde(default)]
    ci_pipeline_variables_minimum_override_role: crate::ci::OverrideRole,
    ci_forward_deployment_enabled: Option<bool>,
    ci_forward_deployment_rollback_allowed: Option<bool>,
    name: Option<String>,
    path: Option<String>,
    description: Option<String>,
    visibility: Option<String>,
    #[serde(default, alias = "tag_list")]
    topics: Vec<String>,
    default_branch: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    build_timeout: Option<Option<i32>>,
    ci_separated_caches: Option<bool>,
    #[serde(default)]
    initialize_with_readme: bool,
    namespace_id: Option<i64>,
    #[serde(default, deserialize_with = "super::present")]
    merge_method: Option<Option<crate::merge_method::Method>>,
    #[serde(default)]
    squash_option: crate::squash::Policy,
    #[serde(default)]
    only_allow_merge_if_all_discussions_are_resolved: bool,
}

fn validate_build_timeout(
    input: Option<Option<i32>>,
    null_status: StatusCode,
) -> WebResult<Option<i32>> {
    match input {
        None => Ok(None),
        Some(Some(seconds)) if (600..crate::ci::MAX_JOB_TIMEOUT).contains(&seconds) => {
            Ok(Some(seconds))
        }
        Some(Some(_)) => Err(bad_request(
            "Build timeout needs to be between 10 minutes and 1 month",
        )),
        Some(None) => Err(WebError(null_status, "Build timeout must not be null")),
    }
}

fn project_path(name: &str) -> String {
    let mut slug = String::new();
    for c in name.chars() {
        if c.is_ascii_alphanumeric() || c == '_' {
            slug.push(c.to_ascii_lowercase());
        } else if !slug.is_empty() && !slug.ends_with('-') {
            slug.push('-');
        }
    }
    slug.trim_end_matches('-').to_owned()
}

fn project_visibility(value: Option<&str>) -> WebResult<&str> {
    match value {
        Some(visibility @ ("private" | "internal" | "public")) => Ok(visibility),
        _ => Err(bad_request(
            "Supported project visibility is private, internal or public",
        )),
    }
}

#[derive(Deserialize)]
pub(super) struct ProjectForm {
    #[serde(rename = "project[name]")]
    name: String,
    #[serde(rename = "project[path]")]
    path: String,
    #[serde(rename = "project[namespace_id]")]
    namespace_id: i64,
    #[serde(rename = "project[visibility_level]")]
    visibility: super::dashboard::Visibility,
    #[serde(
        rename = "project[initialize_with_readme]",
        default,
        deserialize_with = "super::boolean"
    )]
    readme: bool,
}

pub(super) async fn create_from_form(
    app: State<App>,
    headers: HeaderMap,
    axum::Form(form): axum::Form<ProjectForm>,
) -> Result<axum::response::Redirect, WriteError> {
    let input = Input {
        name: Some(form.name),
        path: Some(form.path),
        visibility: Some(form.visibility.name()),
        namespace_id: Some(form.namespace_id),
        initialize_with_readme: form.readme,
        ..Default::default()
    };
    let (_, Json(project)) = create(app, headers, super::input::Input(input)).await?;
    Ok(axum::response::Redirect::to(
        project["web_url"]
            .as_str()
            .ok_or_else(crate::access::missing)?,
    ))
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    crate::v4::input::Input(input): crate::v4::input::Input<Input>,
) -> Result<(StatusCode, Json<Value>), WriteError> {
    if input.auto_devops_enabled {
        return Err(bad_request("Auto DevOps requires a configured pipeline").into());
    }
    let actor = identify_v4(&app.db, &headers).await?;
    let visibility =
        project_visibility(Some(input.visibility.as_deref().unwrap_or("private")))?.to_owned();
    let name = input
        .name
        .or_else(|| input.path.clone())
        .ok_or_else(|| bad_request("Supply a project name or path"))?;
    let path = input.path.unwrap_or_else(|| project_path(&name));
    let package_registry_level = input
        .package_registry_access_level
        .or_else(|| {
            input
                .packages_enabled
                .map(|flag| crate::package_policy::Level::legacy(flag, &visibility))
        })
        .unwrap_or_default();
    let topics = super::project_summary::topics(input.topics)?;
    let build_timeout = validate_build_timeout(input.build_timeout, StatusCode::BAD_REQUEST)?;
    let ci = ci_visibility::Change::parse(input.public_jobs, input.builds_access_level, true)?
        .creation();
    let mr_level = super::merge_request_access::setting(
        input.merge_requests_access_level,
        input.merge_requests_enabled,
    )?
    .unwrap_or(Level::Enabled);
    let repo_level = access_setting(
        input.repository_access_level,
        "repository_access_level does not have a valid value",
    )?
    .unwrap_or(Level::Enabled);
    validate_repository_children(repo_level, ci.builds_access_level, mr_level)?;
    let registry_level = access_setting(
        input.container_registry_access_level,
        "container_registry_access_level does not have a valid value",
    )?
    .unwrap_or(Level::Enabled);
    let settings = Creation {
        pages_level: input
            .pages_access_level
            .unwrap_or(if visibility == "public" {
                crate::package_policy::Level::Enabled
            } else {
                crate::package_policy::Level::Private
            }),
        issues_access_level: issues_setting(input.issues_access_level, input.issues_enabled)?
            .unwrap_or(Level::Enabled),
        wiki_level: super::wiki::Level::setting(input.wiki_access_level, input.wiki_enabled)
            .unwrap_or_default(),
        snippets_level: super::wiki::Level::setting(
            input.snippets_access_level,
            input.snippets_enabled,
        )
        .unwrap_or_default(),
        lfs_enabled: input.lfs_enabled,
        shared_runners_enabled: input.shared_runners_enabled,
        remove_source_branch_after_merge: input.remove_source_branch_after_merge.unwrap_or(true),
        request_access_enabled: input.request_access_enabled.unwrap_or(true),
        packages_enabled: input.packages_enabled.unwrap_or(true),
        package_registry_level,
        path,
        name,
        visibility,
        topics,
        description: input.description.unwrap_or_default(),
        default_branch: input.default_branch.unwrap_or_else(|| "main".into()),
        build_timeout,
        ci_separated_caches: input.ci_separated_caches.unwrap_or(true),
        readme: input.initialize_with_readme,
        protect_default_branch: true,
        namespace_id: input.namespace_id,
        ci_visibility: Some(ci),
        merge_requests_access_level: Some(mr_level),
        repository_access_level: repo_level,
        container_registry_access_level: registry_level,
        releases_access_level: access_setting(
            input.releases_access_level,
            "releases_access_level does not have a valid value",
        )?
        .unwrap_or(Level::Enabled),
        squash_option: input.squash_option,
        pipeline_variable_role: input.ci_pipeline_variables_minimum_override_role,
        ci_forward_deployment_enabled: input.ci_forward_deployment_enabled.unwrap_or(true),
        ci_forward_deployment_rollback_allowed: input
            .ci_forward_deployment_rollback_allowed
            .unwrap_or(true),
        merge_method: input
            .merge_method
            .unwrap_or(Some(crate::merge_method::Method::Merge)),
        require_resolved_discussions: input.only_allow_merge_if_all_discussions_are_resolved,
    };
    let created = match create_for(&app, &actor, &settings).await {
        Err(WebError(StatusCode::FORBIDDEN, super::admin_accounts::PROJECT_LIMIT)) => {
            let limit: i32 =
                sqlx::query_scalar("SELECT projects_limit FROM accounts WHERE username=$1")
                    .bind(&actor)
                    .fetch_one(&app.db)
                    .await
                    .map_err(internal)?;
            return Err(WriteError::ProjectLimit(limit));
        }
        other => other?,
    };
    if !created.initialized {
        return Err(bad_request("Project path is already in use").into());
    }
    let owner: String = if let Some(id) = input.namespace_id {
        sqlx::query_scalar("SELECT full_path FROM namespaces WHERE id=$1")
            .bind(id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?
    } else {
        actor.clone()
    };
    let row = super::find_with_catalog(
        &app,
        &actor,
        &format!("{owner}/{}", settings.path),
        super::PROJECT_FROM,
    )
    .await?;
    let mut detail = super::project_summary::full(&app, &actor, &row.project).await?;
    detail["cicd_catalog_enabled"] = row.cicd_catalog_enabled.into();
    // CE omits viewer permissions on project creation.
    if let Some(fields) = detail.as_object_mut() {
        fields.remove("permissions");
    }
    Ok((StatusCode::CREATED, Json(detail)))
}

pub(super) enum AvatarChange {
    Set(crate::profile_settings::Avatar),
    Remove,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct MergeSettings {
    #[serde(skip)]
    pub(super) avatar: Option<AvatarChange>,
    name: Option<String>,
    path: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    description: Option<Option<String>>,
    default_branch: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    visibility: Option<Option<Value>>,
    cicd_catalog_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::present")]
    issues_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    issues_enabled: Option<bool>,
    wiki_enabled: Option<bool>,
    pages_access_level: Option<crate::package_policy::Level>,
    wiki_access_level: Option<super::wiki::Level>,
    snippets_enabled: Option<bool>,
    snippets_access_level: Option<super::wiki::Level>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    lfs_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    shared_runners_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    remove_source_branch_after_merge: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    request_access_enabled: Option<bool>,
    packages_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::present")]
    public_jobs: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    builds_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    merge_requests_access_level: Option<Option<Value>>,
    merge_requests_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::present")]
    repository_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    releases_access_level: Option<Option<Value>>,
    #[serde(default, deserialize_with = "super::present")]
    container_registry_access_level: Option<Option<Value>>,
    container_expiration_policy_attributes:
        Option<super::registry_repositories::cleanup::PolicyChange>,
    package_registry_access_level: Option<crate::package_policy::Level>,
    ci_pipeline_variables_minimum_override_role: Option<crate::ci::OverrideRole>,
    ci_forward_deployment_enabled: Option<bool>,
    ci_forward_deployment_rollback_allowed: Option<bool>,
    ci_allow_fork_pipelines_to_run_in_parent_project: Option<bool>,
    #[serde(alias = "tag_list")]
    topics: Option<Vec<String>>,
    merge_method: Option<crate::merge_method::Method>,
    #[serde(default, deserialize_with = "super::present")]
    build_timeout: Option<Option<i32>>,
    ci_separated_caches: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    keep_latest_artifact: Option<bool>,
    #[serde(alias = "ci_skip_branch_pipelines_for_mrs")]
    skip_branch_pipelines_for_mrs: Option<bool>,
    group_runners_enabled: Option<bool>,
    squash_option: Option<crate::squash::Policy>,
    only_allow_merge_if_all_discussions_are_resolved: Option<bool>,
}
pub(super) async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    axum::extract::Path(id): axum::extract::Path<String>,
    NestedInput(input): NestedInput<MergeSettings>,
) -> Result<Json<Value>, WriteError> {
    let (actor, credential) = authenticated_v4(&app.db, &headers)
        .await
        .map_err(super::project_error)?;
    let visibility = input
        .visibility
        .as_ref()
        .map(|value| project_visibility(value.as_ref().and_then(Value::as_str)))
        .transpose()?;
    let changing_ci_visibility = input.public_jobs.is_some() || input.builds_access_level.is_some();
    let changing_ci_settings = input.keep_latest_artifact.is_some()
        || input.skip_branch_pipelines_for_mrs.is_some()
        || input.group_runners_enabled.is_some();
    let changing_default = input.default_branch.is_some();
    let changing_identity = input.path.is_some() || input.name.is_some();
    let description_is_null = input.description.as_ref().map(Option::is_none);
    let description = input.description.map(Option::unwrap_or_default);
    let issues_level = issues_setting(input.issues_access_level, input.issues_enabled)?;
    let changing_mr_access =
        input.merge_requests_access_level.is_some() || input.merge_requests_enabled.is_some();
    let changing_repo_access = input.repository_access_level.is_some();
    let changing_releases_access = input.releases_access_level.is_some();
    let changing_registry = input.container_registry_access_level.is_some()
        || input.container_expiration_policy_attributes.is_some();
    let project = match find(&app, &actor, &id).await {
        Err(error) if description.is_some() && error.0 == StatusCode::NOT_FOUND => {
            super::find_from(&app, &actor, &id, super::VISIBLE_PROJECTS)
                .await
                .map_err(super::project_error)?;
            return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden").into());
        }
        Err(error)
            if (issues_level.is_some()
                || input.shared_runners_enabled.is_some()
                || input.remove_source_branch_after_merge.is_some()
                || input.request_access_enabled.is_some()
                || changing_ci_visibility
                || changing_mr_access
                || changing_repo_access
                || changing_releases_access
                || changing_registry
                || changing_ci_settings
                || changing_default
                || changing_identity
                || visibility.is_some())
                && error.0 == StatusCode::NOT_FOUND =>
        {
            super::find_from(&app, &actor, &id, super::READABLE_PROJECTS).await?;
            return Err(super::issues::forbidden().into());
        }
        result => result?,
    };
    let required = if visibility.is_some() {
        Permission::Manage
    } else {
        Permission::Maintain
    };
    if Permission::from_role(&project.role)? < required {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden").into());
    }
    if let Some(value) = &description {
        if value.contains('\0') {
            return Err(bad_request("Invalid project description").into());
        }
        if value.chars().count() > 2000 {
            return Err(WriteError::Validation(json!({
                "message":{"description":["is too long (maximum is 2000 characters)"]}
            })));
        }
    }
    if changing_identity {
        crate::projects::validate_project(
            input.path.as_deref().unwrap_or(&project.name),
            input.name.as_deref().unwrap_or("Project"),
            "",
        )?;
    }
    let ci_visibility =
        ci_visibility::Change::parse(input.public_jobs, input.builds_access_level, false)?;
    let mr_access = super::merge_request_access::setting(
        input.merge_requests_access_level,
        input.merge_requests_enabled,
    )?;
    let repo_access = access_setting(
        input.repository_access_level,
        "repository_access_level does not have a valid value",
    )?;
    let releases_access = access_setting(
        input.releases_access_level,
        "releases_access_level does not have a valid value",
    )?;
    let registry_access = access_setting(
        input.container_registry_access_level,
        "container_registry_access_level does not have a valid value",
    )?;
    let path = app.repos.join(format!("{}.git", project.id));
    let branch_change = if let Some(branch) = input.default_branch {
        if crate::protection::branches::pending_default(&path).map_err(internal)? {
            crate::push_events::drain(&app, project.id)
                .await
                .map_err(internal)?;
        }
        let directory = default_branch::lock(path.clone()).await?;
        let repo = Repo::for_import(project.id, path.clone(), actor.clone());
        default_branch::repair(&app.db, &repo, &directory).await?;
        let reference = super::refs::write::new_name(&repo, "refs/heads/", &branch).await?;
        if repo
            .output(&["show-ref", "--verify", "--quiet", &reference], 128)
            .await?
            .is_none()
        {
            return Err(bad_request("Could not set the default branch").into());
        }
        if crate::protection::branches::pending_default(&path).map_err(internal)? {
            return Err(WebError(StatusCode::CONFLICT, "Initial branch is being published").into());
        }
        Some((branch, repo, directory))
    } else {
        None
    };
    let _guard = crate::discussion_policy::guard(&path, false).await?;
    let wiki_level = super::wiki::Level::setting(input.wiki_access_level, input.wiki_enabled);
    let snippets_level =
        super::wiki::Level::setting(input.snippets_access_level, input.snippets_enabled);
    if visibility.is_none()
        && wiki_level.is_none()
        && issues_level.is_none()
        && snippets_level.is_none()
        && input.cicd_catalog_enabled.is_none()
        && input.lfs_enabled.is_none()
        && input.shared_runners_enabled.is_none()
        && input.remove_source_branch_after_merge.is_none()
        && input.request_access_enabled.is_none()
        && input.packages_enabled.is_none()
        && input.package_registry_access_level.is_none()
        && input.pages_access_level.is_none()
        && input.ci_pipeline_variables_minimum_override_role.is_none()
        && input.ci_forward_deployment_enabled.is_none()
        && input.ci_forward_deployment_rollback_allowed.is_none()
        && input
            .ci_allow_fork_pipelines_to_run_in_parent_project
            .is_none()
        && input.merge_method.is_none()
        && input.build_timeout.is_none()
        && input.ci_separated_caches.is_none()
        && !changing_ci_settings
        && !changing_default
        && !changing_identity
        && description.is_none()
        && !changing_ci_visibility
        && !changing_mr_access
        && !changing_repo_access
        && !changing_releases_access
        && !changing_registry
        && input.topics.is_none()
        && input.squash_option.is_none()
        && input
            .only_allow_merge_if_all_discussions_are_resolved
            .is_none()
    {
        return Err(bad_request("Supply a project setting").into());
    }
    let topics = input
        .topics
        .map(super::project_summary::topics)
        .transpose()?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock(&mut tx).await?;
    lock_token(&mut tx, &actor, &credential).await?;
    let mut previous_path = None;
    if changing_identity {
        let current: Option<(String, String)> = sqlx::query_as(
            "SELECT p.owner,p.name FROM forge_projects p JOIN project_access a ON a.id=p.id
             WHERE p.id=$1 AND a.actor=$2 AND a.role IN ('owner','maintainer') FOR UPDATE OF p",
        )
        .bind(project.id)
        .bind(&actor)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?;
        let (owner, current) = current.ok_or_else(super::issues::forbidden)?;
        if input.path.as_deref().is_some_and(|path| path != current) {
            super::transfer::ensure_registry_path_can_change(&mut tx, project.id).await?;
            previous_path = Some(format!("{owner}/{current}"));
        }
        if let Some(name) = input.name.as_deref() {
            let taken: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM forge_projects WHERE namespace_id=(SELECT namespace_id FROM forge_projects WHERE id=$1)
                 AND id<>$1 AND coalesce(display_name,name)=$2)",
            )
            .bind(project.id)
            .bind(name)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
            if taken {
                return Err(bad_request("Project name is already in use").into());
            }
        }
        sqlx::query("UPDATE forge_projects SET name=coalesce($2,name),display_name=coalesce($3,display_name,name) WHERE id=$1")
            .bind(project.id)
            .bind(input.path.as_deref())
            .bind(input.name.as_deref())
            .execute(&mut *tx)
            .await
            .map_err(|error| {
                let error = super::groups::route_error(error);
                if error.0 == StatusCode::CONFLICT {
                    bad_request("Project path is already in use")
                } else {
                    error
                }
            })?;
    }
    let build_timeout =
        validate_build_timeout(input.build_timeout, StatusCode::UNPROCESSABLE_ENTITY)?;
    if let Some(visibility) = visibility {
        // Keep namespace and effective ownership checks in the settings transaction.
        let allowed: Option<bool> = sqlx::query_scalar(
            "SELECT forge_project_visibility_for(p.owner,$3)=$3
             FROM forge_projects p JOIN project_access a ON a.id=p.id
             WHERE p.id=$1 AND a.actor=$2 AND a.role='owner'
             FOR UPDATE OF p",
        )
        .bind(project.id)
        .bind(&actor)
        .bind(visibility)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?;
        match allowed {
            None => return Err(super::issues::forbidden().into()),
            Some(false) => {
                return Err(
                    bad_request("Project visibility exceeds its namespace visibility").into(),
                );
            }
            Some(true) => {}
        }
        sqlx::query("UPDATE forge_projects SET visibility=$2 WHERE id=$1")
            .bind(project.id)
            .bind(visibility)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    type UpdatedSettings = (String, Option<Level>, Option<Level>, Option<Level>);
    let updated: Option<UpdatedSettings> = sqlx::query_as("UPDATE forge_projects SET wiki_access_level=coalesce($10,wiki_access_level),require_resolved_discussions=coalesce($2,require_resolved_discussions),
        squash_option=coalesce($3,squash_option),merge_method=coalesce($5,merge_method),topics=coalesce($6,topics),
        pipeline_variable_role=coalesce($7,pipeline_variable_role),packages_enabled=coalesce($8,packages_enabled),
        package_registry_level=coalesce($9,CASE WHEN $8::boolean=false THEN 'disabled' WHEN $8::boolean=true THEN
           CASE WHEN visibility='public' THEN 'public' ELSE 'private' END ELSE package_registry_level END),
        build_timeout=coalesce($12,build_timeout),ci_separated_caches=coalesce($13,ci_separated_caches),
        public_jobs=CASE WHEN $14::boolean IS NULL AND $15::text IS NULL THEN public_jobs
            ELSE coalesce($14,public_jobs,false) END,
        builds_access_level=CASE WHEN $14::boolean IS NULL AND $15::text IS NULL THEN builds_access_level
            ELSE coalesce($15,builds_access_level,'private') END,
        merge_requests_access_level=coalesce($16,merge_requests_access_level),
        snippets_access_level=coalesce($17,snippets_access_level),
        repository_access_level=coalesce($18,repository_access_level),
        releases_access_level=coalesce($19,releases_access_level),
        container_registry_access_level=coalesce($20,container_registry_access_level),
        ci_allow_fork_pipelines_to_run_in_parent_project=coalesce($21,ci_allow_fork_pipelines_to_run_in_parent_project),
        keep_latest_artifact=coalesce($22,keep_latest_artifact),default_branch=coalesce($23,default_branch),
        ci_forward_deployment_enabled=coalesce($24,ci_forward_deployment_enabled),
        ci_forward_deployment_rollback_allowed=coalesce($25,ci_forward_deployment_rollback_allowed),
        description=coalesce($26,description),description_is_null=coalesce($27,description_is_null),pages_access_level=coalesce($28,pages_access_level),
        issues_access_level=coalesce($29,issues_access_level),lfs_enabled=coalesce($30,lfs_enabled),
        shared_runners_enabled=coalesce($31,shared_runners_enabled),
        remove_source_branch_after_merge=coalesce($32,remove_source_branch_after_merge),
        skip_branch_pipelines_for_mrs=coalesce($33,skip_branch_pipelines_for_mrs),
        group_runners_enabled=coalesce($34,group_runners_enabled),
        request_access_enabled=coalesce($35,request_access_enabled)
        WHERE id=$1 AND EXISTS(
        SELECT FROM project_access a WHERE a.id=$1 AND a.actor=$4 AND a.role IN ('owner','maintainer')
        AND ($7 IS NULL OR $7=pipeline_variable_role OR a.role='owner' OR pipeline_variable_role IN ('developer','maintainer'))
        AND ($11::boolean IS NULL OR a.role='owner'))
        RETURNING description, repository_access_level, builds_access_level, merge_requests_access_level")
        .bind(project.id).bind(input.only_allow_merge_if_all_discussions_are_resolved)
        .bind(input.squash_option).bind(&actor).bind(input.merge_method).bind(topics).bind(input.ci_pipeline_variables_minimum_override_role).bind(input.packages_enabled).bind(input.package_registry_access_level).bind(wiki_level).bind(input.cicd_catalog_enabled).bind(build_timeout).bind(input.ci_separated_caches)
        .bind(ci_visibility.public_jobs).bind(ci_visibility.builds_access_level)
        .bind(mr_access).bind(snippets_level).bind(repo_access).bind(releases_access).bind(registry_access)
        .bind(input.ci_allow_fork_pipelines_to_run_in_parent_project).bind(input.keep_latest_artifact)
        .bind(branch_change.as_ref().map(|(branch, _, _)| branch))
        .bind(input.ci_forward_deployment_enabled).bind(input.ci_forward_deployment_rollback_allowed)
        .bind(description).bind(description_is_null).bind(input.pages_access_level).bind(issues_level).bind(input.lfs_enabled).bind(input.shared_runners_enabled)
        .bind(input.remove_source_branch_after_merge)
        .bind(input.skip_branch_pipelines_for_mrs).bind(input.group_runners_enabled)
        .bind(input.request_access_enabled)
        .fetch_optional(&mut *tx).await.map_err(internal)?;
    let Some((description, repository, builds, merge_requests)) = updated else {
        return Err(super::issues::forbidden().into());
    };
    match input.avatar {
        Some(AvatarChange::Set(image)) => {
            sqlx::query(
                "INSERT INTO project_avatars(project_id,content_type,content) VALUES ($1,$2,$3)
                 ON CONFLICT (project_id) DO UPDATE SET content_type=EXCLUDED.content_type,content=EXCLUDED.content",
            )
            .bind(project.id)
            .bind(image.content_type)
            .bind(image.content.as_ref())
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
        }
        Some(AvatarChange::Remove) => {
            sqlx::query("DELETE FROM project_avatars WHERE project_id=$1")
                .bind(project.id)
                .execute(&mut *tx)
                .await
                .map_err(internal)?;
        }
        None => {}
    }
    if input.shared_runners_enabled == Some(true) {
        shared_runners::validate_project_enable(&mut tx, project.id).await?;
    }
    if changing_repo_access || changing_ci_visibility || changing_mr_access {
        // The update locks the row and returns the final levels, including defaults
        // applied by the legacy CI settings path. A conflict rolls back the transaction.
        validate_repository_children(
            repository.unwrap_or(Level::Enabled),
            builds.unwrap_or(Level::Enabled),
            merge_requests.unwrap_or(Level::Enabled),
        )?;
    }
    if let Some(enabled) = input.cicd_catalog_enabled {
        super::ci_catalog::set_enabled(&mut tx, project.id, &description, enabled).await?;
    }
    if let Some(policy) = input.container_expiration_policy_attributes {
        super::registry_repositories::cleanup::change_policy(&app, &mut tx, project.id, policy)
            .await?;
    }
    // Build the event from the final settings after all changes pass validation.
    sqlx::query(
        "SELECT forge_enqueue_system_project_snapshot(p,$2,$3) FROM public.projects p WHERE p.storage_id=$1",
    )
    .bind(project.id)
    .bind(if previous_path.is_some() {
        "project_rename"
    } else {
        "project_update"
    })
    .bind(previous_path)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if let Some((branch, repo, directory)) = branch_change {
        default_branch::commit(app.db.clone(), tx, repo, directory, branch).await?;
    } else {
        tx.commit().await.map_err(internal)?;
    }
    let project = find(&app, &actor, &project.api_id.to_string()).await?;
    let mut detail = super::project_summary::full(&app, &actor, &project).await?;
    detail["cicd_catalog_enabled"] = super::ci_catalog::enabled(&app.db, project.id)
        .await?
        .into();
    Ok(Json(detail))
}
