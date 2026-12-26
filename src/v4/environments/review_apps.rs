use super::Access;
use crate::{
    App,
    access::{Permission, internal},
    v4::{
        input::{Input, WriteResult, empty_delete_body},
        parameter_error, parse_timestamp,
    },
};
use axum::{
    Json,
    extract::{FromRequest, Path, Query, Request, State, rejection::QueryRejection},
    http::{HeaderMap, StatusCode},
};
use chrono::{DateTime, SecondsFormat, TimeDelta, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(sqlx::FromRow)]
struct Entry {
    id: i64,
    name: String,
    slug: String,
    external_url: Option<String>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

#[derive(Default, Deserialize)]
pub(super) struct Options {
    before: Option<String>,
    limit: Option<i64>,
    #[serde(default, deserialize_with = "crate::v4::optional_boolean")]
    dry_run: Option<bool>,
}

fn error(status: StatusCode, message: &'static str) -> (StatusCode, Json<Value>) {
    (
        status,
        Json(json!({"message":{
            "scheduled_entries":[], "unprocessable_entries":[], "message":message
        }})),
    )
}

pub(super) async fn preview(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    query: Result<Query<Options>, QueryRejection>,
    request: Request,
) -> WriteResult<Json<Value>> {
    let access = Access::load(&app, &headers, &id, Permission::Read).await?;
    if access.ctx.permission < Permission::Write {
        return Err(error(
            StatusCode::UNAUTHORIZED,
            "You do not have permission to destroy environments in this project",
        )
        .into());
    }
    let invalid = || parameter_error("Invalid review app parameters");
    let Query(query) = query.map_err(|_| invalid())?;
    let (parts, body) = request.into_parts();
    let bytes = axum::body::to_bytes(body, 8192)
        .await
        .map_err(|_| invalid())?;
    let body = if empty_delete_body(&headers, &bytes) {
        Options::default()
    } else {
        Input::<Options>::from_request(Request::from_parts(parts, bytes.into()), &app)
            .await
            .map_err(|_| invalid())?
            .0
    };
    if query.dry_run == Some(false) || body.dry_run == Some(false) {
        return Err(parameter_error("Only dry-run review app cleanup is supported").into());
    }
    let limit = body.limit.or(query.limit).unwrap_or(100);
    if !(1..=1000).contains(&limit) {
        return Err(parameter_error("limit does not have a valid value").into());
    }
    let before = body
        .before
        .or(query.before)
        .as_deref()
        .map(parse_timestamp)
        .transpose()
        .map_err(|_| parameter_error("before is invalid"))?
        .unwrap_or_else(|| Utc::now() - TimeDelta::days(30));

    let mut db = access
        .read_transaction(&app, &id, Permission::Write)
        .await?;
    let rows: Vec<Entry> = sqlx::query_as(
        "SELECT id,name,slug,external_url,created_at,updated_at FROM ci_environments
         WHERE project_id=$1 AND state='stopped' AND name LIKE 'review/%' AND created_at<$2
         ORDER BY created_at,id LIMIT $3",
    )
    .bind(access.ctx.project.id)
    .bind(before)
    .bind(limit)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    db.commit().await.map_err(internal)?;
    if rows.is_empty() {
        let message = concat!(
            "No environments found for scheduled deletion. Either your query did not match any ",
            "environments (default parameters match environments that are 30 days or older), ",
            "or you have insufficient permissions to delete matching environments."
        );
        return Err(error(StatusCode::BAD_REQUEST, message).into());
    }
    let entries: Vec<_> = rows
        .into_iter()
        .map(|row| {
            json!({
                "id":row.id, "name":row.name, "slug":row.slug, "external_url":row.external_url,
                "created_at":row.created_at.to_rfc3339_opts(SecondsFormat::Millis, true),
                "updated_at":row.updated_at.to_rfc3339_opts(SecondsFormat::Millis, true)
            })
        })
        .collect();
    Ok(Json(
        json!({"scheduled_entries":entries,"unprocessable_entries":[]}),
    ))
}
