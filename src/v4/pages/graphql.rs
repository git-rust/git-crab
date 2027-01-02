use super::*;
use crate::v4::graphql::{ApiRequest, ProjectObject, graphql_error};
use async_graphql::{
    Context, Enum, ID, InputObject, SimpleObject,
    connection::{self, Connection, Edge, OpaqueCursor},
};
use chrono::{DateTime, Utc};

const PREFIX: &str = "gid://gitlab/PagesDeployment/";

#[derive(SimpleObject)]
pub(in crate::v4) struct PagesDeployment {
    id: ID,
    active: bool,
    ci_build_id: ID,
    created_at: String,
    deleted_at: Option<String>,
    expires_at: Option<String>,
    file_count: i32,
    path_prefix: Option<String>,
    root_directory: Option<String>,
    project: ProjectObject,
    size: String,
    updated_at: String,
    url: String,
}

#[derive(sqlx::FromRow)]
struct Record {
    id: i64,
    job_id: i64,
    active: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    root_directory: Option<String>,
    size: String,
    file_count: i32,
}

impl Record {
    const COLUMNS: &str = "id,job_id,status='active' AS active,created_at,updated_at,root_directory,archive_size::text AS size,file_count";
    fn node(self, project: &Project, url: &Url) -> PagesDeployment {
        PagesDeployment {
            id: ID(format!("{PREFIX}{}", self.id)),
            active: self.active,
            ci_build_id: ID(self.job_id.to_string()),
            created_at: self
                .created_at
                .to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            deleted_at: (!self.active).then(|| {
                self.updated_at
                    .to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
            }),
            expires_at: None,
            file_count: self.file_count,
            path_prefix: None,
            root_directory: self.root_directory,
            project: ProjectObject::new(project.clone()),
            size: self.size,
            updated_at: self
                .updated_at
                .to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            url: url.as_str().trim_end_matches('/').to_owned(),
        }
    }
}

#[derive(SimpleObject)]
pub(in crate::v4) struct PagesCount {
    count: i64,
}

#[derive(Clone, Copy, PartialEq, Eq, Default, Enum)]
#[graphql(name = "Sort")]
pub(in crate::v4) enum Sort {
    CreatedAsc,
    #[default]
    CreatedDesc,
    UpdatedAsc,
    UpdatedDesc,
}

pub(in crate::v4) type Deployments = Connection<OpaqueCursor<i64>, PagesDeployment, PagesCount>;

pub(in crate::v4) struct Query {
    pub(in crate::v4) active: Option<bool>,
    pub(in crate::v4) versioned: Option<bool>,
    pub(in crate::v4) sort: Option<Sort>,
    pub(in crate::v4) after: Option<String>,
    pub(in crate::v4) before: Option<String>,
    pub(in crate::v4) first: Option<i32>,
    pub(in crate::v4) last: Option<i32>,
}

fn error(e: sqlx::Error) -> async_graphql::Error {
    graphql_error(internal(e))
}

pub(in crate::v4) async fn flags(
    ctx: &Context<'_>,
    project: &Project,
) -> async_graphql::Result<(bool, bool)> {
    let app = &ctx.data::<ApiRequest>()?.app;
    sqlx::query_as(
        "SELECT pages_unique_domain_enabled,pages_https_only AND $2 FROM forge_projects WHERE id=$1",
    )
    .bind(project.id)
    .bind(app.pages.as_deref().is_some_and(|cfg| cfg.https))
    .fetch_one(&app.db)
    .await
    .map_err(error)
}

impl Query {
    pub(in crate::v4) async fn load(
        self,
        ctx: &Context<'_>,
        project: &Project,
    ) -> async_graphql::Result<Option<Deployments>> {
        let req = ctx.data::<ApiRequest>()?;
        let mut db = req.app.db.acquire().await.map_err(error)?;
        let Some(site) = Site::load(&mut db, project.id)
            .await
            .map_err(graphql_error)?
        else {
            return Ok(None);
        };
        let order = match self.sort.unwrap_or_default() {
            Sort::CreatedAsc => "created_at,id",
            Sort::CreatedDesc => "created_at DESC,id DESC",
            Sort::UpdatedAsc => "updated_at,id",
            Sort::UpdatedDesc => "updated_at DESC,id DESC",
        };
        connection::query_with(
            self.after, self.before, self.first, self.last,
            |after: Option<OpaqueCursor<i64>>, before: Option<OpaqueCursor<i64>>, first, last| async move {

            const FILTER: &str = "project_id=$1 AND (status='active' OR (status='stopped' AND delete_at>now())) AND ($2::boolean IS NULL OR (status='active')=$2)";
            let count: i64 = if self.versioned == Some(true) { 0 } else {
                sqlx::query_scalar(&format!("SELECT count(*) FROM pages_deployments WHERE {FILTER}"))
                .bind(project.api_id).bind(self.active).fetch_one(&mut *db).await.map_err(error)?
            };
            let (start, end) = crate::v4::graphql::boards::window(count, after, before, first, last);
            let mut connection = Connection::with_additional_fields(start > 0, end < count, PagesCount { count });
            // CE exposes an empty connection even without a configured Pages host.
            if count == 0 {
                return Ok(Some(connection));
            }
            let Some(cfg) = req.app.pages.as_deref() else {
                return Ok(None);
            };
            let url = site.url(cfg).map_err(graphql_error)?;
            // CE exposes the collection size but filters out deployment nodes below Maintainer.
            if end > start && matches!(project.role.as_str(), "maintainer" | "owner") {
                let rows=sqlx::query_as::<_,Record>(&format!("SELECT {} FROM pages_deployments WHERE {FILTER} ORDER BY {order} LIMIT $3 OFFSET $4",Record::COLUMNS))
                    .bind(project.api_id).bind(self.active).bind(end-start).bind(start).fetch_all(&mut *db).await.map_err(error)?;
                for (i, row) in rows.into_iter().enumerate() {
                    connection.edges.push(Edge::new(OpaqueCursor(start + i as i64 + 1), row.node(project, &url)));
                }
            }
            Ok::<_, async_graphql::Error>(Some(connection))
        }).await
    }
}

pub(in crate::v4) struct DeploymentId(i64);

#[async_graphql::Scalar(name = "PagesDeploymentID")]
impl async_graphql::ScalarType for DeploymentId {
    fn parse(value: async_graphql::Value) -> async_graphql::InputValueResult<Self> {
        let async_graphql::Value::String(raw) = value else {
            return Err(async_graphql::InputValueError::expected_type(value));
        };
        raw.strip_prefix(PREFIX)
            .and_then(|v| v.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| async_graphql::InputValueError::custom("Invalid Pages deployment ID"))
    }
    fn to_value(&self) -> async_graphql::Value {
        async_graphql::Value::String(format!("{PREFIX}{}", self.0))
    }
}

#[derive(InputObject)]
pub(in crate::v4) struct DeletePagesDeploymentInput {
    pub(in crate::v4) id: DeploymentId,
    pub(in crate::v4) client_mutation_id: Option<String>,
}
#[derive(InputObject)]
pub(in crate::v4) struct RestorePagesDeploymentInput {
    pub(in crate::v4) id: DeploymentId,
    pub(in crate::v4) client_mutation_id: Option<String>,
}
#[derive(SimpleObject)]
pub(in crate::v4) struct DeploymentPayload {
    pages_deployment: PagesDeployment,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4) async fn transition(
    ctx: &Context<'_>,
    id: DeploymentId,
    restore: bool,
    client_mutation_id: Option<String>,
) -> async_graphql::Result<Option<DeploymentPayload>> {
    let req = ctx.data::<ApiRequest>()?;
    let id = id.0;
    let project:i64=sqlx::query_scalar("SELECT p.api_id FROM forge_projects p JOIN pages_deployments d ON d.project_id=p.api_id WHERE d.id=$1")
        .bind(id).fetch_optional(&req.app.db).await.map_err(error)?.ok_or_else(||graphql_error(missing()))?;
    let mut auth = authorize(&req.app, &req.headers, &project.to_string())
        .await
        .map_err(graphql_error)?;
    crate::v4::lifecycle::writable(&mut auth.tx, auth.site.id)
        .await
        .map_err(graphql_error)?;
    auth.transition(id, restore).await.map_err(graphql_error)?;
    let row = sqlx::query_as::<_, Record>(&format!(
        "SELECT {} FROM pages_deployments WHERE id=$1",
        Record::COLUMNS
    ))
    .bind(id)
    .fetch_one(&mut *auth.tx)
    .await
    .map_err(error)?;
    let url = auth.site.url(auth.cfg).map_err(graphql_error)?;
    auth.tx.commit().await.map_err(error)?;
    Ok(Some(DeploymentPayload {
        pages_deployment: row.node(&auth.project, &url),
        errors: vec![],
        client_mutation_id,
    }))
}

#[derive(InputObject)]
pub(in crate::v4) struct SetPagesForceHttpsInput {
    pub(in crate::v4) project_path: ID,
    pub(in crate::v4) value: bool,
    pub(in crate::v4) client_mutation_id: Option<String>,
}
#[derive(InputObject)]
pub(in crate::v4) struct SetPagesUseUniqueDomainInput {
    pub(in crate::v4) project_path: ID,
    pub(in crate::v4) value: bool,
    pub(in crate::v4) client_mutation_id: Option<String>,
}
#[derive(SimpleObject)]
pub(in crate::v4) struct PagesSettingsPayload {
    project: ProjectObject,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}
pub(in crate::v4) async fn set(
    ctx: &Context<'_>,
    project: ID,
    unique: Option<bool>,
    https: Option<bool>,
    client_mutation_id: Option<String>,
) -> async_graphql::Result<Option<PagesSettingsPayload>> {
    let req = ctx.data::<ApiRequest>()?;
    let mut auth = authorize(&req.app, &req.headers, project.as_str())
        .await
        .map_err(graphql_error)?;
    crate::v4::lifecycle::writable(&mut auth.tx, auth.site.id)
        .await
        .map_err(graphql_error)?;
    auth.change(
        Settings {
            pages_unique_domain_enabled: unique,
            pages_https_only: https,
            ..Default::default()
        },
        false,
    )
    .await
    .map_err(graphql_error)?;
    auth.tx.commit().await.map_err(error)?;
    Ok(Some(PagesSettingsPayload {
        project: ProjectObject::new(auth.project),
        errors: vec![],
        client_mutation_id,
    }))
}
