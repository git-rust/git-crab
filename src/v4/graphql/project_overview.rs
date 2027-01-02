use super::{
    ApiRequest, Pipeline, ProjectObject, ProjectPermissions, graphql_error, project_id::ProjectId,
};
use crate::{
    access::{internal, missing},
    v4::{Project, READABLE_PROJECTS, ci_visibility, find_from, open_repository, project_summary},
};
use async_graphql::{Context, Enum, ID, InputObject, Interface, Result, SimpleObject};
use axum::http::StatusCode;
use chrono::{DateTime, Utc};

#[derive(Interface)]
#[expect(
    clippy::duplicated_attributes,
    reason = "GraphQL fields share return types"
)]
#[graphql(
    name = "ProjectInterface",
    field(name = "id", ty = "Option<ID>"),
    field(name = "fullPath", method = "full_path", ty = "Option<ID>"),
    field(name = "avatarUrl", method = "avatar_url", ty = "Option<String>"),
    field(name = "name", ty = "Option<&str>"),
    field(
        name = "nameWithNamespace",
        method = "name_with_namespace",
        ty = "Option<String>"
    ),
    field(name = "webUrl", method = "web_url", ty = "Option<String>"),
    field(
        name = "userPermissions",
        method = "user_permissions",
        ty = "Option<ProjectPermissions>"
    )
)]
#[allow(dead_code)]
pub(super) enum ProjectInterface {
    Project(ProjectObject),
}

#[derive(sqlx::FromRow)]
pub(super) struct Metadata {
    pub(super) created_at: DateTime<Utc>,
    pub(super) updated_at: DateTime<Utc>,
    pub(super) last_activity_at: DateTime<Utc>,
    pub(super) archived: bool,
    pub(super) marked_for_deletion: bool,
    pub(super) permanent_deletion_date: String,
    pub(super) topics: Vec<String>,
    pub(super) star_count: i32,
    pub(super) forks_count: i32,
    pub(super) is_catalog_resource: bool,
    pub(super) is_published: bool,
    merge_requests_access_level: String,
    pub(super) issues_access_level: String,
    pub(super) issues_available: bool,
}

impl Metadata {
    pub(super) async fn load(request: &ApiRequest, project: &Project) -> Result<Self> {
        sqlx::query_as(
            "SELECT p.created_at,p.updated_at,p.last_activity_at,p.archived,p.deletion_marked_at IS NOT NULL AS marked_for_deletion,p.topics,
               ((coalesce(p.deletion_marked_at,now()) AT TIME ZONE 'UTC')::date + 30)::text AS permanent_deletion_date,
               (SELECT count(*)::int FROM project_stars WHERE project_id=p.id) AS star_count,
               (SELECT count(*)::int FROM project_forks f JOIN forge_readable_projects($2) child ON f.project_id=child.id WHERE f.parent_id=p.id) AS forks_count,
               EXISTS(SELECT FROM ci_catalog_projects WHERE project_id=p.id) AS is_catalog_resource,
               EXISTS(SELECT FROM ci_catalog_versions WHERE project_id=p.id) AS is_published,
               p.issues_access_level,forge_issues_available(p.id,$2) AS issues_available,
               coalesce(p.merge_requests_access_level,'enabled') AS merge_requests_access_level
             FROM forge_projects p WHERE p.id=$1",
        )
        .bind(project.id)
        .bind(&request.actor)
        .fetch_one(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)
    }

    pub(super) fn merge_requests_access(&self) -> ProjectFeatureAccess {
        ProjectFeatureAccess::from_level(&self.merge_requests_access_level)
    }
}

impl ProjectFeatureAccess {
    pub(super) fn from_level(level: &str) -> Self {
        Self {
            string_value: Some(match level {
                "disabled" => ProjectFeatureAccessLevel::Disabled,
                "private" => ProjectFeatureAccessLevel::Private,
                _ => ProjectFeatureAccessLevel::Enabled,
            }),
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Enum)]
enum ProjectFeatureAccessLevel {
    Disabled,
    Private,
    Enabled,
}

#[derive(SimpleObject)]
pub(super) struct ProjectFeatureAccess {
    string_value: Option<ProjectFeatureAccessLevel>,
}

impl ProjectFeatureAccess {
    pub(super) fn enabled() -> Self {
        Self {
            string_value: Some(ProjectFeatureAccessLevel::Enabled),
        }
    }
}

#[derive(SimpleObject)]
pub(super) struct AccessLevel {
    pub(super) integer_value: Option<i32>,
}

pub(super) async fn latest_pipeline(
    ctx: &Context<'_>,
    project: &Project,
) -> Result<Option<Pipeline>> {
    let request = ctx.data::<ApiRequest>()?;
    if !project.code_visible()
        || project
            .direct_level
            .max(project.group_level)
            .is_none_or(|level| level < 20)
    {
        return Ok(None);
    }
    match ci_visibility::existing_reader(&request.app.db, project).await {
        Ok(()) => {}
        Err(error) if error.0 == StatusCode::FORBIDDEN => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    }
    let (_, repo) = open_repository(&request.app, request.actor.clone(), project.clone())
        .map_err(graphql_error)?;
    let head = crate::reviews::object(&repo, &format!("refs/heads/{}", project.default_branch))
        .await
        .map_err(graphql_error)?;
    let Some(head) = head else { return Ok(None) };
    let row: Option<(i64, String)> = sqlx::query_as(
        "SELECT c.id,c.status FROM ci_pipelines c JOIN project_access a ON a.id=c.project_id
         WHERE c.project_id=$1 AND c.sha=$2 AND c.branch=$3 AND a.actor=$4
           AND c.source NOT IN ('parent_pipeline','security_orchestration_policy')
         ORDER BY c.id DESC LIMIT 1",
    )
    .bind(project.id)
    .bind(head)
    .bind(&project.default_branch)
    .bind(&request.actor)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let project_path = format!("/{}/{}", project.owner, project.name);
    Ok(row.map(|(id, status)| Pipeline::new(id, &status, &project_path)))
}

#[derive(InputObject)]
pub(super) struct StarProjectInput {
    project_id: ProjectId,
    starred: bool,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct StarProjectPayload {
    count: String,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn star(ctx: &Context<'_>, input: StarProjectInput) -> Result<StarProjectPayload> {
    let request = ctx.data::<ApiRequest>()?;
    if request.actor.is_empty() {
        return Err(graphql_error(missing()));
    }
    let id = input.project_id.number().to_string();
    let project = find_from(&request.app, &request.actor, &id, READABLE_PROJECTS)
        .await
        .map_err(graphql_error)?;
    project_summary::set_star(&request.app, &request.actor, project.id, input.starred)
        .await
        .map_err(graphql_error)?;
    let count = sqlx::query_scalar("SELECT count(*)::text FROM project_stars WHERE project_id=$1")
        .bind(project.id)
        .fetch_one(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(StarProjectPayload {
        count,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}
