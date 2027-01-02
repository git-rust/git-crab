pub(crate) mod audit;
pub(crate) mod grants;
pub(crate) mod import;
pub(crate) mod locks;
pub(crate) mod pointers;
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing, valid_name},
    repository::Repo,
};
use axum::{
    Json, Router,
    body::{Body, to_bytes},
    extract::{DefaultBodyLimit, Path, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post, put},
};
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    io,
    path::{Path as FsPath, PathBuf},
    time::Duration,
};
use tokio::{
    fs,
    io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt},
};
use tokio_util::io::ReaderStream;

const MEDIA: &str = "application/vnd.git-lfs+json";
const MAX_SIZE: u64 = 1024 * 1024 * 1024;
const MAX_BATCH: usize = 100;
const STAGING: &str = ".forge-lfs-incoming";

pub fn routes() -> Router<App> {
    Router::new()
        .route("/objects/batch", post(batch))
        .route("/objects/{oid}", get(download))
        .route("/objects/{oid}/{size}", put(upload))
        .route("/objects/{oid}/verify", post(verify))
        .route("/locks", get(locks::list).post(locks::create))
        .route("/locks/verify", post(locks::verify))
        .route("/locks/{id}/unlock", post(locks::unlock))
        .layer(DefaultBodyLimit::max(128 * 1024))
        .layer(axum::middleware::map_response(response_headers))
}

async fn response_headers(mut response: Response) -> Response {
    let status = response.status();
    if (status.is_client_error() || status.is_server_error())
        && response
            .headers()
            .get(header::CONTENT_TYPE)
            .is_none_or(|value| value != MEDIA)
    {
        let headers = response.headers().clone();
        let body = to_bytes(response.into_body(), 4096)
            .await
            .unwrap_or_default();
        response = (status, [(header::CONTENT_TYPE,MEDIA)], Json(json!({
            "message": if body.is_empty() { status.canonical_reason().unwrap_or("Request failed") } else { std::str::from_utf8(&body).unwrap_or("Request failed") }
        }))).into_response();
        for key in [header::WWW_AUTHENTICATE, header::CONTENT_RANGE] {
            if let Some(value) = headers.get(&key) {
                response.headers_mut().insert(key, value.clone());
            }
        }
    }
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("private, no-store"),
    );
    response
}

fn invalid(message: &'static str) -> WebError {
    WebError(StatusCode::UNPROCESSABLE_ENTITY, message)
}

fn bearer(headers: &HeaderMap) -> Option<&str> {
    let (scheme, token) = headers
        .get(header::AUTHORIZATION)?
        .to_str()
        .ok()?
        .split_once(' ')?;
    scheme.eq_ignore_ascii_case("bearer").then_some(token)
}

async fn authorized(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    repo: &str,
    permission: Permission,
) -> WebResult<(String, uuid::Uuid, Permission)> {
    let project = repo
        .strip_suffix(".git")
        .filter(|p| valid_name(p))
        .ok_or_else(missing)?;
    if !crate::namespaces::valid_path(owner) {
        return Err(missing());
    }
    let (actor, scope) = if let Some(token) = bearer(headers) {
        let grant = app
            .lfs_signer
            .verify(token, permission == Permission::Write)?;
        let actor: String =
            sqlx::query_scalar("SELECT username FROM authenticating_ssh_keys WHERE id=$1")
                .bind(grant.key)
                .fetch_optional(&app.db)
                .await
                .map_err(internal)?
                .ok_or(WebError(
                    StatusCode::UNAUTHORIZED,
                    "SSH key has been revoked",
                ))?;
        (actor, Some(grant.project))
    } else {
        (crate::access::identify(&app.db, headers).await?, None)
    };
    let (id, granted) =
        crate::access::authorize_repository(&app.db, &actor, owner, project, permission, true)
            .await?;
    if scope.is_some_and(|project| project != id) {
        return Err(missing());
    }
    crate::access::require_git_code(&app.db, id, &actor, permission).await?;
    Ok((actor, id, granted))
}

pub(crate) async fn enabled(app: &App, project: uuid::Uuid) -> WebResult<bool> {
    sqlx::query_scalar("SELECT forge_lfs_enabled($1)")
        .bind(project)
        .fetch_one(&app.db)
        .await
        .map_err(internal)
}

async fn access(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    repo: &str,
    permission: Permission,
) -> WebResult<Repo> {
    let (actor, id, granted) = authorized(app, headers, owner, repo, permission).await?;
    Repo::authorized(app, actor, id, granted)
}

async fn project_path(
    db: &sqlx::PgPool,
    storage: &FsPath,
    owner: &str,
    name: &str,
) -> anyhow::Result<PathBuf> {
    use anyhow::Context;
    let project: uuid::Uuid =
        sqlx::query_scalar("SELECT id FROM forge_projects WHERE owner=$1 AND name=$2 AND ready")
            .bind(owner)
            .bind(name)
            .fetch_optional(db)
            .await?
            .context("project not found")?;
    Ok(storage.join(format!("{project}.git")))
}

fn valid_oid(oid: &str) -> bool {
    oid.len() == 64
        && oid
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

fn object(repo: &Repo, oid: &str) -> WebResult<PathBuf> {
    if !valid_oid(oid) {
        return Err(invalid("Expected a lowercase SHA-256 object ID"));
    }
    Ok(object_path(&repo.path, oid))
}

pub(crate) fn object_path(root: &FsPath, oid: &str) -> PathBuf {
    root.join("forge-lfs").join(&oid[..2]).join(&oid[2..])
}

async fn size(path: &FsPath) -> WebResult<Option<u64>> {
    match fs::metadata(path).await {
        Ok(meta) if meta.is_file() => Ok(Some(meta.len())),
        Ok(_) => Err(internal("invalid LFS storage entry")),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(internal(err)),
    }
}

#[derive(Deserialize, Serialize)]
struct Object {
    oid: String,
    size: u64,
}
#[derive(Deserialize)]
struct Batch {
    operation: String,
    #[serde(default)]
    transfers: Vec<String>,
    hash_algo: Option<String>,
    objects: Vec<Object>,
}

async fn batch(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    Json(input): Json<Batch>,
) -> WebResult<Response> {
    let upload = match input.operation.as_str() {
        "upload" => true,
        "download" => false,
        _ => return Err(invalid("Unknown batch operation")),
    };
    let permission = if upload {
        Permission::Write
    } else {
        Permission::Read
    };
    let repo = access(&app, &headers, &owner, &project, permission).await?;
    if input
        .hash_algo
        .as_deref()
        .is_some_and(|algo| algo != "sha256")
        || (!input.transfers.is_empty() && !input.transfers.iter().any(|t| t == "basic"))
    {
        return Err(WebError(
            StatusCode::NOT_ACCEPTABLE,
            "Only basic SHA-256 transfer is supported",
        ));
    }
    if input.objects.len() > MAX_BATCH {
        return Err(WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "A batch supports up to 100 objects",
        ));
    }
    let mut results = Vec::new();
    for item in input.objects {
        let mut row = json!({"oid":item.oid,"size":item.size});
        if !valid_oid(&item.oid) || item.size > MAX_SIZE {
            row["error"] =
                json!({"code":422,"message":"Invalid object ID or object exceeds 1 GiB"});
        } else {
            let stored = size(&object(&repo, &item.oid)?).await?;
            let url = format!(
                "{}{owner}/{project}/info/lfs/objects/{}",
                app.origin, item.oid
            );
            match (stored, upload) {
                (Some(actual), _) if actual != item.size => {
                    row["error"] = json!({"code":422,"message":"Size does not match stored object"})
                }
                (Some(_), false) => row["actions"] = json!({"download":{"href":url}}),
                (None, true) => {
                    row["actions"] = json!({"upload":{"href":format!("{url}/{}",item.size)},
                    "verify":{"href":format!("{url}/verify")}})
                }
                (None, false) => row["error"] = json!({"code":404,"message":"Object not found"}),
                (Some(_), true) => {}
            }
        }
        if let Some(token) = bearer(&headers)
            && let Some(actions) = row
                .get_mut("actions")
                .and_then(|value| value.as_object_mut())
        {
            for action in actions.values_mut() {
                action["header"] = json!({"Authorization":format!("Bearer {token}")});
            }
            row["authenticated"] = json!(true);
        }
        results.push(row);
    }
    Ok((
        [(header::CONTENT_TYPE, MEDIA)],
        Json(json!({"transfer":"basic","hash_algo":"sha256","objects":results})),
    )
        .into_response())
}

// This reserved staging area sits outside all bare repositories, so interrupted
// transfers never enter a backup. Serve holds the exclusive storage-root lock.
pub fn clean_staging(root: &FsPath) -> anyhow::Result<()> {
    let stage = root.join(STAGING);
    std::fs::create_dir_all(&stage)?;
    for entry in std::fs::read_dir(stage)? {
        let entry = entry?;
        if entry.file_type()?.is_file()
            && entry.file_name().to_string_lossy().starts_with("upload-")
        {
            std::fs::remove_file(entry.path())?;
        }
    }
    Ok(())
}

async fn upload(
    State(app): State<App>,
    Path((owner, project, oid, expected)): Path<(String, String, String, u64)>,
    req: Request,
) -> WebResult<StatusCode> {
    let repo = access(&app, req.headers(), &owner, &project, Permission::Write).await?;
    let path = object(&repo, &oid)?;
    if expected > MAX_SIZE {
        return Err(WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Object exceeds 1 GiB",
        ));
    }
    if let Some(declared) = req.headers().get(header::CONTENT_LENGTH)
        && declared.to_str().ok().and_then(|v| v.parse::<u64>().ok()) != Some(expected)
    {
        return Err(invalid("Content-Length differs from object size"));
    }
    let temp = tempfile::Builder::new()
        .prefix("upload-")
        .tempfile_in(app.repos.join(STAGING))
        .map_err(internal)?;
    let mut file = fs::File::from_std(temp.reopen().map_err(internal)?);
    let headers = req.headers().clone();
    let mut stream = req.into_body().into_data_stream();
    let mut hash = Sha256::new();
    let mut received = 0u64;
    let copy = async {
        while let Some(frame) = stream.next().await {
            let bytes =
                frame.map_err(|_| WebError(StatusCode::BAD_REQUEST, "Interrupted object body"))?;
            received += bytes.len() as u64;
            if received > expected {
                return Err(invalid("Object exceeds declared size"));
            }
            file.write_all(&bytes).await.map_err(internal)?;
            hash.update(&bytes);
        }
        if received != expected {
            return Err(invalid("Object size or SHA-256 mismatch"));
        }
        if format!("{:x}", hash.finalize()) != oid {
            return Err(WebError(StatusCode::BAD_REQUEST, "SHA256 or size mismatch"));
        }
        file.flush().await.map_err(internal)?;
        file.sync_all().await.map_err(internal)?;
        Ok(())
    };
    tokio::time::timeout(Duration::from_secs(900), copy)
        .await
        .map_err(|_| WebError(StatusCode::REQUEST_TIMEOUT, "Upload timed out"))??;
    drop(file);
    // Recheck memberships and credentials after receiving a long-running upload.
    let (_, current, _) = authorized(&app, &headers, &owner, &project, Permission::Write).await?;
    if current != repo.id {
        return Err(missing());
    }
    persist_object(&repo, temp, path, expected).await?;
    Ok(StatusCode::OK)
}

pub(crate) async fn store_file_content(
    app: &App,
    repo: &Repo,
    content: &[u8],
) -> WebResult<Vec<u8>> {
    let oid = format!("{:x}", Sha256::digest(content));
    let expected = content.len() as u64;
    let path = object(repo, &oid)?;
    let temp = tempfile::Builder::new()
        .prefix("upload-")
        .tempfile_in(app.repos.join(STAGING))
        .map_err(internal)?;
    let mut file = fs::File::from_std(temp.reopen().map_err(internal)?);
    file.write_all(content).await.map_err(internal)?;
    file.flush().await.map_err(internal)?;
    file.sync_all().await.map_err(internal)?;
    drop(file);
    persist_object(repo, temp, path, expected).await?;
    Ok(
        format!("version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {expected}\n")
            .into_bytes(),
    )
}

async fn persist_object(
    repo: &Repo,
    temp: tempfile::NamedTempFile,
    path: PathBuf,
    expected: u64,
) -> WebResult<()> {
    let root = repo.path.clone();
    tokio::task::spawn_blocking(move || -> io::Result<()> {
        let lock = std::fs::File::open(&root)?;
        lock.lock_shared()?;
        let shard = path.parent().expect("constructed object path");
        std::fs::create_dir_all(shard)?;
        match temp.persist_noclobber(&path) {
            Ok(_) => {}
            Err(err)
                if err.error.kind() == io::ErrorKind::AlreadyExists
                    && std::fs::metadata(&path)?.len() == expected => {}
            Err(err) => return Err(err.error),
        }
        for dir in [shard, shard.parent().expect("object store path"), &root] {
            std::fs::File::open(dir)?.sync_all()?;
        }
        Ok(())
    })
    .await
    .map_err(internal)?
    .map_err(internal)?;
    Ok(())
}

async fn verify(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, oid)): Path<(String, String, String)>,
    Json(item): Json<Object>,
) -> WebResult<Response> {
    let repo = access(&app, &headers, &owner, &project, Permission::Write).await?;
    let path = object(&repo, &oid)?;
    if oid != item.oid || size(&path).await?.ok_or_else(missing)? != item.size {
        return Err(invalid("Object verification failed"));
    }
    Ok(([(header::CONTENT_TYPE, MEDIA)], Json(json!({}))).into_response())
}

fn range(value: &str, length: u64) -> Option<(u64, u64)> {
    let (start, end) = value.strip_prefix("bytes=")?.split_once('-')?;
    let number = |s: &str| {
        s.bytes()
            .all(|c| c.is_ascii_digit())
            .then(|| s.parse::<u64>().ok())
            .flatten()
    };
    if length == 0 {
        return None;
    }
    if start.is_empty() {
        let n = number(end)?;
        return (n > 0).then_some((length.saturating_sub(n), length - 1));
    }
    let start = number(start)?;
    let end = if end.is_empty() {
        length - 1
    } else {
        number(end)?.min(length - 1)
    };
    (start <= end).then_some((start, end))
}

async fn download(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, oid)): Path<(String, String, String)>,
) -> WebResult<Response> {
    let repo = access(&app, &headers, &owner, &project, Permission::Read).await?;
    download_object(repo, &headers, &oid, None).await
}
pub(crate) async fn download_object(
    repo: Repo,
    headers: &HeaderMap,
    oid: &str,
    expected: Option<u64>,
) -> WebResult<Response> {
    let path = object(&repo, oid)?;
    let mut file = fs::File::open(&path).await.map_err(|err| {
        if err.kind() == io::ErrorKind::NotFound {
            missing()
        } else {
            internal(err)
        }
    })?;
    let length = file.metadata().await.map_err(internal)?.len();
    if expected.is_some_and(|size| size != length) {
        return Err(internal("LFS object size mismatch"));
    }
    let etag = format!("\"{oid}\"");
    let wanted = headers.get(header::RANGE).filter(|_| {
        headers
            .get(header::IF_RANGE)
            .is_none_or(|v| v.as_bytes() == etag.as_bytes())
    });
    let mut builder = Response::builder()
        .header(header::ACCEPT_RANGES, "bytes")
        .header(header::ETAG, etag)
        .header(header::CONTENT_TYPE, "application/octet-stream");
    let count = if let Some(value) = wanted {
        let Some((start, end)) = value.to_str().ok().and_then(|s| range(s, length)) else {
            return Ok((
                StatusCode::RANGE_NOT_SATISFIABLE,
                [(header::CONTENT_RANGE, format!("bytes */{length}"))],
                "Invalid byte range",
            )
                .into_response());
        };
        builder = builder.status(StatusCode::PARTIAL_CONTENT).header(
            header::CONTENT_RANGE,
            format!("bytes {start}-{end}/{length}"),
        );
        file.seek(std::io::SeekFrom::Start(start))
            .await
            .map_err(internal)?;
        end - start + 1
    } else {
        length
    };
    let stream = async_stream::stream! {
        let _repo=repo;
        let mut bytes=ReaderStream::new(file.take(count));
        while let Some(chunk)=bytes.next().await { yield chunk; }
    };
    builder
        .header(header::CONTENT_LENGTH, count)
        .body(Body::from_stream(stream))
        .map_err(internal)
}
