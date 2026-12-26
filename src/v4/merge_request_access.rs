use super::{
    VISIBLE_PROJECTS,
    ci_visibility::{Level, WriteError},
    find_from, issues, viewer,
};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
};
use axum::{
    extract::{Request, State},
    http::{HeaderMap, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) fn setting(
    explicit: Option<Option<Value>>,
    legacy: Option<bool>,
) -> Result<Option<Level>, WriteError> {
    if let Some(value) = explicit {
        return Level::from_value(
            value.as_ref(),
            "merge_requests_access_level does not have a valid value",
        )
        .map(Some);
    }
    Ok(legacy.map(|enabled| {
        if enabled {
            Level::Enabled
        } else {
            Level::Disabled
        }
    }))
}

pub(super) fn permits(setting: Level, level: Option<i32>) -> bool {
    match setting {
        Level::Enabled => true,
        Level::Private => level.is_some_and(|level| level >= 20),
        Level::Disabled => false,
    }
}

// Callers establish project visibility separately. Unknown settings retain the
// previous route-specific access behavior.
pub(crate) async fn existing_access(
    db: &mut PgConnection,
    project: Uuid,
    actor: &str,
) -> WebResult<bool> {
    sqlx::query_scalar::<_, Option<bool>>("SELECT forge_merge_requests_available($1,$2)")
        .bind(project)
        .bind(actor)
        .fetch_one(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

// New anonymous surfaces require a known setting. Older projects can carry
// imported visibility that GitCrab has not learned yet.
pub(super) async fn anonymous_public_access(
    db: &mut PgConnection,
    project: Uuid,
) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM projects WHERE id=$1 AND ready AND visibility='public'
            AND merge_requests_access_level='enabled' AND forge_merge_requests_available(id,''))",
    )
    .bind(project)
    .fetch_one(db)
    .await
    .map_err(internal)
}

pub(crate) async fn guard_http(State(app): State<App>, request: Request, next: Next) -> Response {
    match http_access(&app, request.uri().path(), request.headers()).await {
        Ok(()) => next.run(request).await,
        Err(error) => error.into_response(),
    }
}

async fn http_access(app: &App, path: &str, headers: &HeaderMap) -> WebResult<()> {
    if !path.contains("/merge_requests") && !path.contains("/reviews") {
        return Ok(());
    }
    let segments: Vec<_> = path.trim_start_matches('/').split('/').collect();
    let project = match segments.as_slice() {
        ["projects", id, "merge_requests", ..]
        | ["projects", id, "repository", "commits", _, "merge_requests"]
        | ["projects", id, "milestones", _, "merge_requests"] => id.to_string(),
        ["api", "projects", owner, name, "reviews", ..] => format!("{owner}/{name}"),
        _ => return Ok(()),
    };
    let project = percent_encoding::percent_decode_str(&project)
        .decode_utf8()
        .map_err(|_| missing())?;
    let (owner, name) = project.rsplit_once('/').unwrap_or(("", ""));
    let setting: Option<Option<Level>> = sqlx::query_scalar(
        "SELECT merge_requests_access_level FROM projects WHERE ready AND
         (api_id=$1 OR id=forge_project_for_route($2,$3))",
    )
    .bind(project.parse::<i64>().ok())
    .bind(owner)
    .bind(name)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    let Some(setting) = setting.flatten() else {
        return Ok(());
    };
    let actor = viewer(app, headers).await?;
    let project = match find_from(app, &actor, &project, VISIBLE_PROJECTS).await {
        Ok(project) => project,
        Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(()),
        Err(error) => return Err(error),
    };
    if !permits(setting, project.direct_level.max(project.group_level)) {
        return Err(issues::forbidden());
    }
    Ok(())
}
