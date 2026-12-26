use super::{File, Listing, UploadTarget, link, serve, stage, storage, store};
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
    v4::{Pagination, groups, issues, viewer},
};
use axum::{
    Router,
    extract::{DefaultBodyLimit, Multipart, OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use serde::Deserialize;
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/groups/{group}/uploads",
            get(list)
                .post(upload)
                .layer(DefaultBodyLimit::max(storage::LIMIT + 65536)),
        )
        .route(
            "/groups/{group}/uploads/{upload}",
            get(download).delete(remove),
        )
        .route(
            "/groups/{group}/uploads/{secret}/{filename}",
            get(download).delete(remove),
        )
}

fn maintain(group: &groups::Namespace) -> WebResult<()> {
    if group.access_level < 40 {
        return Err(issues::forbidden());
    }
    Ok(())
}

async fn writable(
    conn: &mut PgConnection,
    actor: &str,
    token: &[u8; 32],
    id: &str,
) -> WebResult<groups::Namespace> {
    groups::lock_shared(conn).await?;
    lock_token(conn, actor, token).await?;
    let group = groups::planning(conn, actor, id).await?;
    if group.archived || group.pending_deletion || group.access_level < 10 {
        return Err(issues::forbidden());
    }
    Ok(group)
}

async fn upload(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    form: Multipart,
) -> WebResult<Response> {
    let (actor, token) = authenticated_v4(&app.db, &headers).await?;
    let initial =
        groups::planning(&mut *app.db.acquire().await.map_err(internal)?, &actor, &id).await?;
    if initial.access_level < 10 {
        return Err(issues::forbidden());
    }
    let (name, file) = stage(form).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let group = writable(&mut tx, &actor, &token, &id).await?;
    if group.id != initial.id {
        return Err(missing());
    }
    let secret = Uuid::new_v4().simple().to_string();
    let writer = storage::Writer::group(&mut tx, group.id, &secret, &name, &actor)
        .await
        .map_err(internal)?;
    let number = writer.id;
    store(&mut tx, writer, file).await?;
    tx.commit().await.map_err(internal)?;
    link(number, &name, &secret, "group", group.id, UploadTarget::Api)
}

async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &id).await?;
    maintain(&group)?;
    let page = q.validate()?;
    let total: i64 = sqlx::query_scalar("SELECT count(*) FROM project_uploads WHERE group_id=$1")
        .bind(group.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows = sqlx::query_as::<_, Listing>(
        "SELECT u.id,u.size,u.filename,u.created_at,u.uploaded_by,a.api_id AS user_id
         FROM project_uploads u LEFT JOIN accounts a ON a.username=u.uploaded_by
         WHERE u.group_id=$1 ORDER BY u.created_at DESC,u.id DESC LIMIT $2 OFFSET $3",
    )
    .bind(group.id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter().map(Listing::entity).collect(),
        total as u64,
    )
}

#[derive(Deserialize)]
pub(super) struct Target {
    group: String,
    upload: Option<i64>,
    secret: Option<String>,
    filename: Option<String>,
}

async fn read(app: &App, headers: &HeaderMap, key: Target, inline: bool) -> WebResult<Response> {
    let actor = viewer(app, headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &key.group).await?;
    if key.upload.is_some() {
        maintain(&group)?;
    }
    let file = sqlx::query_as::<_, File>(
        "SELECT id,size,filename,file_header FROM project_uploads
         WHERE group_id=$1 AND (id=$2 OR (secret=$3 AND filename=$4))",
    )
    .bind(group.id)
    .bind(key.upload)
    .bind(key.secret)
    .bind(key.filename)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    serve(tx, file, inline)
}

async fn download(
    State(app): State<App>,
    Path(key): Path<Target>,
    headers: HeaderMap,
) -> WebResult<Response> {
    read(&app, &headers, key, false).await
}

pub(super) async fn web(
    State(app): State<App>,
    Path(key): Path<Target>,
    headers: HeaderMap,
) -> WebResult<Response> {
    read(&app, &headers, key, true).await
}

async fn remove(
    State(app): State<App>,
    Path(key): Path<Target>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (actor, token) = authenticated_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let group = writable(&mut tx, &actor, &token, &key.group).await?;
    maintain(&group)?;
    let result = sqlx::query(
        "DELETE FROM project_uploads WHERE group_id=$1 AND (id=$2 OR (secret=$3 AND filename=$4))",
    )
    .bind(group.id)
    .bind(key.upload)
    .bind(key.secret)
    .bind(key.filename)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if result.rows_affected() != 1 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
