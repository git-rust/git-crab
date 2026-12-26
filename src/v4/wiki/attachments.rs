use super::{access, readable_repository, storage, writable};
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::bad_request,
};
use axum::{
    Json,
    extract::{Multipart, Path, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde_json::json;
use uuid::Uuid;

pub(super) const LIMIT: usize = 10 * 1024 * 1024;

pub(in crate::v4) fn filename(raw: &str) -> WebResult<String> {
    let name = raw.rsplit(['/', '\\']).next().unwrap_or("");
    if name.is_empty() || name.starts_with('.') || name.len() > 255 {
        return Err(bad_request("Invalid attachment filename"));
    }
    Ok(name
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || matches!(c, '-' | '_' | '.') {
                c
            } else {
                '_'
            }
        })
        .collect())
}
pub(in crate::v4) fn image_name(name: &str) -> bool {
    name.rsplit_once('.').is_some_and(|(_, s)| {
        matches!(
            s.to_ascii_lowercase().as_str(),
            "png" | "jpg" | "jpeg" | "gif" | "webp"
        )
    })
}

pub(super) async fn upload(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    mut form: Multipart,
) -> WebResult<Response> {
    let (repo, token) = writable(&app, &headers, &id).await?;
    access(
        &mut *app.db.acquire().await.map_err(internal)?,
        repo.id,
        &repo.actor,
    )
    .await?;
    let mut file = None;
    while let Some(field) = form
        .next_field()
        .await
        .map_err(|_| bad_request("Invalid attachment form"))?
    {
        match field.name() {
            Some("branch") => {
                if field
                    .text()
                    .await
                    .map_err(|_| bad_request("Invalid attachment branch"))?
                    != "main"
                {
                    return Err(bad_request("Wiki branch must be main"));
                }
            }
            Some("file") if file.is_none() => {
                let name = filename(
                    field
                        .file_name()
                        .ok_or_else(|| bad_request("Missing attachment filename"))?,
                )?;
                let bytes = field
                    .bytes()
                    .await
                    .map_err(|_| bad_request("Invalid attachment"))?;
                if bytes.len() > LIMIT {
                    return Err(crate::access::WebError(
                        StatusCode::PAYLOAD_TOO_LARGE,
                        "Attachment is too large",
                    ));
                }
                file = Some((name, bytes));
            }
            Some("file") => return Err(bad_request("Supply one attachment")),
            _ => {}
        }
    }
    let (name, bytes) = file.ok_or_else(|| bad_request("Missing attachment"))?;
    let _guard = storage::locked(&app.repos, repo.id).await?;
    let (mut tx, _) =
        crate::push_access::lease(&app.db, repo.id, &repo.actor, repo.permission).await?;
    access(&mut tx, repo.id, &repo.actor).await?;
    crate::access::lock_token(&mut tx, &repo.actor, &token).await?;
    storage::initialize(&repo).await?;
    let parent = storage::head(&app.db, repo.id).await?;
    storage::publish(&repo, parent.as_deref()).await?;
    let path = format!("uploads/{}/{}", Uuid::new_v4().simple(), name);
    let sha = storage::prepare(
        &repo,
        parent.as_deref(),
        None,
        Some((&path, &bytes)),
        &format!("Upload attachment {name}"),
        None,
    )
    .await?;
    sqlx::query("INSERT INTO wiki_commits(project_id,sha) VALUES($1,$2)")
        .bind(repo.id)
        .bind(&sha)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    storage::publish(&repo, Some(&sha)).await?;
    let markdown = if image_name(&name) {
        format!("![{}]({path})", name.rsplit_once('.').unwrap().0)
    } else {
        format!("[{name}]({path})")
    };
    Ok((StatusCode::CREATED,Json(json!({"file_name":name,"file_path":path,"branch":"main","link":{"url":path,"markdown":markdown}}))).into_response())
}

/// Whether a wiki path has the form that `upload` gives to attachments.
pub(crate) fn is_path(path: &str) -> bool {
    path.strip_prefix("uploads/")
        .and_then(|s| s.split_once('/'))
        .is_some_and(|(dir, name)| {
            dir.len() == 32
                && dir.bytes().all(|b| b.is_ascii_hexdigit())
                && filename(name).ok().as_deref() == Some(name)
        })
}

pub(crate) async fn download(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    path: &str,
) -> WebResult<Response> {
    let (_, repo) = readable_repository(app, headers, project).await?;
    if !is_path(path) {
        return Err(missing());
    }
    access(
        &mut *app.db.acquire().await.map_err(internal)?,
        repo.id,
        &repo.actor,
    )
    .await?;
    let head = storage::head(&app.db, repo.id).await?.ok_or_else(missing)?;
    let bytes = repo
        .read(
            &["cat-file", "blob", &format!("{head}:{path}")],
            LIMIT as u64,
        )
        .await?;
    let kind = media_type(&bytes);
    let disposition = if kind.starts_with("image/") {
        "inline"
    } else {
        "attachment"
    };
    Ok((
        [
            (header::CONTENT_TYPE, kind),
            (header::CONTENT_DISPOSITION, disposition),
            (header::CACHE_CONTROL, "private, no-store"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            (
                header::CONTENT_SECURITY_POLICY,
                "default-src 'none'; sandbox",
            ),
        ],
        bytes,
    )
        .into_response())
}

pub(in crate::v4) fn media_type(bytes: &[u8]) -> &'static str {
    if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        "image/png"
    } else if bytes.starts_with(&[255, 216, 255]) {
        "image/jpeg"
    } else if bytes.starts_with(b"GIF87a") || bytes.starts_with(b"GIF89a") {
        "image/gif"
    } else if bytes.starts_with(b"RIFF") && bytes.get(8..12) == Some(b"WEBP") {
        "image/webp"
    } else {
        "application/octet-stream"
    }
}
