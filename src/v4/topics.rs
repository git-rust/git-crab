pub(super) mod web;

use super::{Pagination, issues, viewer};
use crate::{
    App,
    access::{WebResult, internal, missing},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
    routing::get,
};
use serde::Deserialize;
use serde_json::Value;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/topics", get(list))
        .route("/topics/{id}", get(detail))
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
    organization_id: Option<i64>,
    #[serde(default, deserialize_with = "super::boolean")]
    without_projects: bool,
}

// Match GraphQL visibility. The ID registry alone must never expose names,
// counts from hidden projects or previously detached topics.
const VISIBLE: &str = "FROM forge_visible_projects($1) v
    JOIN forge_projects p ON p.id=v.id
    CROSS JOIN LATERAL unnest(p.topics) a(name)
    JOIN project_topic_ids t ON t.name=a.name";
const ENTITY: &str = "jsonb_build_object('id',t.id,'name',t.name,'title',t.name,
    'description',NULL,'avatar_url',NULL,'organization_id',1,'total_projects_count',count(*))";

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    if q.organization_id.is_some_and(|id| id != 1) {
        return Err(missing());
    }
    let page = q.pagination.validate()?;
    if q.without_projects {
        return page.response(&app.origin, &uri, Vec::<Value>::new(), 0);
    }
    let search = q.search.as_deref().unwrap_or_default().trim();
    if search.contains('\0') {
        return Err(super::bad_request("Invalid topic search"));
    }
    let mut tx = issues::snapshot(&app.db).await?;
    let filter = format!("{VISIBLE} WHERE strpos(lower(t.name),lower($2))>0");
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(DISTINCT t.id) {filter}"))
        .bind(&actor)
        .bind(search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Value> = sqlx::query_scalar(&format!(
        "SELECT {ENTITY} {filter} GROUP BY t.id
        ORDER BY (lower(t.name)=lower($2)) DESC,count(*) DESC,t.name LIMIT $3 OFFSET $4"
    ))
    .bind(actor)
    .bind(search)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, rows, total as u64)
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<Json<Value>> {
    let actor = viewer(&app, &headers).await?;
    sqlx::query_scalar(&format!(
        "SELECT {ENTITY} {VISIBLE} WHERE t.id=$2 GROUP BY t.id"
    ))
    .bind(actor)
    .bind(id)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .map(Json)
    .ok_or_else(issues::item_missing)
}
