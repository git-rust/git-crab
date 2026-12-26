use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    v4::{
        Pagination, bad_request, ci_jobs, ci_visibility, input::Input, issues, open_repository,
        pipeline_create, refs::write,
    },
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::{IntoResponse, Response},
    routing::get,
};
use serde::Deserialize;
use serde_json::Value;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/resource_groups", get(list))
        .route(
            "/projects/{id}/resource_groups/{key}",
            get(detail).put(update),
        )
        .route(
            "/projects/{id}/resource_groups/{key}/current_job",
            get(jobs).layer(Extension(Queue::Current)),
        )
        .route(
            "/projects/{id}/resource_groups/{key}/upcoming_jobs",
            get(jobs).layer(Extension(Queue::Upcoming)),
        )
}

async fn reader(app: &App, headers: &HeaderMap, id: &str) -> WebResult<issues::Context> {
    let ctx = issues::Context::load(app, headers, id).await?;
    if ctx.permission < Permission::Write {
        return Err(issues::forbidden());
    }
    ci_visibility::existing_reader(&app.db, &ctx.project).await?;
    Ok(ctx)
}

const ENTITY: &str = "jsonb_build_object('id',id,'key',key,'process_mode',process_mode,
    'created_at',created_at,'updated_at',updated_at)";

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let project = reader(&app, &headers, &id).await?.project.id;
    let page = q.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 =
        sqlx::query_scalar("SELECT count(*) FROM ci_resource_groups WHERE project_id=$1")
            .bind(project)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let rows: Vec<Value> = sqlx::query_scalar(&format!(
        "SELECT {ENTITY} FROM ci_resource_groups WHERE project_id=$1 ORDER BY id LIMIT $2 OFFSET $3"
    ))
    .bind(project)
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
    Path((id, key)): Path<(String, String)>,
) -> WebResult<Json<Value>> {
    let project = reader(&app, &headers, &id).await?.project.id;
    sqlx::query_scalar(&format!(
        "SELECT {ENTITY} FROM ci_resource_groups WHERE project_id=$1 AND key=$2"
    ))
    .bind(project)
    .bind(key)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .map(Json)
    .ok_or_else(missing)
}

#[derive(Clone, Copy)]
enum Queue {
    Current,
    Upcoming,
}

async fn jobs(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
    Extension(queue): Extension<Queue>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let ctx = reader(&app, &headers, &id).await?;
    let (project, repo) = open_repository(&app, ctx.actor, ctx.project)?;
    let mut tx = issues::snapshot(&app.db).await?;
    let (group, mode): (i64, String) = sqlx::query_as(
        "SELECT id,process_mode FROM ci_resource_groups WHERE project_id=$1 AND key=$2",
    )
    .bind(project.id)
    .bind(key)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;

    // Match ci_resource_available. Claims retain the resource through cancellation,
    // while oldest/newest-first also look ahead to jobs in later stages.
    let (status, order, page) = match queue {
        Queue::Current => ("j.status IN ('running','canceling')", "", None),
        Queue::Upcoming => {
            let (status, order) = match mode.as_str() {
                "oldest_first" => ("j.status IN ('pending','created')", "j.pipeline_id ASC,"),
                "newest_first" => ("j.status IN ('pending','created')", "j.pipeline_id DESC,"),
                "newest_ready_first" => ("j.status='pending'", "j.pipeline_id DESC,"),
                _ => ("j.status='pending'", ""),
            };
            (status, order, Some(q.validate()?))
        }
    };
    let filter = format!(
        "FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
         WHERE j.resource_group_id=$1 AND p.project_id=$2 AND NOT j.retried AND {status}"
    );
    let (limit, offset, total) = if let Some(page) = &page {
        let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
            .bind(group)
            .bind(project.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
        (i64::from(page.size), page.offset() as i64, total as u64)
    } else {
        (1, 0, 0)
    };
    let ids: Vec<i64> = sqlx::query_scalar(&format!(
        "SELECT j.id {filter} ORDER BY {order} (j.status='pending') DESC, j.id LIMIT $3 OFFSET $4"
    ))
    .bind(group)
    .bind(project.id)
    .bind(limit)
    .bind(offset)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let mut jobs = ci_jobs::resource_group_jobs(&app, &mut tx, &repo, &ids).await?;
    tx.commit().await.map_err(internal)?;
    match page {
        Some(page) => page.response(&app.origin, &uri, jobs, total),
        None => Ok(Json(jobs.pop()).into_response()),
    }
}

#[derive(Deserialize)]
struct Change {
    process_mode: Option<String>,
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
    Input(change): Input<Change>,
) -> WebResult<Json<Value>> {
    let (project, repo, token) = write::writable(&app, &headers, &id).await?;
    let (_guard, mut tx, _permission) =
        pipeline_create::management_lease(&app, &repo, &token).await?;
    ci_visibility::existing_reader(&mut *tx, &project).await?;
    if let Some(mode) = change.process_mode.as_deref()
        && !matches!(
            mode,
            "unordered" | "oldest_first" | "newest_first" | "newest_ready_first"
        )
    {
        return Err(bad_request("process_mode does not have a valid value"));
    }
    let entity = sqlx::query_scalar(&format!(
        "UPDATE ci_resource_groups SET process_mode=coalesce($3,process_mode),
            updated_at=CASE WHEN $3 IS NULL OR $3=process_mode THEN updated_at ELSE now() END
            WHERE project_id=$1 AND key=$2 RETURNING {ENTITY}"
    ))
    .bind(project.id)
    .bind(key)
    .bind(change.process_mode)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(entity))
}
