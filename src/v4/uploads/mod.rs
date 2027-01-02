mod designs;
mod group;
pub(crate) mod import;
mod storage;
pub(super) use storage::LIMIT as SIZE_LIMIT;

use super::{Pagination, bad_request, issues, wiki::attachments};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
};
use axum::{
    Json, Router,
    body::Body,
    extract::{DefaultBodyLimit, Multipart, OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use futures_util::StreamExt;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use tokio::io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(group::routes())
        .route(
            "/projects/{id}/uploads",
            get(list)
                .post(upload)
                .layer(DefaultBodyLimit::max(storage::LIMIT + 65536)),
        )
        .route(
            "/projects/{id}/uploads/{upload}",
            get(by_id).delete(delete_id),
        )
        .route(
            "/projects/{id}/uploads/{secret}/{filename}",
            get(by_name).delete(delete_name),
        )
        .route(
            "/projects/{id}/issues/{iid}/uploads",
            post(upload_internal).layer(DefaultBodyLimit::max(storage::LIMIT + 65536)),
        )
}
pub(crate) fn web_routes() -> Router<App> {
    let editor = post(upload_from_editor).layer(DefaultBodyLimit::max(storage::LIMIT + 65536));
    Router::new()
        .route(
            "/{owner}/{repo}/-/design_management/designs/{design}/{sha}/raw_image",
            get(designs::image),
        )
        .route("/{owner}/{repo}/uploads", editor.clone())
        .route("/{owner}/{repo}/-/uploads", editor)
        .route(
            "/-/group/{group}/uploads/{secret}/{filename}",
            get(group::web),
        )
        .route("/-/project/{id}/uploads/{secret}/{filename}", get(web))
        .route("/{owner}/{repo}/uploads/{secret}/{filename}", get(legacy))
}

#[derive(sqlx::FromRow)]
struct Project {
    id: Uuid,
    api_id: i64,
    role: String,
}
async fn locate(conn: &mut PgConnection, project: &str, actor: &str) -> WebResult<Project> {
    let (owner, name) = project.rsplit_once('/').unwrap_or(("", ""));
    sqlx::query_as("SELECT id,api_id,role FROM forge_readable_projects($1) WHERE api_id=$2 OR id=forge_project_for_route($3,$4)")
        .bind(actor).bind(project.parse::<i64>().ok()).bind(owner).bind(name).fetch_optional(conn).await.map_err(internal)?.ok_or_else(missing)
}
impl Project {
    fn maintain(&self) -> WebResult<()> {
        if Permission::from_role(&self.role)? < Permission::Maintain {
            return Err(issues::forbidden());
        }
        Ok(())
    }
}
async fn authorize_write(
    conn: &mut PgConnection,
    id: &str,
    initial: Uuid,
    actor: &str,
    token: &[u8; 32],
) -> WebResult<Project> {
    super::groups::lock_shared(conn).await?;
    sqlx::query("SELECT FROM forge_projects WHERE id=$1 AND ready FOR SHARE")
        .bind(initial)
        .fetch_optional(&mut *conn)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    lock_token(conn, actor, token).await?;
    super::lifecycle::writable(conn, initial).await?;
    let project = locate(conn, id, actor).await?;
    if initial != project.id {
        return Err(missing());
    }
    Ok(project)
}

enum UploadTarget {
    Api,
    InternalIssue(i64),
    Editor,
    LegacyEditor,
}

async fn upload(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    form: Multipart,
) -> WebResult<Response> {
    receive(&app, &id, &headers, form, UploadTarget::Api).await
}

async fn upload_internal(
    State(app): State<App>,
    Path((id, iid)): Path<(String, i64)>,
    headers: HeaderMap,
    form: Multipart,
) -> WebResult<Response> {
    receive(&app, &id, &headers, form, UploadTarget::InternalIssue(iid)).await
}

async fn upload_from_editor(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    Path((owner, repo)): Path<(String, String)>,
    headers: HeaderMap,
    form: Multipart,
) -> WebResult<Response> {
    let target = if uri.path().ends_with("/-/uploads") {
        UploadTarget::LegacyEditor
    } else {
        UploadTarget::Editor
    };
    receive(&app, &format!("{owner}/{repo}"), &headers, form, target).await
}

async fn receive(
    app: &App,
    id: &str,
    headers: &HeaderMap,
    form: Multipart,
    target: UploadTarget,
) -> WebResult<Response> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let project = locate(&mut *app.db.acquire().await.map_err(internal)?, id, &actor).await?;
    let (name, file) = stage(form).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let issue = if let UploadTarget::InternalIssue(iid) = target {
        // Issue updates lock their issue before taking account locks.
        super::groups::lock_shared(&mut tx).await?;
        Some(
            sqlx::query_scalar::<_, i64>(
                "SELECT id FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR SHARE",
            )
            .bind(project.id)
            .bind(iid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?,
        )
    } else {
        None
    };
    authorize_write(&mut tx, id, project.id, &actor, &token).await?;
    if let Some(issue) = issue {
        let allowed: bool = sqlx::query_scalar("SELECT forge_can_read_issue_upload($1,$2,$3)")
            .bind(&actor)
            .bind(project.id)
            .bind(issue)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
        if !allowed {
            return Err(missing());
        }
    }
    let secret = Uuid::new_v4().simple().to_string();
    let writer = storage::Writer::new(&mut tx, project.id, &secret, &name, Some(&actor))
        .await
        .map_err(internal)?;
    let number = writer.id;
    if let Some(issue) = issue {
        sqlx::query("UPDATE project_uploads SET internal_issue_id=$2 WHERE id=$1")
            .bind(number)
            .bind(issue)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    store(&mut tx, writer, file).await?;
    tx.commit().await.map_err(internal)?;
    link(number, &name, &secret, "project", project.api_id, target)
}

async fn stage(mut form: Multipart) -> WebResult<(String, tokio::fs::File)> {
    // Stage the request without holding database connections or ACL locks while the client sends bytes.
    let mut result = None;
    while let Some(mut field) = form.next_field().await.map_err(form_error)? {
        if field.name() != Some("file") {
            continue;
        }
        if result.is_some() {
            return Err(bad_request("Supply one file"));
        }
        let name = attachments::filename(
            field
                .file_name()
                .ok_or_else(|| bad_request("Missing filename"))?,
        )?;
        let mut file = tokio::fs::File::from_std(tempfile::tempfile().map_err(internal)?);
        let mut size = 0;
        while let Some(data) = field.chunk().await.map_err(form_error)? {
            if data.len() > storage::LIMIT - size {
                return Err(too_large());
            }
            size += data.len();
            file.write_all(&data).await.map_err(internal)?;
        }
        file.rewind().await.map_err(internal)?;
        result = Some((name, file));
    }
    result.ok_or_else(|| bad_request("Missing file"))
}

async fn store(
    conn: &mut PgConnection,
    mut writer: storage::Writer,
    mut file: tokio::fs::File,
) -> WebResult<()> {
    let mut buffer = vec![0; 256 * 1024];
    loop {
        let n = file.read(&mut buffer).await.map_err(internal)?;
        if n == 0 {
            break;
        }
        writer.write(conn, &buffer[..n]).await.map_err(internal)?;
    }
    writer.finish(conn).await.map_err(internal)?;
    Ok(())
}

fn link(
    number: i64,
    name: &str,
    secret: &str,
    scope: &str,
    id: i64,
    target: UploadTarget,
) -> WebResult<Response> {
    let image = attachments::image_name(name);
    let alt = if image {
        name.rsplit_once('.').unwrap().0
    } else {
        name
    };
    let url = format!("/uploads/{secret}/{name}");
    let full_path = format!("/-/{scope}/{id}{url}");
    let attachment = match target {
        UploadTarget::Api | UploadTarget::Editor => &url,
        UploadTarget::InternalIssue(_) | UploadTarget::LegacyEditor => &full_path,
    };
    let markdown = format!("{}[{alt}]({attachment})", if image { "!" } else { "" });
    let body = match target {
        UploadTarget::Editor => {
            return Ok(
                Json(json!({"link":{"alt":alt,"url":url,"markdown":markdown}})).into_response(),
            );
        }
        UploadTarget::LegacyEditor => {
            json!({"id":number,"link":{"alt":alt,"url":url,"full_path":full_path,"markdown":markdown}})
        }
        UploadTarget::Api | UploadTarget::InternalIssue(_) => {
            json!({"id":number,"alt":alt,"url":url,"full_path":full_path,"markdown":markdown})
        }
    };
    Ok((StatusCode::CREATED, Json(body)).into_response())
}

fn too_large() -> WebError {
    WebError(StatusCode::PAYLOAD_TOO_LARGE, "Attachment exceeds 100 MiB")
}
fn form_error(err: axum::extract::multipart::MultipartError) -> WebError {
    if err.status() == StatusCode::PAYLOAD_TOO_LARGE {
        too_large()
    } else {
        bad_request("Invalid upload form")
    }
}

#[derive(sqlx::FromRow)]
struct Listing {
    id: i64,
    size: i64,
    filename: String,
    created_at: DateTime<Utc>,
    user_id: Option<i64>,
    uploaded_by: Option<String>,
}
async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let project = locate(&mut tx, &id, &actor).await?;
    project.maintain()?;
    let page = q.validate()?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM project_uploads WHERE project_id=$1
        AND forge_can_read_issue_upload($2,project_id,internal_issue_id)",
    )
    .bind(project.id)
    .bind(&actor)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows:Vec<Listing>=sqlx::query_as("SELECT coalesce(i.source_upload_id,u.id) AS id,u.size,u.filename,u.created_at,u.uploaded_by,a.api_id AS user_id
        FROM project_uploads u LEFT JOIN accounts a ON a.username=u.uploaded_by
        LEFT JOIN gitlab_upload_imports i ON i.upload_id=u.id AND i.source_upload_id IS NOT NULL
        WHERE u.project_id=$1 AND forge_can_read_issue_upload($2,u.project_id,u.internal_issue_id)
        ORDER BY u.created_at DESC,coalesce(i.source_upload_id,u.id) DESC LIMIT $3 OFFSET $4")
        .bind(project.id).bind(&actor).bind(i64::from(page.size)).bind(page.offset() as i64).fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter().map(Listing::entity).collect(),
        total as u64,
    )
}

impl Listing {
    fn entity(self) -> Value {
        let user=self.user_id.map(|n|json!({"id":n,"name":self.uploaded_by,"username":self.uploaded_by,"public_email":Value::Null}));
        json!({"id":self.id,"filename":self.filename,"size":self.size,"uploaded_by":user,"created_at":self.created_at})
    }
}

enum Key {
    Id(i64),
    Name(String, String),
}
#[derive(sqlx::FromRow)]
struct File {
    id: i64,
    size: i64,
    filename: String,
    file_header: Vec<u8>,
}
async fn lookup(
    conn: &mut PgConnection,
    project: &Project,
    actor: &str,
    key: Key,
) -> WebResult<File> {
    let (number, secret, name) = match key {
        Key::Id(id) => {
            project.maintain()?;
            (Some(id), None, None)
        }
        Key::Name(secret, name) => (None, Some(secret), Some(name)),
    };
    sqlx::query_as(
        "SELECT id,size,filename,file_header FROM project_uploads
        WHERE project_id=$1 AND (id=$2 OR id=(SELECT upload_id FROM gitlab_upload_imports
          WHERE project_id=$1 AND source_upload_id=$2) OR (secret=$3 AND filename=$4))
          AND forge_can_read_issue_upload($5,project_id,internal_issue_id)",
    )
    .bind(project.id)
    .bind(number)
    .bind(secret)
    .bind(name)
    .bind(actor)
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
async fn download(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    key: Key,
    inline: bool,
) -> WebResult<Response> {
    let actor = super::viewer(app, headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let project = locate(&mut tx, project, &actor).await?;
    let file = lookup(&mut tx, &project, &actor, key).await?;
    serve(tx, file, inline)
}
fn serve(tx: Transaction<'static, Postgres>, file: File, inline: bool) -> WebResult<Response> {
    let kind = if inline {
        attachments::media_type(&file.file_header)
    } else {
        "application/octet-stream"
    };
    let disposition = if kind.starts_with("image/") {
        "inline"
    } else {
        "attachment"
    };
    let encoded =
        percent_encoding::utf8_percent_encode(&file.filename, percent_encoding::NON_ALPHANUMERIC);
    let response = Response::builder()
        .header(header::CONTENT_TYPE, kind)
        .header(
            header::CONTENT_DISPOSITION,
            format!("{disposition}; filename*=UTF-8''{encoded}"),
        )
        .header(header::CACHE_CONTROL, "private, no-store")
        .header(header::X_CONTENT_TYPE_OPTIONS, "nosniff")
        .header(
            header::CONTENT_SECURITY_POLICY,
            "default-src 'none'; sandbox",
        )
        .header(header::CONTENT_LENGTH, file.size);
    let body = Body::from_stream(chunks(tx, file.id));
    response.body(body).map_err(internal)
}
fn chunks(
    mut tx: Transaction<'static, Postgres>,
    file: i64,
) -> impl futures_util::Stream<Item = sqlx::Result<Vec<u8>>> {
    async_stream::stream! {
        let mut rows=sqlx::query_scalar("SELECT contents FROM project_upload_chunks WHERE upload_id=$1 ORDER BY chunk_no").bind(file).fetch(&mut *tx);
        while let Some(row)=rows.next().await {yield row}
    }
}
async fn by_id(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    h: HeaderMap,
) -> WebResult<Response> {
    download(&app, &h, &id, Key::Id(number), false).await
}
async fn by_name(
    State(app): State<App>,
    Path((id, secret, name)): Path<(String, String, String)>,
    h: HeaderMap,
) -> WebResult<Response> {
    download(&app, &h, &id, Key::Name(secret, name), false).await
}
async fn web(
    State(app): State<App>,
    Path((id, secret, name)): Path<(String, String, String)>,
    h: HeaderMap,
) -> WebResult<Response> {
    download(&app, &h, &id, Key::Name(secret, name), true).await
}
async fn legacy(
    State(app): State<App>,
    Path((owner, repo, secret, name)): Path<(String, String, String, String)>,
    h: HeaderMap,
) -> WebResult<Response> {
    download(
        &app,
        &h,
        &format!("{owner}/{repo}"),
        Key::Name(secret, name),
        true,
    )
    .await
}

async fn remove(app: &App, headers: &HeaderMap, id: &str, key: Key) -> WebResult<StatusCode> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let initial = locate(&mut tx, id, &actor).await?;
    let project = authorize_write(&mut tx, id, initial.id, &actor, &token).await?;
    project.maintain()?;
    let file = lookup(&mut tx, &project, &actor, key).await?;
    let removed = sqlx::query("DELETE FROM project_uploads WHERE id=$1")
        .bind(file.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if removed.rows_affected() != 1 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
async fn delete_id(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    h: HeaderMap,
) -> WebResult<StatusCode> {
    remove(&app, &h, &id, Key::Id(number)).await
}
async fn delete_name(
    State(app): State<App>,
    Path((id, secret, name)): Path<(String, String, String)>,
    h: HeaderMap,
) -> WebResult<StatusCode> {
    remove(&app, &h, &id, Key::Name(secret, name)).await
}
