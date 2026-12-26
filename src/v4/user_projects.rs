use super::{Project, ProjectQuery, issues, project_page_sql, project_summary, viewer};
use crate::{
    App,
    access::{WebResult, internal, missing},
};
use axum::{
    Extension, Router,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
    routing::get,
};

#[derive(Clone, Copy)]
enum Collection {
    Personal,
    Starred,
    Contributed,
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/users/{id}/contributed_projects",
            get(list).layer(Extension(Collection::Contributed)),
        )
        .route(
            "/users/{id}/starred_projects",
            get(list).layer(Extension(Collection::Starred)),
        )
        .route(
            "/users/{id}/projects",
            get(list).layer(Extension(Collection::Personal)),
        )
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Extension(kind): Extension<Collection>,
    Query(q): Query<ProjectQuery>,
) -> WebResult<Response> {
    let viewer = viewer(&app, &headers).await?;
    let page = q.pagination.validate()?;
    let sort = q.order()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let (username,private):(String,bool)=sqlx::query_as(
        "SELECT username,coalesce((profile_details->>'private_profile')::boolean,false)
         FROM accounts WHERE api_id=$1 OR lower(username)=lower($2) ORDER BY api_id=$1 DESC LIMIT 1"
    ).bind(id.parse::<i64>().ok()).bind(&id).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    if private && username != viewer {
        return page.response(&app.origin, &uri, Vec::<serde_json::Value>::new(), 0);
    }
    let scope = match kind {
        Collection::Contributed => {
            "n.kind='group' AND (
            EXISTS(SELECT FROM forge_readable_issues($1,p.id) i WHERE i.author=$2)
            OR (forge_repository_code_readable(p.id,$1) AND (
                EXISTS(SELECT FROM push_events e WHERE e.project_id=p.id AND e.actor=$2)
                OR (forge_merge_requests_available(p.id,$1) AND EXISTS(
                    SELECT FROM reviews r WHERE r.project_id=p.id AND r.author=$2)))))"
        }
        Collection::Personal => "p.owner=$2 AND n.kind='user'",
        Collection::Starred => {
            "EXISTS(SELECT FROM project_stars s WHERE s.project_id=p.id AND s.username=$2)"
        }
    };
    let filter=format!("FROM forge_visible_projects($1) p JOIN namespaces n ON n.id=p.namespace_id
        WHERE {scope} AND ($3='' OR strpos(lower(p.name),lower($3))>0 OR strpos(lower(p.display_name),lower($3))>0)");
    let search = q.search.as_deref().unwrap_or("");
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&viewer)
        .bind(&username)
        .bind(search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let query = project_page_sql(&filter, sort, "LIMIT $4 OFFSET $5");
    let rows: Vec<Project> = sqlx::query_as(&query)
        .bind(&viewer)
        .bind(&username)
        .bind(search)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let projects =
        project_summary::page(&app, &viewer, &rows, q.simple || viewer.is_empty()).await?;
    page.response(&app.origin, &uri, projects, total as u64)
}
