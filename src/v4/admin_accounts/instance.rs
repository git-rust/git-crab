use super::{Actor, Input, Operation, UserWriteError, actor, admin_transaction};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::registration,
    v4::{bad_request, optional_boolean, present},
};
use axum::{
    Extension, Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;

pub(super) mod statistics;

pub(in crate::v4) fn instance_routes() -> Router<App> {
    Router::new()
        .route("/application/settings", get(settings).put(update))
        .route("/application/statistics", get(statistics::application))
        .route("/admin/worker_status", get(worker_status))
        .route("/audit_events", get(statistics::audit_events))
        .route("/users/{id}/block", post(block).layer(Extension(true)))
        .route("/users/{id}/unblock", post(block).layer(Extension(false)))
        .route("/users/{id}/custom_attributes", get(attributes))
        .route("/users/{id}/custom_attributes/{key}", get(attribute))
}

async fn worker_status(State(app): State<App>, headers: HeaderMap) -> WebResult<Response> {
    let auth = admin_transaction(&app, &headers).await?;
    auth.rollback().await.map_err(internal)?;
    crate::health::workers::response(&app).await
}

pub(crate) async fn require_group_creation(conn: &mut PgConnection, actor: &str) -> WebResult<()> {
    let allowed: Option<bool>=sqlx::query_scalar(
      "SELECT NOT blocked AND (instance_admin OR (a.can_create_group AND s.top_level_group_creation_enabled))
       FROM accounts a CROSS JOIN instance_settings s WHERE a.username=$1 FOR SHARE OF a,s"
    ).bind(actor).fetch_optional(conn).await.map_err(internal)?;
    if allowed != Some(true) {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    Ok(())
}

pub(in crate::v4) const PROJECT_LIMIT: &str =
    "You cannot create projects in your personal namespace. Contact your GitLab administrator.";

// The namespace lock serializes reservations and transfers. Lock the account
// before counting so a concurrent limit change cannot race the reservation.
pub(crate) async fn require_project_creation(
    conn: &mut PgConnection,
    owner: &str,
    retry: Option<&str>,
) -> WebResult<()> {
    let row: Option<bool> =
        sqlx::query_scalar("SELECT blocked FROM accounts WHERE username=$1 FOR SHARE")
            .bind(owner)
            .fetch_optional(&mut *conn)
            .await
            .map_err(internal)?;
    let Some(blocked) = row else {
        return Ok(());
    };
    let allowed: bool = sqlx::query_scalar(
        "SELECT forge_personal_project_allowed($1)
        OR EXISTS(SELECT FROM forge_projects WHERE owner=$1 AND name=$2)",
    )
    .bind(owner)
    .bind(retry)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    if blocked || !allowed {
        return Err(WebError(StatusCode::FORBIDDEN, PROJECT_LIMIT));
    }
    Ok(())
}

pub(super) async fn audit(
    conn: &mut PgConnection,
    me: &Actor,
    subject: Option<i64>,
    action: &str,
    fields: &[&str],
) -> WebResult<()> {
    sqlx::query("INSERT INTO instance_admin_events(actor_id,actor,subject_id,action,fields) VALUES($1,$2,$3,$4,$5)")
        .bind(me.user_id).bind(&me.name).bind(subject).bind(action).bind(fields)
        .execute(conn).await.map_err(internal)?;
    Ok(())
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub(super) struct Changes {
    #[serde(default, deserialize_with = "optional_boolean")]
    keep_latest_artifact: Option<bool>,
    default_artifacts_expire_in: Option<String>,
    default_projects_limit: Option<i32>,
    #[serde(default, deserialize_with = "present")]
    default_syntax_highlighting_theme: Option<Option<Value>>,
    minimum_password_length: Option<i32>,
    deletion_adjourned_period: Option<i32>,
    #[serde(default, deserialize_with = "optional_boolean")]
    signup_enabled: Option<bool>,
    #[serde(default, deserialize_with = "optional_boolean")]
    can_create_group: Option<bool>,
    #[serde(default, deserialize_with = "optional_boolean")]
    top_level_group_creation_enabled: Option<bool>,
}

pub(super) async fn read(conn: &mut PgConnection) -> WebResult<Value> {
    let mut row: Value =
        sqlx::query_scalar("SELECT (to_jsonb(s)-'singleton') || jsonb_build_object('keep_latest_artifact',c.keep_latest_artifact,'default_artifacts_expire_in',c.default_artifacts_expire_in) FROM instance_settings s CROSS JOIN ci_artifact_settings c WHERE c.singleton")
            .fetch_one(conn)
            .await
            .map_err(internal)?;
    // CE encodes the developer creation level as 2, not the membership level 30.
    row["default_project_creation"] = json!(2);
    if !registration::enabled() {
        row["signup_enabled"] = json!(false);
    }
    Ok(row)
}

pub(super) async fn change(
    conn: &mut PgConnection,
    me: &Actor,
    changes: Changes,
) -> Result<Value, UserWriteError> {
    if changes.signup_enabled == Some(true) && !registration::enabled() {
        return Err(bad_request("Registration is disabled by the instance operator").into());
    }
    let mut errors = serde_json::Map::new();
    if changes.default_projects_limit.is_some_and(|v| v < 0) {
        errors.insert(
            "default_projects_limit".into(),
            json!(["must be greater than or equal to 0"]),
        );
    }
    // CE accepts numeric form values and rejects an explicit null.
    let theme = changes.default_syntax_highlighting_theme.and_then(|raw| {
        let id = match raw {
            Some(Value::String(s)) => s.parse::<i32>().ok(),
            Some(value) => value.as_i64().and_then(|v| i32::try_from(v).ok()),
            None => None,
        };
        if !matches!(id, Some(1..=7)) {
            let mut messages = Vec::new();
            match id {
                None => messages.push("is not a number"),
                Some(..=0) => messages.push("must be greater than 0"),
                _ => {}
            }
            messages.push("must be a valid syntax highlighting theme ID");
            errors.insert("default_syntax_highlighting_theme".into(), json!(messages));
        }
        id
    });
    for (field, v, min, max) in [
        (
            "minimum_password_length",
            changes.minimum_password_length,
            8,
            128,
        ),
        (
            "deletion_adjourned_period",
            changes.deletion_adjourned_period,
            1,
            90,
        ),
    ] {
        if let Some(value) = v {
            if value < min {
                let message = if min == 1 {
                    "must be greater than 0"
                } else {
                    "must be greater than or equal to 8"
                };
                errors.insert(field.into(), json!([message]));
            } else if value > max {
                errors.insert(
                    field.into(),
                    json!([format!("must be less than or equal to {max}")]),
                );
            }
        }
    }
    if !errors.is_empty() {
        return Err(UserWriteError::Validation(Value::Object(errors)));
    }
    sqlx::query("SELECT FROM instance_settings FOR UPDATE")
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
    let before = read(conn).await?;
    crate::v4::artifact_settings::change(
        conn,
        changes.keep_latest_artifact,
        changes.default_artifacts_expire_in.as_deref(),
    )
    .await?;
    sqlx::query(
        "UPDATE instance_settings SET
       default_projects_limit=coalesce($1,default_projects_limit),
       minimum_password_length=coalesce($2,minimum_password_length),
       deletion_adjourned_period=coalesce($3,deletion_adjourned_period),
       signup_enabled=coalesce($4,signup_enabled),
       can_create_group=coalesce($5,can_create_group),
       top_level_group_creation_enabled=coalesce($6,top_level_group_creation_enabled),
       default_syntax_highlighting_theme=coalesce($7,default_syntax_highlighting_theme)",
    )
    .bind(changes.default_projects_limit)
    .bind(changes.minimum_password_length)
    .bind(changes.deletion_adjourned_period)
    .bind(changes.signup_enabled)
    .bind(changes.can_create_group)
    .bind(changes.top_level_group_creation_enabled)
    .bind(theme)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    let after = read(conn).await?;
    let fields = before
        .as_object()
        .expect("settings row")
        .iter()
        .filter_map(|(key, value)| (value != &after[key]).then_some(key.as_str()))
        .collect::<Vec<_>>();
    if !fields.is_empty() {
        audit(conn, me, None, "settings", &fields).await?;
    }
    Ok(after)
}

async fn settings(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Value>> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let value = read(&mut tx).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(value))
}
async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Input(changes): Input<Changes>,
) -> Result<Json<Value>, UserWriteError> {
    let (me, mut tx) = actor(&app, &headers, Operation::Administer).await?;
    let value = change(&mut tx, &me, changes).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(value))
}

async fn block(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
    Extension(blocked): Extension<bool>,
) -> WebResult<Response> {
    let (me, mut tx) = actor(&app, &headers, Operation::ChangeAccountVisibility).await?;
    let changed = set_blocked(&mut tx, &me, id, blocked).await?;
    tx.commit().await.map_err(internal)?;
    if blocked && !changed {
        return Ok(StatusCode::CREATED.into_response());
    }
    Ok((StatusCode::CREATED, Json(changed)).into_response())
}

/// Block an account and end its browser sessions.
pub(crate) async fn suspend(conn: &mut PgConnection, username: &str) -> sqlx::Result<()> {
    // CE keeps personal tokens, but a browser must sign in again after unblock.
    for statement in [
        "UPDATE accounts SET blocked=true WHERE username=$1",
        "DELETE FROM browser_sessions WHERE username=$1",
        "DELETE FROM browser_remember_tokens WHERE username=$1",
        "DELETE FROM account_totp_challenges WHERE account_id=(SELECT api_id FROM accounts WHERE username=$1)",
        "INSERT INTO ci_schedule_owner_checks(owner) VALUES($1) ON CONFLICT DO NOTHING",
    ] {
        sqlx::query(statement)
            .bind(username)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}

pub(super) async fn set_blocked(
    conn: &mut PgConnection,
    me: &Actor,
    id: i64,
    blocked: bool,
) -> WebResult<bool> {
    if blocked && id == me.user_id {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "403 Forbidden - The API initiating user cannot be blocked by the API",
        ));
    }
    let (name, old, bot): (String, bool, bool) = sqlx::query_as(
        "SELECT username,blocked,resource_bot FROM accounts WHERE api_id=$1 FOR NO KEY UPDATE",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::NOT_FOUND, "404 User Not Found"))?;
    if bot {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "An internal user cannot be blocked",
        ));
    }
    if old == blocked {
        return Ok(false);
    }
    if blocked {
        suspend(conn, &name).await.map_err(internal)?;
    } else {
        sqlx::query("UPDATE accounts SET blocked=false WHERE api_id=$1")
            .bind(id)
            .execute(&mut *conn)
            .await
            .map_err(internal)?;
    }
    audit(
        conn,
        me,
        Some(id),
        if blocked {
            "blocked_by"
        } else {
            "unblocked_by"
        },
        &[],
    )
    .await?;
    Ok(true)
}

async fn latest(app: &App, headers: &HeaderMap, id: i64) -> WebResult<Vec<Value>> {
    let mut tx = admin_transaction(app, headers).await?;
    sqlx::query("SELECT FROM accounts WHERE api_id=$1")
        .bind(id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let attrs=sqlx::query_scalar("SELECT DISTINCT ON (action) jsonb_build_object('key',action,'value',
        actor||'/'||actor_id||'+'||to_char(created_at AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS UTC'))
        FROM instance_admin_events WHERE subject_id=$1 AND action IN ('blocked_by','unblocked_by') ORDER BY action,id DESC")
        .bind(id).fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(attrs)
}
async fn attributes(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<Json<Vec<Value>>> {
    latest(&app, &headers, id).await.map(Json)
}
async fn attribute(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(i64, String)>,
) -> WebResult<Json<Value>> {
    latest(&app, &headers, id)
        .await?
        .into_iter()
        .find(|row| row["key"] == key)
        .map(Json)
        .ok_or_else(missing)
}
