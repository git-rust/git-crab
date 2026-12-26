use super::{
    Pagination, environments,
    input::{Input, WriteResult},
    issues, parameter_error,
    pipeline_schedules::{parse_cron, parse_timezone},
    require_unmodified_since,
};
use crate::{
    App,
    access::{self, Permission, WebResult, internal},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::{Postgres, Transaction};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/freeze_periods", get(list).post(create))
        .route(
            "/projects/{id}/freeze_periods/{period}",
            get(detail).put(update).delete(remove),
        )
}

#[derive(sqlx::FromRow, Serialize)]
struct Period {
    id: i64,
    freeze_start: String,
    freeze_end: String,
    cron_timezone: String,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

#[derive(Deserialize)]
struct Changes {
    freeze_start: Option<String>,
    freeze_end: Option<String>,
    cron_timezone: Option<String>,
}

impl Changes {
    fn validate(&self) -> WriteResult<()> {
        let mut errors = serde_json::Map::new();
        for (field, value) in [
            ("freeze_start", &self.freeze_start),
            ("freeze_end", &self.freeze_end),
        ] {
            if value
                .as_deref()
                .is_some_and(|cron| parse_cron(cron.trim()).is_err())
            {
                errors.insert(field.to_owned(), json!(["syntax is invalid"]));
            }
        }
        if self
            .cron_timezone
            .as_deref()
            .is_some_and(|zone| parse_timezone(zone).is_err())
        {
            errors.insert("cron_timezone".into(), json!(["syntax is invalid"]));
        }
        if !errors.is_empty() {
            return Err((StatusCode::BAD_REQUEST, Json(json!({"message":errors}))).into());
        }
        Ok(())
    }
}

async fn writable(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Uuid, Transaction<'static, Postgres>)> {
    let (actor, token) = access::authenticated_v4(&app.db, headers).await?;
    let ctx = environments::authorized_for(app, actor, id, Permission::Maintain).await?;
    let (mut tx, permission) =
        crate::push_access::lease(&app.db, ctx.project.id, &ctx.actor, ctx.permission).await?;
    if permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    access::lock_token(&mut tx, &ctx.actor, &token).await?;
    Ok((ctx.project.id, tx))
}

async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let ctx = environments::authorized(&app, &headers, &id, Permission::Read).await?;
    let page = q.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 =
        sqlx::query_scalar("SELECT count(*) FROM ci_freeze_periods WHERE project_id=$1")
            .bind(ctx.project.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let rows: Vec<Period> = sqlx::query_as(
        "SELECT * FROM ci_freeze_periods WHERE project_id=$1
         ORDER BY created_at,id LIMIT $2 OFFSET $3",
    )
    .bind(ctx.project.id)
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
    Path((id, period)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Period>> {
    let ctx = environments::authorized(&app, &headers, &id, Permission::Read).await?;
    sqlx::query_as("SELECT * FROM ci_freeze_periods WHERE project_id=$1 AND id=$2")
        .bind(ctx.project.id)
        .bind(period)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .map(Json)
        .ok_or_else(issues::item_missing)
}

async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Input(input): Input<Changes>,
) -> WriteResult<(StatusCode, Json<Period>)> {
    let (project, mut tx) = writable(&app, &headers, &id).await?;
    let start = input
        .freeze_start
        .as_deref()
        .ok_or_else(|| parameter_error("freeze_start is missing"))?;
    let end = input
        .freeze_end
        .as_deref()
        .ok_or_else(|| parameter_error("freeze_end is missing"))?;
    input.validate()?;
    let row = sqlx::query_as(
        "INSERT INTO ci_freeze_periods(project_id,freeze_start,freeze_end,cron_timezone)
            VALUES($1,$2,$3,$4) RETURNING *",
    )
    .bind(project)
    .bind(start.trim())
    .bind(end.trim())
    .bind(input.cron_timezone.as_deref().unwrap_or("UTC"))
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row)))
}

async fn update(
    State(app): State<App>,
    Path((id, period)): Path<(String, i64)>,
    headers: HeaderMap,
    Input(input): Input<Changes>,
) -> WriteResult<Json<Period>> {
    let (project, mut tx) = writable(&app, &headers, &id).await?;
    input.validate()?;
    let row = sqlx::query_as(
        "UPDATE ci_freeze_periods SET
        freeze_start=coalesce($3,freeze_start), freeze_end=coalesce($4,freeze_end),
        cron_timezone=coalesce($5,cron_timezone),
        updated_at=CASE WHEN freeze_start<>$3 OR freeze_end<>$4 OR cron_timezone<>$5 THEN now() ELSE updated_at END
        WHERE project_id=$1 AND id=$2 RETURNING *",
    )
        .bind(project).bind(period).bind(input.freeze_start.as_deref().map(str::trim))
        .bind(input.freeze_end.as_deref().map(str::trim)).bind(input.cron_timezone)
        .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(issues::item_missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row))
}

async fn remove(
    State(app): State<App>,
    Path((id, period)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (project, mut tx) = writable(&app, &headers, &id).await?;
    let updated = sqlx::query_scalar(
        "DELETE FROM ci_freeze_periods WHERE project_id=$1 AND id=$2 RETURNING updated_at",
    )
    .bind(project)
    .bind(period)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(issues::item_missing)?;
    require_unmodified_since(&headers, updated)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
