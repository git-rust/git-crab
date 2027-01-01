mod removal;
use super::{bad_request, groups};
use crate::{
    App,
    access::{Permission, WebError, WebResult, identify_v4, internal, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, Method, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
    routing::post,
};
pub(crate) use removal::{purge_projects, worker};
use serde::Deserialize;
use serde_json::json;
use std::fs::File;
use uuid::Uuid;

#[derive(Clone)]
pub(super) enum Change {
    Mark,
    Purge(String),
    Restore,
    Archive,
    Unarchive,
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/restore",
            post(change).layer(Extension(Change::Restore)),
        )
        .route(
            "/projects/{id}/archive",
            post(change).layer(Extension(Change::Archive)),
        )
        .route(
            "/projects/{id}/unarchive",
            post(change).layer(Extension(Change::Unarchive)),
        )
}

#[derive(Default, Deserialize)]
pub(super) struct DeleteQuery {
    #[serde(default, deserialize_with = "super::optional_boolean")]
    permanently_remove: Option<bool>,
    full_path: Option<String>,
}

pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<DeleteQuery>,
    request: Request,
) -> WebResult<Response> {
    let (parts, body) = request.into_parts();
    let bytes = axum::body::to_bytes(body, 8192)
        .await
        .map_err(|_| bad_request("Invalid deletion request"))?;
    let body = if super::input::empty_delete_body(&headers, &bytes) {
        DeleteQuery::default()
    } else {
        super::input::Input::<DeleteQuery>::from_request(
            Request::from_parts(parts, bytes.into()),
            &app,
        )
        .await
        .map_err(|_| bad_request("Invalid deletion request"))?
        .0
    };
    if q.permanently_remove.is_some() && body.permanently_remove.is_some()
        || q.full_path.is_some() && body.full_path.is_some()
    {
        return Err(bad_request("Specify each deletion parameter once"));
    }
    let change = if q
        .permanently_remove
        .or(body.permanently_remove)
        .unwrap_or_default()
    {
        Change::Purge(q.full_path.or(body.full_path).unwrap_or_default())
    } else {
        Change::Mark
    };
    transition(&app, &headers, &id, change).await?;
    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"message":"202 Accepted"})),
    )
        .into_response())
}

async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Extension(change): Extension<Change>,
) -> WebResult<Response> {
    let (actor, number) = transition(&app, &headers, &id, change).await?;
    let project = super::find(&app, &actor, &number.to_string()).await?;
    Ok((
        StatusCode::CREATED,
        Json(super::forks::detail(&app, &actor, &project).await?),
    )
        .into_response())
}

pub(crate) async fn lock(app: &App, project: Uuid, exclusive: bool) -> WebResult<File> {
    crate::discussion_policy::lock_file(
        &app.repos
            .join(format!("{project}.git"))
            .join("forge-project-state.lock"),
        exclusive,
        "Project state is busy",
    )
    .await
}

pub(super) async fn transition(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    change: Change,
) -> WebResult<(String, i64)> {
    let (actor, digest) = crate::access::authenticated_v4(&app.db, headers).await?;
    let initial = super::find_from(app, &actor, id, super::READABLE_PROJECTS).await?;
    if initial.role != "owner" {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    let _guard = lock(app, initial.id, true).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let state = state_for_update(&mut tx, initial.id)
        .await?
        .ok_or_else(missing)?;
    if id.parse::<i64>().ok() != Some(initial.api_id) {
        let (owner, slug) = id.rsplit_once('/').ok_or_else(missing)?;
        let current: Option<Uuid> = sqlx::query_scalar("SELECT forge_project_for_route($1,$2)")
            .bind(owner)
            .bind(slug)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
        if current != Some(initial.id) {
            return Err(missing());
        }
    }
    let role = crate::push_access::lock_membership(&mut tx, initial.id, &actor, Permission::Manage)
        .await?;
    if role != Permission::Manage {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    crate::access::lock_token(&mut tx, &actor, &digest).await?;
    if state.purge_requested {
        return Err(bad_request("Project deletion is in progress"));
    }
    match change {
        Change::Mark if state.parent_pending => {}
        Change::Purge(full_path) => {
            if state.original_slug.is_none() {
                return Err(bad_request("Project must be marked for deletion first."));
            }
            if full_path != format!("{}/{}", state.owner, state.name) {
                return Err(bad_request(
                    "`full_path` is incorrect. You must enter the complete path for the project.",
                ));
            }
            sqlx::query(
                "UPDATE forge_projects SET purge_requested=true,deletion_marked_by=$2 WHERE id=$1",
            )
            .bind(initial.id)
            .bind(&actor)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
        }
        Change::Mark => {
            if state.original_slug.is_some() {
                return Err(bad_request("Project has already been marked for deletion"));
            }
            let suffix = format!("-deletion_scheduled-{}", initial.api_id);
            let name = with_suffix(&state.name, &suffix);
            sqlx::query("UPDATE forge_projects SET original_slug=name,original_title=display_name,deletion_marked_at=clock_timestamp(),name=$2,display_name=$3,deletion_marked_by=$4 WHERE id=$1")
                .bind(initial.id).bind(name).bind(format!("{}{suffix}",state.title)).bind(&actor).execute(&mut *tx).await.map_err(groups::route_error)?;
        }
        Change::Restore => restore(&mut tx, initial.id, state).await?,
        Change::Archive | Change::Unarchive => {
            let inherited: bool = sqlx::query_scalar(
                "SELECT forge_group_archived(namespace_id) FROM forge_projects WHERE id=$1",
            )
            .bind(initial.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
            if inherited || state.parent_pending {
                return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
            }
            if state.archived && matches!(change, Change::Archive) {
                return Err(bad_request("Project is already archived."));
            }
            if state.original_slug.is_some() {
                return Err(bad_request("Restore the scheduled project first"));
            }
            sqlx::query("UPDATE forge_projects SET archived=$2 WHERE id=$1")
                .bind(initial.id)
                .bind(matches!(change, Change::Archive))
                .execute(&mut *tx)
                .await
                .map_err(internal)?;
        }
    }
    tx.commit().await.map_err(internal)?;
    Ok((actor, initial.api_id))
}

#[derive(sqlx::FromRow)]
struct StateRow {
    name: String,
    owner: String,
    title: String,
    original_slug: Option<String>,
    original_title: Option<String>,
    archived: bool,
    purge_requested: bool,
    parent_pending: bool,
    deletion_marked_by: Option<String>,
}

async fn state_for_update(conn: &mut sqlx::PgConnection, id: Uuid) -> WebResult<Option<StateRow>> {
    sqlx::query_as("SELECT name,owner,coalesce(display_name,name) AS title,original_slug,original_title,
        archived,purge_requested,forge_group_pending_deletion(namespace_id) AS parent_pending,deletion_marked_by
        FROM forge_projects WHERE id=$1 AND ready FOR UPDATE")
        .bind(id).fetch_optional(conn).await.map_err(internal)
}

async fn restore(conn: &mut sqlx::PgConnection, id: Uuid, state: StateRow) -> WebResult<()> {
    let original = state
        .original_slug
        .ok_or_else(|| bad_request("Project has not been marked for deletion"))?;
    let collision: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM namespace_routes WHERE full_path=$1)")
            .bind(format!("{}/{original}", state.owner))
            .fetch_one(&mut *conn)
            .await
            .map_err(internal)?;
    let suffix = if collision {
        format!("-{}", &Uuid::new_v4().simple().to_string()[..5])
    } else {
        String::new()
    };
    let name = with_suffix(&original, &suffix);
    let title = state.original_title.map(|s| format!("{s}{suffix}"));
    sqlx::query("UPDATE forge_projects SET name=$2,display_name=$3,deletion_marked_at=NULL,deletion_marked_by=NULL,
        original_slug=NULL,original_title=NULL,purge_requested=false WHERE id=$1")
        .bind(id).bind(name).bind(title).execute(conn).await.map_err(groups::route_error)?;
    Ok(())
}
fn with_suffix(slug: &str, suffix: &str) -> String {
    // GitCrab project slugs are ASCII and at most 64 bytes.
    let prefix: String = slug.chars().take(64 - suffix.len()).collect();
    format!("{prefix}{suffix}")
}

pub(crate) async fn is_writable(db: &mut sqlx::PgConnection, project: Uuid) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1 FOR KEY SHARE",
    )
    .bind(project)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

pub(crate) async fn writable(db: &mut sqlx::PgConnection, project: Uuid) -> WebResult<()> {
    if !is_writable(db, project).await? {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    Ok(())
}

// Shared before project mutations, exclusive for archive and restore. Streamed Git pushes also
// recheck the state under the publication transaction, including requests arriving over SSH.
pub(crate) async fn guard_http(State(app): State<App>, request: Request, next: Next) -> Response {
    match http_guard(
        &app,
        request.method(),
        request.uri().path(),
        request.headers(),
    )
    .await
    {
        Ok(_guard) => next.run(request).await,
        Err(e) => {
            if request.uri().path().starts_with("/api/v4/") {
                (e.0, Json(json!({"message":e.1}))).into_response()
            } else {
                e.into_response()
            }
        }
    }
}

async fn http_guard(
    app: &App,
    method: &Method,
    path: &str,
    headers: &HeaderMap,
) -> WebResult<Option<File>> {
    if matches!(*method, Method::GET | Method::HEAD | Method::OPTIONS) {
        return Ok(None);
    }
    let mut parts = path.trim_start_matches('/').split('/');
    let raw = match (parts.next(), parts.next()) {
        (Some("api"), Some("v4")) if parts.next() == Some("projects") => {
            let Some(id) = parts.next() else {
                return Ok(None);
            };
            let rest: Vec<_> = parts.collect();
            // Package writes resolve deploy and job tokens and recheck writability under the project row lock.
            if rest.first() == Some(&"packages")
                || (*method == Method::DELETE && rest.is_empty())
                // Maintainers may still disable integrations on archived projects.
                || (*method == Method::DELETE
                    && matches!(rest.as_slice(), ["integrations" | "services", _]))
                || (*method == Method::POST
                    && matches!(rest.as_slice(), ["archive"] | ["unarchive"] | ["restore"]))
            {
                return Ok(None);
            }
            id.to_owned()
        }
        (Some("api"), Some("projects")) => {
            let (Some(owner), Some(project)) = (parts.next(), parts.next()) else {
                return Ok(None);
            };
            format!("{owner}/{project}")
        }
        (Some(owner), Some(project)) if project.ends_with(".git") => {
            let rest: Vec<_> = parts.collect();
            if matches!(
                rest.as_slice(),
                ["git-upload-pack"]
                    | ["info", "lfs", "objects", "batch"]
                    | ["info", "lfs", "locks", "verify"]
            ) {
                return Ok(None);
            }
            format!("{owner}/{}", project.trim_end_matches(".git"))
        }
        _ => return Ok(None),
    };
    let id = percent_encoding::percent_decode_str(&raw)
        .decode_utf8()
        .map_err(|_| missing())?;
    let (owner, name) = id.rsplit_once('/').unwrap_or(("", ""));
    let project: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM forge_projects WHERE ready AND (api_id=$1 OR id=forge_project_for_route($2,$3))",
    )
    .bind(id.parse::<i64>().ok())
    .bind(owner)
    .bind(name)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    let Some(project) = project else {
        return Ok(None);
    };
    let guard = lock(app, project, false).await?;
    let frozen: Option<(bool, String)> = sqlx::query_as(
        "SELECT archived OR deletion_marked_at IS NOT NULL OR forge_group_pending_deletion(namespace_id),visibility FROM forge_projects WHERE id=$1",
    )
    .bind(project)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    if let Some((true, visibility)) = frozen {
        if visibility != "public" {
            let actor = identify_v4(&app.db, headers).await.map_err(|_| missing())?;
            let visible: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM forge_readable_projects($2) WHERE id=$1)",
            )
            .bind(project)
            .bind(actor)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
            if !visible {
                return Err(missing());
            }
        }
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    Ok(Some(guard))
}
