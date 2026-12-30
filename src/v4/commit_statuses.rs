mod write;

use super::{
    Pagination, Project, VISIBLE_PROJECTS, ci_visibility, find_from, input::WriteResult, issues,
    open_repository, parameter_error, profiles, project_error, tree::resolve_commit as resolve,
};
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal},
    repository::Repo,
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::{get, post},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/repository/commits/{sha}/statuses",
            get(list),
        )
        .route("/projects/{id}/statuses/{sha}", post(write::create))
}

async fn repository(app: &App, actor: String, id: &str) -> WebResult<(Project, Repo)> {
    let project = find_from(app, &actor, id, VISIBLE_PROJECTS)
        .await
        .map_err(project_error)?;
    if !project.code_visible() {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    open_repository(app, actor, project)
}

#[derive(sqlx::FromRow)]
struct Status {
    id: i64,
    sha: String,
    reference: String,
    status: String,
    name: String,
    target_url: Option<String>,
    description: Option<String>,
    created_at: DateTime<Utc>,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    allow_failure: bool,
    coverage: Option<f64>,
    pipeline_id: i64,
    author_id: i64,
    username: String,
    display_name: String,
    public_email: Option<String>,
}

impl Status {
    fn json(self, app: &App) -> Value {
        let stamp = |value: DateTime<Utc>| value.to_rfc3339_opts(SecondsFormat::Millis, true);
        let mut author = profiles::basic(app, self.author_id, &self.username);
        author["name"] = json!(self.display_name);
        author["public_email"] = json!(self.public_email);
        json!({
            "id":self.id,"sha":self.sha,"ref":self.reference,"status":self.status,
            "name":self.name,"target_url":self.target_url,"description":self.description,
            "created_at":stamp(self.created_at),"started_at":self.started_at.map(stamp),
            "finished_at":self.finished_at.map(stamp),"allow_failure":self.allow_failure,
            "coverage":self.coverage,"pipeline_id":self.pipeline_id,"author":author,
        })
    }
}

fn select() -> String {
    format!(
        "SELECT s.id,c.sha,coalesce(c.merge_request_ref,c.branch) AS reference,
        s.status,s.name,s.target_url,s.description,s.created_at,s.started_at,s.finished_at,
        s.allow_failure,s.coverage,s.pipeline_id,u.api_id AS author_id,u.username,
        coalesce(u.display_name,u.username) AS display_name,{} AS public_email
        FROM ci_commit_statuses s JOIN ci_pipelines c ON c.id=s.pipeline_id
        JOIN accounts u ON u.username=coalesce(s.actor,c.actor)",
        profiles::PUBLIC_EMAIL
    )
}

async fn one(db: &mut PgConnection, app: &App, pipeline: i64, id: i64) -> WebResult<Json<Value>> {
    sqlx::query_as::<_, Status>(&format!("{} WHERE s.pipeline_id=$1 AND s.id=$2", select()))
        .bind(pipeline)
        .bind(id)
        .fetch_one(db)
        .await
        .map_err(internal)
        .map(|status| Json(status.json(app)))
}

#[derive(Deserialize)]
struct Filters {
    #[serde(flatten)]
    paging: Pagination,
    #[serde(rename = "ref")]
    reference: Option<String>,
    stage: Option<String>,
    name: Option<String>,
    pipeline_id: Option<String>,
    all: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, sha)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<Filters>,
) -> WriteResult<Response> {
    let actor = identify_v4(&app.db, &headers)
        .await
        .map_err(project_error)?;
    let (project, repo) = repository(&app, actor, &id).await?;
    let page = filter.paging.validate()?;
    let pipeline_id = filter
        .pipeline_id
        .as_deref()
        .map(str::parse::<i64>)
        .transpose()
        .map_err(|_| parameter_error("pipeline_id is invalid"))?;
    let all = match filter
        .all
        .as_deref()
        .unwrap_or("false")
        .to_ascii_lowercase()
        .as_str()
    {
        "1" | "true" | "yes" => true,
        "0" | "false" | "no" => false,
        _ => return Err(parameter_error("all is invalid").into()),
    };
    let direction = match filter.sort.as_deref().unwrap_or("asc") {
        "asc" => "ASC",
        "desc" => "DESC",
        _ => return Err(parameter_error("sort does not have a valid value").into()),
    };
    let order = match filter.order_by.as_deref().unwrap_or("id") {
        "id" => format!("s.id {direction}"),
        "pipeline_id" => format!("s.pipeline_id {direction},s.id {direction}"),
        _ => return Err(parameter_error("order_by does not have a valid value").into()),
    };
    // CE verifies a commit exists, then filters pipelines on the literal SHA parameter.
    resolve(&repo, &sha).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let external_only = external_only(&mut tx, &project).await?;
    const SCOPE: &str = "WHERE c.project_id=$1 AND c.sha=$2
        AND ($3 OR NOT s.retried)
        AND ($4::text IS NULL OR coalesce(c.merge_request_ref,c.branch)=$4)
        AND ($5::text IS NULL OR s.stage=$5) AND ($6::text IS NULL OR s.name=$6)
        AND ($7::bigint IS NULL OR s.pipeline_id=$7) AND (NOT $8 OR c.source='external')";
    let mut args = sqlx::postgres::PgArguments::default();
    use sqlx::Arguments;
    args.add(project.id).map_err(internal)?;
    args.add(sha).map_err(internal)?;
    args.add(all).map_err(internal)?;
    for item in [filter.reference, filter.stage, filter.name] {
        args.add(item.filter(|s| !s.is_empty())).map_err(internal)?;
    }
    args.add(pipeline_id).map_err(internal)?;
    args.add(external_only).map_err(internal)?;
    let count = format!(
        "SELECT count(*) FROM ci_commit_statuses s JOIN ci_pipelines c ON c.id=s.pipeline_id {SCOPE}"
    );
    let total: i64 = sqlx::query_scalar_with(&count, args.clone())
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows = sqlx::query_as_with::<_, Status, _>(
        &format!("{} {SCOPE} ORDER BY {order} LIMIT $9 OFFSET $10", select()),
        args,
    )
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let entries = rows.into_iter().map(|row| row.json(&app)).collect();
    Ok(page.response(&app.origin, &uri, entries, total as u64)?)
}

// CE keeps the external status API available when built-in CI is disabled.
async fn external_only(db: &mut PgConnection, project: &Project) -> WebResult<bool> {
    Ok(ci_visibility::stored(db, project)
        .await?
        .is_some_and(|s| s.builds_access_level == ci_visibility::Level::Disabled))
}
