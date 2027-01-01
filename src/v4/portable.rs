//! Project exports belong to the requesting user. Recheck current permissions
//! at submission, generation and download, even for an already assembled file.
mod archive;

use super::{Project, bad_request, input::NestedInput, project_error};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
};
use axum::{
    Json, Router,
    extract::{FromRequest, Path, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Postgres, Transaction};
use std::time::Duration;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/import", get(import_status))
        .route("/projects/{id}/export", get(status).post(start))
        .route("/projects/{id}/export/download", get(download))
}

pub(crate) fn web_routes() -> Router<App> {
    Router::new().route("/{owner}/{project}/download_export", get(web_download))
}

struct Grant {
    tx: Transaction<'static, Postgres>,
    project: Project,
    actor: String,
}

async fn authorize(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Grant> {
    let (actor, token) = authenticated_v4(&app.db, headers).await.map_err(|e| {
        if !headers.contains_key(header::AUTHORIZATION) && !headers.contains_key("private-token") {
            project_error(missing())
        } else {
            project_error(e)
        }
    })?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let project = super::find_from_connection(&mut *tx, &actor, id, super::VISIBLE_PROJECTS)
        .await
        .map_err(project_error)?;
    let permission = Permission::from_role(&project.role)?;
    if permission < Permission::Maintain
        || crate::push_access::lock_membership(&mut tx, project.id, &actor, permission).await?
            < Permission::Maintain
    {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    lock_token(&mut tx, &actor, &token).await?;
    Ok(Grant { tx, project, actor })
}

fn identity(project: &Project, created: DateTime<Utc>, description: Option<String>) -> Value {
    json!({"id":project.api_id,"name":project.display_name,"path":project.name,
        "description":description.filter(|s|!s.is_empty()),
        "name_with_namespace":format!("{} / {}",project.namespace_full_name,project.display_name),
        "path_with_namespace":format!("{}/{}",project.owner,project.name),
        "created_at":created.to_rfc3339_opts(chrono::SecondsFormat::Millis,true)})
}

async fn import_status(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Json<Value>> {
    let (actor, token) = authenticated_v4(&app.db, &headers)
        .await
        .map_err(project_error)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let project = super::find_from_connection(&mut *tx, &actor, &id, super::VISIBLE_PROJECTS)
        .await
        .map_err(project_error)?;
    lock_token(&mut tx, &actor, &token).await?;
    // Repository imports reserve a row before copying objects. Only a
    // successfully materialized repository is visible to the project API.
    let (created, description, imported): (DateTime<Utc>, Option<String>, bool) = sqlx::query_as(
        "SELECT created_at,description,import_digest IS NOT NULL FROM forge_projects WHERE id=$1 AND ready",
    ).bind(project.id).fetch_one(&mut *tx).await.map_err(internal)?;
    let mut result = identity(&project, created, description);
    result["import_status"] = json!(if imported { "finished" } else { "none" });
    result["import_type"] = json!(imported.then_some("git"));
    result["failed_relations"] = json!([]);
    for field in ["correlation_id", "import_error", "stats"] {
        result[field] = Value::Null;
    }
    Ok(Json(result))
}

pub(super) async fn status(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Json<Value>> {
    let Grant {
        mut tx,
        project,
        actor,
    } = authorize(&app, &headers, &id).await?;
    let (state, created, description): (String, DateTime<Utc>, Option<String>) = sqlx::query_as(
        "SELECT coalesce(e.state,'none'),p.created_at,p.description FROM forge_projects p
         LEFT JOIN project_exports e ON e.project_id=p.id AND e.actor=$2
             AND (e.completed_at IS NULL OR e.completed_at>now()-interval '24 hours')
         WHERE p.id=$1",
    )
    .bind(project.id)
    .bind(&actor)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let path = format!("{}/{}", project.owner, project.name);
    let mut response = identity(&project, created, description);
    response["export_status"] = json!(state);
    if state == "finished" {
        response["_links"] = json!({"api_url":format!("{}api/v4/projects/{}/export/download",app.origin,project.api_id),
            "web_url":format!("{}{path}/download_export",app.origin)});
    }
    Ok(Json(response))
}

#[derive(Default, Deserialize)]
struct Options {
    description: Option<String>,
    #[serde(default, deserialize_with = "relations")]
    excluded_relations: Vec<String>,
    upload: Option<Value>,
}
fn relations<'de, D: serde::Deserializer<'de>>(input: D) -> Result<Vec<String>, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Names {
        List(Vec<String>),
        Csv(String),
    }
    Ok(match Names::deserialize(input)? {
        Names::List(items) => items,
        Names::Csv(s) => s.split(',').map(|x| x.trim().to_owned()).collect(),
    })
}
// The CE project tree plus separately exported file relations. The main,
// snippet and design repositories are required by the importer.
const EXCLUDABLE: &[&str] = &[
    "labels",
    "milestones",
    "issues",
    "snippets",
    "releases",
    "project_members",
    "merge_requests",
    "external_pull_requests",
    "commit_notes",
    "ci_pipelines",
    "auto_devops",
    "pipeline_schedules",
    "container_expiration_policy",
    "protected_branches",
    "protected_tags",
    "project_feature",
    "custom_attributes",
    "project_badges",
    "ci_cd_settings",
    "error_tracking_setting",
    "boards",
    "service_desk_setting",
    "user_contributions",
    "avatar",
    "lfs_objects",
    "uploads",
    "wiki_repository",
];

pub(super) async fn start(
    State(app): State<App>,
    Path(id): Path<String>,
    request: Request,
) -> WebResult<Response> {
    let mut grant = authorize(&app, request.headers(), &id).await?;
    let (parts, body) = request.into_parts();
    let raw = axum::body::to_bytes(body, 65536)
        .await
        .map_err(|_| bad_request("Export parameters too large"))?;
    let query: Options = serde_qs::Config::new()
        .use_form_encoding(true)
        .deserialize_str(&super::input::indexed_form(
            parts.uri.query().unwrap_or_default().as_bytes(),
            None,
        ))
        .map_err(|_| bad_request("Invalid export parameters"))?;
    let options = if raw.is_empty() {
        query
    } else {
        let body =
            NestedInput::<Options>::from_request(Request::from_parts(parts, raw.into()), &app)
                .await
                .map_err(|_| bad_request("Invalid export parameters"))?
                .0;
        Options {
            description: body.description.or(query.description),
            upload: body.upload.or(query.upload),
            excluded_relations: body
                .excluded_relations
                .into_iter()
                .chain(query.excluded_relations)
                .collect(),
        }
    };
    if options.upload.is_some() {
        return Err(bad_request(
            "Use the authenticated download endpoint for this export",
        ));
    }
    let invalid = options
        .excluded_relations
        .iter()
        .map(String::as_str)
        .filter(|s| !EXCLUDABLE.contains(s))
        .collect::<Vec<_>>();
    if !invalid.is_empty() {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":format!("Invalid excluded_relations: {}",invalid.join(", "))})),
        )
            .into_response());
    }
    if !grant.reserve(false).await? {
        return Ok(limited());
    }
    let updated = sqlx::query(
        "INSERT INTO project_exports(project_id,actor,description,excluded)
        VALUES($1,$2,$3,$4) ON CONFLICT(project_id,actor) DO UPDATE SET
          state='queued',requested_at=clock_timestamp(),description=excluded.description,
          excluded=excluded.excluded,archive=NULL,completed_at=NULL
        WHERE project_exports.completed_at IS NOT NULL",
    )
    .bind(grant.project.id)
    .bind(&grant.actor)
    .bind(options.description)
    .bind(options.excluded_relations)
    .execute(&mut *grant.tx)
    .await
    .map_err(internal)?;
    grant.tx.commit().await.map_err(internal)?;
    if updated.rows_affected() == 0 {
        return Err(bad_request("Project export is already in progress"));
    }
    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"message":"202 Accepted"})),
    )
        .into_response())
}

impl Grant {
    async fn reserve(&mut self, download: bool) -> WebResult<bool> {
        sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('export-rate:' || $1,0))")
            .bind(&self.actor)
            .execute(&mut *self.tx)
            .await
            .map_err(internal)?;
        let result=sqlx::query("INSERT INTO project_export_requests(actor,project_id,download)
            SELECT $1,$2,$3 WHERE (SELECT count(*) FROM project_export_requests
                WHERE actor=$1 AND download=$3 AND (NOT $3 OR project_id=$2)
                    AND requested_at>clock_timestamp()-interval '1 minute') < (CASE WHEN $3 THEN 1 ELSE 6 END)")
            .bind(&self.actor).bind(self.project.id).bind(download).execute(&mut *self.tx).await.map_err(internal)?;
        Ok(result.rows_affected() == 1)
    }
}

fn limited() -> Response {
    (StatusCode::TOO_MANY_REQUESTS,[(header::RETRY_AFTER,"60")],
        Json(json!({"message":{"error":"This endpoint has been requested too many times. Try again later."}}))).into_response()
}

async fn web_download(
    app: State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
) -> WebResult<Response> {
    download(app, headers, Path(format!("{owner}/{project}"))).await
}

async fn download(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Response> {
    let mut grant = authorize(&app, &headers, &id).await?;
    if !grant.reserve(true).await? {
        return Ok(limited());
    }
    let file: Option<(Vec<u8>, DateTime<Utc>)> = sqlx::query_as(
        "SELECT archive,completed_at FROM project_exports WHERE project_id=$1 AND actor=$2
         AND state='finished' AND completed_at>now()-interval '24 hours'",
    )
    .bind(grant.project.id)
    .bind(grant.actor)
    .fetch_optional(&mut *grant.tx)
    .await
    .map_err(internal)?;
    grant.tx.commit().await.map_err(internal)?;
    let (data, stamp) = file.ok_or(WebError(
        StatusCode::NOT_FOUND,
        "404 Not found or has expired",
    ))?;
    let filename = format!(
        "{}_{}_export.tar.gz",
        stamp.format("%Y-%m-%d_%H-%M"),
        grant.project.name
    );
    let disposition = format!("attachment; filename=\"{filename}\"; filename*=UTF-8''{filename}");
    Ok((
        [
            (header::CONTENT_TYPE, "application/octet-stream"),
            (header::CACHE_CONTROL, "private, no-store"),
            (header::CONTENT_DISPOSITION, disposition.as_str()),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        data,
    )
        .into_response())
}

#[derive(sqlx::FromRow)]
struct Job {
    project_id: Uuid,
    requested_at: DateTime<Utc>,
    actor: String,
    description: Option<String>,
    excluded: Vec<String>,
}

async fn allowed(app: &App, job: &Job) -> anyhow::Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM project_access a JOIN accounts u ON u.username=a.actor
        WHERE a.id=$1 AND a.actor=$2 AND NOT u.blocked AND a.role IN ('owner','maintainer'))",
    )
    .bind(job.project_id)
    .bind(&job.actor)
    .fetch_one(&app.db)
    .await?)
}

async fn process(app: &App) -> anyhow::Result<bool> {
    // One bounded archive at a time across instances. Losing this connection
    // releases the lock, so a restarted server can pick up an interrupted job.
    let mut lease = app.db.begin().await?;
    let acquired: bool = sqlx::query_scalar(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('portable-exports',0))",
    )
    .fetch_one(&mut *lease)
    .await?;
    if !acquired {
        return Ok(false);
    }
    sqlx::query("DELETE FROM project_export_requests WHERE requested_at<now()-interval '1 minute'")
        .execute(&app.db)
        .await?;
    sqlx::query("DELETE FROM project_exports WHERE completed_at<=now()-interval '24 hours'")
        .execute(&app.db)
        .await?;
    let job: Option<Job> = sqlx::query_as(
        "UPDATE project_exports SET state='started'
        WHERE (project_id,actor)=(SELECT project_id,actor FROM project_exports
        WHERE completed_at IS NULL ORDER BY requested_at LIMIT 1)
        RETURNING project_id,actor,description,excluded,requested_at",
    )
    .fetch_optional(&app.db)
    .await?;
    let Some(job) = job else { return Ok(false) };
    let data = if allowed(app, &job).await? {
        match archive::generate(
            app,
            job.project_id,
            job.description.as_deref(),
            &job.excluded,
        )
        .await
        {
            Ok(data) if data.len() <= 128 * 1024 * 1024 && allowed(app, &job).await? => Some(data),
            _ => None,
        }
    } else {
        None
    };
    sqlx::query(
        "UPDATE project_exports SET archive=$3,completed_at=clock_timestamp(),
        state=CASE WHEN $3::bytea IS NULL THEN 'failed' ELSE 'finished' END
        WHERE project_id=$1 AND actor=$2 AND state='started' AND requested_at=$4",
    )
    .bind(job.project_id)
    .bind(job.actor)
    .bind(data)
    .bind(job.requested_at)
    .execute(&mut *lease)
    .await?;
    lease.commit().await?;
    Ok(true)
}

pub(crate) async fn worker(app: App) {
    loop {
        match app.probe.workers.export.observe(process(&app).await) {
            Ok(true) => continue,
            Ok(false) => {}
            Err(error) => eprintln!("Project export queue unavailable: {error}"),
        }
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
}
