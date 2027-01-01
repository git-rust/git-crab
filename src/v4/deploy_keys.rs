use super::{Pagination, bad_request, input::NestedInput, issues};
use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal, missing},
    ssh_keys,
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::{get, post},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use uuid::Uuid;

const GRANT: &str = "SELECT k.api_id,k.title,k.fingerprint,k.public_key,k.created_at,
    k.last_used_at,k.expires_at,g.can_push
    FROM project_deploy_keys g JOIN ssh_keys k ON k.id=g.key_id
    WHERE g.project_id=$1 AND k.deploy";

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/deploy_keys", get(list).post(create))
        .route(
            "/projects/{id}/deploy_keys/{key_id}",
            get(one).put(update).delete(remove),
        )
        .route("/projects/{id}/deploy_keys/{key_id}/enable", post(enable))
}

#[derive(sqlx::FromRow)]
struct Grant {
    api_id: i64,
    title: String,
    fingerprint: String,
    public_key: Option<String>,
    created_at: Option<DateTime<Utc>>,
    last_used_at: Option<DateTime<Utc>>,
    expires_at: Option<DateTime<Utc>>,
    can_push: bool,
}

impl Grant {
    fn resource(self, include_grant: bool) -> Value {
        let timestamp = |value: DateTime<Utc>| value.to_rfc3339_opts(SecondsFormat::Millis, true);
        let fingerprint = self.fingerprint.trim_start_matches("SHA256:");
        let mut value = json!({
            "id": self.api_id, "title": self.title, "key": self.public_key,
            "created_at": self.created_at.map(timestamp), "last_used_at": self.last_used_at.map(timestamp),
            "expires_at": self.expires_at.map(timestamp), "usage_type": "auth_and_signing",
            "fingerprint_sha256": fingerprint,
        });
        // GitLab's legacy fingerprint is presentation data. Ownership and uniqueness use SHA-256.
        if let Some(bytes) = self
            .public_key
            .as_deref()
            .and_then(|key| key.split_ascii_whitespace().nth(1))
            .and_then(|key| STANDARD.decode(key).ok())
        {
            value["fingerprint"] = json!(
                md5::compute(bytes)
                    .0
                    .map(|byte| format!("{byte:02x}"))
                    .join(":")
            );
        }
        if include_grant {
            value["can_push"] = json!(self.can_push);
        }
        value
    }
}

async fn context(app: &App, headers: &HeaderMap, id: &str) -> WebResult<issues::Context> {
    let ctx = issues::Context::load(app, headers, id).await?;
    if ctx.permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    Ok(ctx)
}

async fn writable(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Uuid, String, Transaction<'static, Postgres>)> {
    let (actor, digest) = access::authenticated_v4(&app.db, headers).await?;
    let project = super::find(app, &actor, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let permission = crate::push_access::lock_membership(
        &mut tx,
        project.id,
        &actor,
        Permission::from_role(&project.role)?,
    )
    .await?;
    if permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    access::lock_token(&mut tx, &actor, &digest).await?;
    let frozen: bool = sqlx::query_scalar(
        "SELECT archived OR deletion_marked_at IS NOT NULL OR forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1 FOR SHARE",
    )
    .bind(project.id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if frozen {
        return Err(WebError(StatusCode::FORBIDDEN, "Project is read-only"));
    }
    Ok((project.id, actor, tx))
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(page): Query<Pagination>,
) -> WebResult<Response> {
    let ctx = context(&app, &headers, &id).await?;
    let page = page.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM project_deploy_keys g JOIN ssh_keys k ON k.id=g.key_id
         WHERE g.project_id=$1 AND k.deploy",
    )
    .bind(ctx.project.id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let grants =
        sqlx::query_as::<_, Grant>(&format!("{GRANT} ORDER BY k.api_id LIMIT $2 OFFSET $3"))
            .bind(ctx.project.id)
            .bind(i64::from(page.size))
            .bind(page.offset() as i64)
            .fetch_all(&mut *tx)
            .await
            .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        grants
            .into_iter()
            .map(|grant| grant.resource(true))
            .collect(),
        total as u64,
    )
}

async fn grant(db: &mut PgConnection, project: Uuid, number: i64) -> WebResult<Grant> {
    sqlx::query_as(&format!("{GRANT} AND k.api_id=$2"))
        .bind(project)
        .bind(number)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let ctx = context(&app, &headers, &id).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    Ok(Json(
        grant(&mut db, ctx.project.id, number).await?.resource(true),
    ))
}

#[derive(Deserialize)]
struct NewKey {
    title: String,
    key: String,
    #[serde(default)]
    can_push: bool,
    #[serde(default, deserialize_with = "ssh_keys::expiry")]
    expires_at: Option<DateTime<Utc>>,
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    NestedInput(input): NestedInput<NewKey>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (project, actor, mut tx) = writable(&app, &headers, &id).await?;
    let title = ssh_keys::validate_title(&input.title)?;
    let (fingerprint, public_key) =
        ssh_keys::validate_material(title, &input.key, input.expires_at)?;
    sqlx::query(
        "INSERT INTO ssh_keys(id,username,title,fingerprint,public_key,expires_at,usage_type,deploy)
         VALUES($1,$2,$3,$4,$5,$6,'auth',true) ON CONFLICT(fingerprint) DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(&actor)
    .bind(title)
    .bind(&fingerprint)
    .bind(public_key)
    .bind(input.expires_at)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let (key, number, owner, deploy): (Uuid, i64, String, bool) = sqlx::query_as(
        "SELECT id,api_id,username,deploy FROM ssh_keys WHERE fingerprint=$1 FOR NO KEY UPDATE",
    )
    .bind(fingerprint)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(|| bad_request("Fingerprint has already been taken"))?;
    if !deploy {
        return Err(bad_request("Fingerprint has already been taken"));
    }
    if owner == actor {
        attach(&mut tx, project, key, input.can_push).await?;
    } else {
        let attached: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM project_deploy_keys WHERE project_id=$1 AND key_id=$2)",
        )
        .bind(project)
        .bind(key)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        if !attached {
            return Err(bad_request("Fingerprint has already been taken"));
        }
    }
    let body = grant(&mut tx, project, number).await?.resource(true);
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(body)))
}

async fn attach(db: &mut PgConnection, project: Uuid, key: Uuid, can_push: bool) -> WebResult<()> {
    sqlx::query(
        "INSERT INTO project_deploy_keys(project_id,key_id,can_push) VALUES($1,$2,$3)
         ON CONFLICT(project_id,key_id) DO NOTHING",
    )
    .bind(project)
    .bind(key)
    .bind(can_push)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn enable(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (project, actor, mut tx) = writable(&app, &headers, &id).await?;
    let key: Uuid = sqlx::query_scalar(
        "SELECT id FROM ssh_keys WHERE api_id=$1 AND username=$2 AND deploy FOR NO KEY UPDATE",
    )
    .bind(number)
    .bind(actor)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    attach(&mut tx, project, key, false).await?;
    let body = grant(&mut tx, project, number).await?.resource(false);
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(body)))
}

async fn lock_grant(
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
) -> WebResult<(Uuid, String)> {
    let (key, owner): (Uuid, String) = sqlx::query_as(
        "SELECT k.id,k.username FROM ssh_keys k WHERE k.api_id=$1 AND k.deploy
         AND EXISTS(SELECT FROM project_deploy_keys WHERE project_id=$2 AND key_id=k.id)
         FOR NO KEY UPDATE",
    )
    .bind(number)
    .bind(project)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    sqlx::query_scalar::<_, Uuid>(
        "SELECT key_id FROM project_deploy_keys WHERE project_id=$1 AND key_id=$2",
    )
    .bind(project)
    .bind(key)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok((key, owner))
}

#[derive(Deserialize)]
struct Changes {
    title: Option<String>,
    can_push: Option<bool>,
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
    NestedInput(input): NestedInput<Changes>,
) -> WebResult<Json<Value>> {
    let (project, actor, mut tx) = writable(&app, &headers, &id).await?;
    if input.title.is_none() && input.can_push.is_none() {
        return Err(bad_request("title or can_push is required"));
    }
    let (key, owner) = lock_grant(&mut tx, project, number).await?;
    if let Some(title) = input.title.as_deref().filter(|_| owner == actor) {
        sqlx::query(
            "UPDATE ssh_keys SET title=$2 WHERE id=$1 AND NOT EXISTS
                (SELECT FROM project_deploy_keys WHERE key_id=$1 AND project_id<>$3)",
        )
        .bind(key)
        .bind(ssh_keys::validate_title(title)?)
        .bind(project)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    if let Some(can_push) = input.can_push {
        sqlx::query("UPDATE project_deploy_keys SET can_push=$3 WHERE project_id=$1 AND key_id=$2")
            .bind(project)
            .bind(key)
            .bind(can_push)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    let body = grant(&mut tx, project, number).await?.resource(true);
    tx.commit().await.map_err(internal)?;
    Ok(Json(body))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (project, _, mut tx) = writable(&app, &headers, &id).await?;
    let (key, _) = lock_grant(&mut tx, project, number).await?;
    sqlx::query("DELETE FROM project_deploy_keys WHERE project_id=$1 AND key_id=$2")
        .bind(project)
        .bind(key)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    sqlx::query(
        "DELETE FROM ssh_keys WHERE id=$1 AND deploy
         AND NOT EXISTS (SELECT FROM project_deploy_keys WHERE key_id=$1)",
    )
    .bind(key)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
