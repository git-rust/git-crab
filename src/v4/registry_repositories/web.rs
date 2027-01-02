//! CE's read-only container registry explorer. Registry access and tag retrieval
//! follow the same project visibility and provider checks as the v4 API.
use super::{Project, provider, public_host, repository_path, snapshot, visible_project};
use crate::{
    App,
    access::{WebResult, internal, missing},
    sessions::page_locale,
    v4::{
        PROJECT_FIELDS, VISIBLE_PROJECTS,
        graphql::{
            ApiRequest, ProjectObject, graphql_error,
            web_connection::{Rows, Window},
        },
        viewer,
        web_repository::stock_shell,
    },
    web::escape,
};
use async_graphql::{Context, Enum, Error, ID, Object, Result, SimpleObject};
use axum::{
    Router,
    extract::{Path, State},
    http::HeaderMap,
    response::Response,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use tokio::sync::OnceCell;

mod tags;

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/{owner}/{project}/container_registry", get(index))
        .route("/{owner}/{project}/container_registry/{id}", get(show))
}

async fn index(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    page(&app, &headers, &format!("{owner}/{project}"), None).await
}
async fn show(
    State(app): State<App>,
    Path((owner, project, id)): Path<(String, String, i64)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    page(&app, &headers, &format!("{owner}/{project}"), Some(id)).await
}
pub(in crate::v4) async fn visible(app: &App, actor: &str, id: i64) -> WebResult<bool> {
    if app.registry_signer.is_none() || public_host(app).is_none() {
        return Ok(false);
    }
    let mut tx = snapshot(&app.db).await?;
    let result = visible_project(&mut tx, actor, &id.to_string()).await;
    tx.commit().await.map_err(internal)?;
    match result {
        Ok(_) => Ok(true),
        Err(e) if e.0.is_client_error() => Ok(false),
        Err(e) => Err(e),
    }
}
async fn page(app: &App, headers: &HeaderMap, path: &str, id: Option<i64>) -> WebResult<Response> {
    if app.registry_signer.is_none() {
        return Err(missing());
    }
    let host = public_host(app).ok_or_else(missing)?;
    let actor = viewer(app, headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let project = visible_project(&mut tx, &actor, path).await?;
    if let Some(id) = id {
        super::cleanup::repository_name(&mut tx, project.id, id).await?;
    }
    tx.commit().await.map_err(internal)?;
    let path = repository_path(&project, "");
    let body = format!(
        include_str!("../../../web/container_registry.html"),
        path = escape(&path),
        host = escape(host),
        settings = project
            .direct_level
            .max(project.group_level)
            .is_some_and(|level| level >= 40),
    );
    stock_shell::render(
        app,
        &project,
        &actor,
        stock_shell::Page {
            lang: page_locale(headers),
            active: "container_registry",
            body: &body,
            assets: &stock_shell::scripts(&["pages.projects.registry.repositories"]),
            id: "projects:registry:repositories:index",
            type_id: &path,
            title: "Container registry",
            reference: None,
            globals: None,
        },
    )
    .await
}

const PREFIX: &str = "gid://gitlab/ContainerRepository/";
#[derive(Deserialize, Serialize)]
#[serde(transparent)]
pub(in crate::v4) struct ContainerId(String);
async_graphql::scalar!(ContainerId, "ContainerRepositoryID");

#[derive(Clone, Copy, PartialEq, Eq, Enum)]
pub(in crate::v4) enum ContainerRepositorySort {
    NameAsc,
    NameDesc,
    CreatedAsc,
    CreatedDesc,
    UpdatedAsc,
    UpdatedDesc,
}

#[derive(sqlx::FromRow)]
struct Record {
    #[sqlx(flatten)]
    project: Project,
    registry_id: i64,
    registry_name: String,
    created_at: DateTime<Utc>,
    cleanup_requested_at: Option<DateTime<Utc>>,
    protected: bool,
}

pub(in crate::v4) struct ContainerRepository {
    row: Record,
    path: String,
    location: String,
    tags: OnceCell<Vec<provider::Tag>>,
}

#[derive(SimpleObject)]
struct ContainerPermissions {
    destroy_container_repository: bool,
}

#[Object]
impl ContainerRepository {
    async fn id(&self) -> ID {
        ID(format!("{PREFIX}{}", self.row.registry_id))
    }
    async fn name(&self) -> &str {
        &self.row.registry_name
    }
    async fn path(&self) -> &str {
        &self.path
    }
    async fn location(&self) -> &str {
        &self.location
    }
    async fn created_at(&self) -> String {
        self.row.created_at.to_rfc3339()
    }
    async fn project(&self) -> ProjectObject {
        ProjectObject::new(self.row.project.clone())
    }
    async fn status(&self) -> Option<&str> {
        self.row.cleanup_requested_at.map(|_| "DELETE_SCHEDULED")
    }
    async fn expiration_policy_started_at(&self) -> Option<String> {
        self.row.cleanup_requested_at.map(|date| date.to_rfc3339())
    }
    async fn expiration_policy_cleanup_status(&self) -> Option<&str> {
        None
    }
    async fn protection_rule_exists(&self) -> bool {
        self.row.protected
    }
    async fn user_permissions(&self) -> ContainerPermissions {
        ContainerPermissions {
            destroy_container_repository: false,
        }
    }
    async fn size(&self) -> Option<i64> {
        None
    }
    async fn tags_count(&self, ctx: &Context<'_>) -> Result<Option<i64>> {
        let req = ctx.data::<ApiRequest>()?;
        if req.app.registry_api_url.is_none() {
            return Ok(None);
        }
        Ok(Some(self.entries(req).await?.len() as i64))
    }
    async fn last_published_at(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        let req = ctx.data::<ApiRequest>()?;
        Ok(self
            .entries(req)
            .await?
            .iter()
            .filter_map(|tag| tag.published_at)
            .max()
            .map(|t| t.to_rfc3339()))
    }
    #[allow(clippy::too_many_arguments)]
    async fn tags(
        &self,
        ctx: &Context<'_>,
        name: Option<String>,
        sort: Option<tags::ContainerRepositoryTagSort>,
        referrers: Option<bool>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
    ) -> Result<Rows<tags::Tag>> {
        let _ = referrers;
        let window = Window::new(first, last, after, before)?;
        tags::list(ctx, self, name, sort, window).await
    }
}
#[derive(SimpleObject)]
pub(in crate::v4) struct ContainerTagsExpirationPolicy {
    enabled: bool,
    next_run_at: Option<String>,
}
pub(in crate::v4) async fn expiration(
    ctx: &Context<'_>,
    project: &Project,
) -> Result<Option<ContainerTagsExpirationPolicy>> {
    let req = ctx.data::<ApiRequest>()?;
    if !visible(&req.app, &req.actor, project.api_id)
        .await
        .map_err(graphql_error)?
    {
        return Ok(None);
    }
    let data:Option<serde_json::Value>=sqlx::query_scalar(
      "SELECT coalesce((SELECT settings || jsonb_build_object('next_run_at',next_run_at)
                         FROM container_registry_expiration_policies WHERE project_id=$1),
                        (SELECT container_expiration_policy FROM gitlab_project_policy_imports WHERE target_project=$1))")
      .bind(project.id).fetch_one(&req.app.db).await.map_err(|e|graphql_error(internal(e)))?;
    Ok(data.map(|policy| ContainerTagsExpirationPolicy {
        enabled: policy["enabled"].as_bool().unwrap_or_default(),
        next_run_at: policy["next_run_at"].as_str().map(str::to_owned),
    }))
}

pub(in crate::v4) enum Scope {
    Project(uuid::Uuid),
    Group(i64),
    Repository(i64),
}
const FROM: &str = "
    JOIN forge_projects pr ON pr.id=p.id JOIN container_registry_repositories c ON c.project_id=p.id
    WHERE pr.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(pr.namespace_id)
    AND pr.container_registry_access_level<>'disabled'
    AND ((pr.visibility<>'private' AND pr.container_registry_access_level<>'private')
      OR greatest(p.direct_level,p.group_level)>=20)
    AND ($2::uuid IS NULL OR p.id=$2) AND ($3::bigint IS NULL OR $3=ANY(n.traversal_ids))
    AND ($4::bigint IS NULL OR c.id=$4) AND strpos(lower(c.name),lower($5))>0";
impl Scope {
    fn filters(&self) -> (Option<uuid::Uuid>, Option<i64>, Option<i64>) {
        match self {
            Self::Project(id) => (Some(*id), None, None),
            Self::Group(id) => (None, Some(*id), None),
            Self::Repository(id) => (None, None, Some(*id)),
        }
    }
    pub(in crate::v4) async fn count(&self, ctx: &Context<'_>, name: &str) -> Result<i64> {
        let req = ctx.data::<ApiRequest>()?;
        if req.app.registry_signer.is_none() || public_host(&req.app).is_none() {
            return Ok(0);
        }
        let (project, group, id) = self.filters();
        sqlx::query_scalar(&format!("SELECT count(*) {VISIBLE_PROJECTS} {FROM}"))
            .bind(&req.actor)
            .bind(project)
            .bind(group)
            .bind(id)
            .bind(name)
            .fetch_one(&req.app.db)
            .await
            .map_err(|e| graphql_error(internal(e)))
    }
    pub(in crate::v4) async fn list(
        &self,
        ctx: &Context<'_>,
        name: Option<String>,
        sort: Option<ContainerRepositorySort>,
        window: Window,
    ) -> Result<Rows<ContainerRepository>> {
        use ContainerRepositorySort::*;
        let req = ctx.data::<ApiRequest>()?;
        let name = name.unwrap_or_default();
        let total = self.count(ctx, &name).await?;
        if total == 0 {
            return Ok(window.results(0, []));
        }
        let host = public_host(&req.app).ok_or_else(|| graphql_error(missing()))?;
        let order = match sort.unwrap_or(CreatedDesc) {
            NameAsc => "c.name ASC",
            NameDesc => "c.name DESC",
            CreatedAsc => "c.created_at ASC",
            CreatedDesc => "c.created_at DESC",
            UpdatedAsc => "coalesce(c.cleanup_requested_at,c.created_at) ASC",
            UpdatedDesc => "coalesce(c.cleanup_requested_at,c.created_at) DESC",
        };
        let (project, group, id) = self.filters();
        let records:Vec<Record>=sqlx::query_as(&format!(
            "SELECT {PROJECT_FIELDS},c.id registry_id,c.name registry_name,c.created_at,c.cleanup_requested_at,
             EXISTS(SELECT FROM container_registry_tag_rules r WHERE r.project_id=p.id) AS protected
             {VISIBLE_PROJECTS} {FROM} ORDER BY {order},c.id LIMIT $6 OFFSET $7"))
            .bind(&req.actor).bind(project).bind(group).bind(id).bind(name).bind(window.limit).bind(window.offset)
            .fetch_all(&req.app.db).await.map_err(|e|graphql_error(internal(e)))?;
        Ok(window.results(
            total,
            records.into_iter().map(|row| {
                let path = repository_path(&row.project, &row.registry_name);
                ContainerRepository {
                    row,
                    location: format!("{host}/{path}"),
                    path,
                    tags: OnceCell::new(),
                }
            }),
        ))
    }
}

pub(in crate::v4) async fn detail(
    ctx: &Context<'_>,
    id: ContainerId,
) -> Result<Option<ContainerRepository>> {
    let number =
        id.0.strip_prefix(PREFIX)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .ok_or_else(|| Error::new("Invalid registry repository ID"))?;
    let result = Scope::Repository(number)
        .list(
            ctx,
            None,
            None,
            Window {
                offset: 0,
                limit: 1,
            },
        )
        .await?;
    Ok(result.edges.into_iter().next().map(|e| e.node))
}
