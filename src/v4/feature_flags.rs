use super::{
    Project,
    input::{Input, WriteResult},
    issues, lifecycle, parameter_error,
};
use crate::{
    App,
    access::{self, Permission, WebResult, internal, missing},
    ci::OverrideRole,
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::HeaderMap,
    response::Response,
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Postgres, Transaction};

mod flags;
mod strategies;
mod user_lists;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(flags::routes())
        .merge(user_lists::routes())
        .route(
            "/projects/{id}/feature_flags_settings",
            get(settings).put(update_settings),
        )
}

#[derive(Clone, Copy)]
enum Action {
    Read,
    ReadLists,
    Manage,
    UpdateSettings,
}

async fn authorized(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    action: Action,
) -> WebResult<(Project, OverrideRole, Transaction<'static, Postgres>)> {
    let (actor, token) = access::authenticated_v4(&app.db, headers).await?;
    let ctx = issues::Context::member_for(app, actor, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let role =
        crate::push_access::lock_membership(&mut tx, ctx.project.id, &ctx.actor, ctx.permission)
            .await?;
    if role < Permission::Write {
        return Err(issues::forbidden());
    }
    access::lock_token(&mut tx, &ctx.actor, &token).await?;
    if matches!(action, Action::UpdateSettings | Action::Manage) {
        lifecycle::writable(&mut tx, ctx.project.id).await?;
    }
    // Serialize setting changes with authorization of every operation they govern.
    let sql = match action {
        Action::UpdateSettings => {
            "SELECT feature_flags_minimum_role FROM forge_projects WHERE id=$1 FOR NO KEY UPDATE"
        }
        _ => "SELECT feature_flags_minimum_role FROM forge_projects WHERE id=$1 FOR SHARE",
    };
    let minimum: OverrideRole = sqlx::query_scalar(sql)
        .bind(ctx.project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if matches!(action, Action::Manage | Action::ReadLists) && !minimum.allows(role) {
        return Err(issues::forbidden());
    }
    if matches!(action, Action::UpdateSettings) {
        let privileged = matches!(minimum, OverrideRole::Owner | OverrideRole::NoOneAllowed);
        if role < Permission::Maintain || (privileged && role != Permission::Manage) {
            return Err(issues::forbidden());
        }
    }
    Ok((ctx.project, minimum, tx))
}

async fn settings(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let (_, role, tx) = authorized(&app, &headers, &id, Action::Read).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(json!({"minimum_role":role})))
}

#[derive(Deserialize)]
struct Settings {
    minimum_role: Option<OverrideRole>,
}

async fn update_settings(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    input: Result<Input<Settings>, Response>,
) -> WriteResult<Json<Value>> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::UpdateSettings).await?;
    let Input(settings) =
        input.map_err(|_| parameter_error("minimum_role does not have a valid value"))?;
    let role = settings
        .minimum_role
        .ok_or_else(|| parameter_error("minimum_role is missing"))?;
    sqlx::query("UPDATE forge_projects SET feature_flags_minimum_role=$2 WHERE id=$1")
        .bind(project.id)
        .bind(role)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(json!({"minimum_role":role})))
}
