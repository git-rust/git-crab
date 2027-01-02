//! Integration service-hook logs. The caller holds the project's maintainer
//! and session locks. The integration row protects both lookup and replay.
use super::{groups, lifecycle};
use crate::{
    access::{WebError, WebResult, internal, missing},
    v4::webhooks,
};
use axum::http::StatusCode;
use chrono::{DateTime, Utc};
use serde_json::Value;
use sqlx::{FromRow, PgConnection};
use uuid::Uuid;

pub(super) fn supported(slug: &str) -> bool {
    matches!(
        slug,
        "jenkins" | "drone-ci" | "buildkite" | "squash-tm" | "datadog" | "packagist"
    )
}

#[derive(FromRow)]
pub(in crate::v4) struct Log {
    pub id: i64,
    pub event_type: String,
    pub created_at: DateTime<Utc>,
    pub response_status: String,
    pub execution_duration: f64,
    pub request_data: Value,
    pub attempt: i16,
}

pub(super) async fn record(
    db: &mut PgConnection,
    delivery: i64,
    status: Option<u16>,
    seconds: f64,
) -> sqlx::Result<()> {
    sqlx::query("INSERT INTO integration_hook_logs(integration_id,project_id,event_type,event_id,payload,attempt,response_status,execution_duration)
        SELECT integration_id,project_id,event_type,event_id,payload,attempts+1,$2,$3
        FROM integration_deliveries WHERE id=$1")
        .bind(delivery)
        .bind(status.map(|code|code.to_string()).unwrap_or_else(||"internal error".to_owned()))
        .bind(seconds).execute(db).await?;
    Ok(())
}

async fn active(db: &mut PgConnection, project: Uuid, slug: &str) -> WebResult<i64> {
    if !supported(slug) {
        return Err(missing());
    }
    groups::lock_shared(db).await?;
    sqlx::query_scalar(
        "SELECT i.id FROM integration_sources($1,NULL) s
        JOIN integrations i ON i.id=s.id AND i.updated_at=s.updated_at
        WHERE s.active AND s.slug=$2 FOR SHARE OF i",
    )
    .bind(project)
    .bind(slug)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

#[derive(FromRow)]
pub(in crate::v4) struct Service {
    pub slug: String,
    pub id: i64,
    pub active: bool,
    pub updated_at: DateTime<Utc>,
}

pub(in crate::v4) async fn services(
    db: &mut PgConnection,
    project: Uuid,
) -> WebResult<Vec<Service>> {
    sqlx::query_as("SELECT slug,id,active,updated_at FROM integration_sources($1,NULL)")
        .bind(project)
        .fetch_all(db)
        .await
        .map_err(internal)
}

pub(in crate::v4) async fn list(
    db: &mut PgConnection,
    project: Uuid,
    slug: &str,
    page: i64,
) -> WebResult<Vec<Log>> {
    let id = active(db, project, slug).await?;
    sqlx::query_as("SELECT id,event_type,created_at,response_status,execution_duration,attempt,'null'::jsonb AS request_data
        FROM integration_hook_logs
        WHERE project_id=$1 AND integration_id=$2 AND created_at BETWEEN CURRENT_DATE-7 AND CURRENT_TIMESTAMP
        ORDER BY id DESC LIMIT 21 OFFSET $3")
        .bind(project).bind(id).bind((page.max(1)-1).saturating_mul(20)).fetch_all(db).await.map_err(internal)
}

pub(in crate::v4) async fn get(
    db: &mut PgConnection,
    project: Uuid,
    slug: &str,
    event: i64,
) -> WebResult<Log> {
    let id = active(db, project, slug).await?;
    // Only allow identifiers into HTML. Payloads can include descriptions,
    // comments, commit messages and other user-controlled private content.
    sqlx::query_as(
        "SELECT id,event_type,created_at,response_status,execution_duration,attempt,
        jsonb_strip_nulls(jsonb_build_object('object_kind',event_type,
          'project_id',payload#>'{project,id}','object_id',payload#>'{object_attributes,id}',
          'build_id',payload->'build_id','pipeline_id',payload->'pipeline_id',
          'checkout_sha',payload->'checkout_sha')) AS request_data
        FROM integration_hook_logs WHERE project_id=$1 AND integration_id=$2 AND id=$3
        AND created_at BETWEEN CURRENT_DATE-7 AND CURRENT_TIMESTAMP",
    )
    .bind(project)
    .bind(id)
    .bind(event)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

pub(in crate::v4) async fn resend(
    db: &mut PgConnection,
    project: Uuid,
    slug: &str,
    event: i64,
    actor: &str,
) -> WebResult<()> {
    lifecycle::writable(db, project).await?;
    let id = active(db, project, slug).await?;
    if !webhooks::allow_resend(db, project, actor).await? {
        return Err(WebError(
            StatusCode::TOO_MANY_REQUESTS,
            "Too many resend requests",
        ));
    }
    // Never retarget an old delivery to a replacement integration or a new
    // namespace. Preserve its idempotency key and use the normal FIFO worker.
    let queued=sqlx::query("INSERT INTO integration_deliveries(integration_id,project_id,event_type,event_id,payload,manual_retry)
        SELECT h.integration_id,h.project_id,h.event_type,h.event_id,h.payload,true
        FROM integration_hook_logs h JOIN forge_projects p ON p.id=h.project_id
        WHERE h.project_id=$1 AND h.integration_id=$2 AND h.id=$3
        AND h.created_at BETWEEN CURRENT_DATE-7 AND CURRENT_TIMESTAMP
        AND h.payload#>>'{project,path_with_namespace}' = p.owner||'/'||p.name
        AND EXISTS(SELECT FROM project_event_integrations(h.project_id,h.event_type) WHERE id=h.integration_id)
        FOR SHARE OF h")
        .bind(project).bind(id).bind(event).execute(db).await.map_err(internal)?;
    if queued.rows_affected() == 0 {
        return Err(missing());
    }
    Ok(())
}
