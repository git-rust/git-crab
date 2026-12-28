use crate::{
    App,
    access::{
        Permission, WebError, WebResult, authorize, git_token, internal, missing, require_git_code,
        valid_name,
    },
};
use axum::{
    body::{Body, Bytes},
    extract::{Path, Query, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
};
use futures_util::StreamExt;
use serde::Deserialize;
use std::{io, process::Stdio, time::Duration};
use tokio::{
    fs::File,
    io::{AsyncBufReadExt, AsyncReadExt, AsyncSeekExt, AsyncWriteExt, BufReader},
    process::ChildStdout,
    time::{Instant, timeout_at},
};
use tokio_util::io::ReaderStream;

const IO_TIMEOUT: Duration = Duration::from_secs(300);

#[derive(Clone, Copy)]
enum Service {
    Upload,
    Receive,
}
impl Service {
    fn name(self) -> &'static str {
        match self {
            Self::Upload => "git-upload-pack",
            Self::Receive => "git-receive-pack",
        }
    }
    fn content_type(self) -> &'static str {
        match self {
            Self::Upload => "application/x-git-upload-pack-request",
            Self::Receive => "application/x-git-receive-pack-request",
        }
    }
}
#[derive(Deserialize)]
pub struct Discovery {
    service: Option<String>,
}

pub async fn deny_head() -> StatusCode {
    StatusCode::FORBIDDEN
}

fn advertised_service(q: Discovery) -> WebResult<Service> {
    match q.service.as_deref() {
        Some("git-upload-pack") => Ok(Service::Upload),
        Some("git-receive-pack") => Ok(Service::Receive),
        _ => Err(WebError(
            StatusCode::BAD_REQUEST,
            "Expected a Git smart HTTP service",
        )),
    }
}

pub async fn discover(
    State(app): State<App>,
    Path((owner, repo)): Path<(String, String)>,
    Query(q): Query<Discovery>,
    req: Request,
) -> WebResult<Response> {
    let service = advertised_service(q)?;
    if crate::namespaces::valid_path(&owner) && valid_name(&repo) {
        let location = format!("/{owner}/{repo}.git/info/refs?service={}", service.name());
        return Ok(Redirect::permanent(&location).into_response());
    }
    transfer(app, owner, repo, service, true, req, None).await
}

pub async fn upload(
    State(app): State<App>,
    Path((owner, repo)): Path<(String, String)>,
    req: Request,
) -> WebResult<Response> {
    transfer(app, owner, repo, Service::Upload, false, req, None).await
}
pub async fn receive(
    State(app): State<App>,
    Path((owner, repo)): Path<(String, String)>,
    req: Request,
) -> WebResult<Response> {
    transfer(app, owner, repo, Service::Receive, false, req, None).await
}

pub async fn discover_snippet(
    State(app): State<App>,
    Path((owner, project, repo)): Path<(String, String, String)>,
    Query(q): Query<Discovery>,
    req: Request,
) -> WebResult<Response> {
    let scope = format!("{owner}/{project}");
    transfer(
        app,
        owner,
        repo,
        advertised_service(q)?,
        true,
        req,
        Some(&scope),
    )
    .await
}

pub async fn upload_snippet(
    State(app): State<App>,
    Path((owner, project, repo)): Path<(String, String, String)>,
    req: Request,
) -> WebResult<Response> {
    let scope = format!("{owner}/{project}");
    transfer(app, owner, repo, Service::Upload, false, req, Some(&scope)).await
}

pub async fn receive_snippet(
    State(app): State<App>,
    Path((owner, project, repo)): Path<(String, String, String)>,
    req: Request,
) -> WebResult<Response> {
    let scope = format!("{owner}/{project}");
    transfer(app, owner, repo, Service::Receive, false, req, Some(&scope)).await
}

pub(crate) fn snippet_number(repo: &str) -> Option<i64> {
    let name = repo.strip_suffix(".git")?;
    if !name.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    name.parse::<i64>().ok().filter(|id| *id > 0)
}

async fn spool(body: Body, limit: u64) -> WebResult<(Stdio, u64, bool)> {
    let mut file = File::from_std(tempfile::tempfile().map_err(internal)?);
    let mut stream = body.into_data_stream();
    let mut total = 0;
    let mut prefix = Vec::new();
    while let Some(bytes) = stream.next().await {
        let bytes =
            bytes.map_err(|_| WebError(StatusCode::BAD_REQUEST, "Incomplete request body"))?;
        total += bytes.len() as u64;
        if total > limit {
            return Err(WebError(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Request is too large",
            ));
        }
        prefix.extend_from_slice(&bytes[..bytes.len().min(18 - prefix.len())]);
        file.write_all(&bytes).await.map_err(internal)?;
    }
    file.flush().await.map_err(internal)?;
    file.rewind().await.map_err(internal)?;
    // Distinguish a pack request from the protocol v2 ls-refs exchange.
    let fetch = prefix
        .get(4..)
        .is_some_and(|p| p.starts_with(b"command=fetch") || p.starts_with(b"want "));
    Ok((Stdio::from(file.into_std().await), total, fetch))
}

async fn read_headers(reader: &mut BufReader<ChildStdout>) -> io::Result<(StatusCode, HeaderMap)> {
    let mut headers = HeaderMap::new();
    let mut status = StatusCode::OK;
    let mut limited = reader.take(16 * 1024);
    loop {
        let mut line = String::new();
        if limited.read_line(&mut line).await? == 0 {
            return Err(io::Error::other("incomplete CGI headers"));
        }
        if line == "\r\n" || line == "\n" {
            break;
        }
        let (key, value) = line
            .trim_end()
            .split_once(':')
            .ok_or_else(|| io::Error::other("invalid CGI header"))?;
        let value = value.trim();
        if key.eq_ignore_ascii_case("Status") {
            status = value
                .split_whitespace()
                .next()
                .and_then(|s| StatusCode::from_bytes(s.as_bytes()).ok())
                .ok_or_else(|| io::Error::other("invalid CGI status"))?;
        } else if key.eq_ignore_ascii_case("Content-Type") {
            headers.insert(
                header::CONTENT_TYPE,
                HeaderValue::from_str(value).map_err(io::Error::other)?,
            );
        }
    }
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    Ok((status, headers))
}

async fn upload_actor(app: &App, headers: &HeaderMap) -> WebResult<String> {
    if headers.contains_key(header::AUTHORIZATION) {
        Ok(git_token(&app.db, headers, false).await?.0)
    } else {
        Ok(String::new())
    }
}

async fn transfer(
    app: App,
    owner: String,
    repo: String,
    service: Service,
    discovery: bool,
    req: Request,
    snippet_project: Option<&str>,
) -> WebResult<Response> {
    let base = repo.strip_suffix(".git").ok_or_else(missing)?;
    let (name, wiki) = base
        .strip_suffix(".wiki")
        .map_or((base, false), |name| (name, true));
    let snippet = if snippet_project.is_some() || owner == "snippets" {
        snippet_number(&repo)
    } else {
        None
    };
    if snippet.is_none() && (snippet_project.is_some() || !valid_name(name)) {
        return Err(missing());
    }
    if !crate::namespaces::valid_path(&owner) {
        return Err(missing());
    }
    let mut wiki_token = None;
    let mut wiki_stage = None;
    let mut snippet_guard = None;
    let mut snippet_token = None;
    let mut snippet_stage = None;
    let (id, user, mut command) = match (service, snippet) {
        (Service::Upload, Some(snippet)) => {
            let actor = upload_actor(&app, req.headers()).await?;
            let (id, guard) =
                crate::v4::snippets::git_read(&app, snippet, &actor, snippet_project).await?;
            snippet_guard = Some(guard);
            (id, actor, crate::projects::read_pack_git())
        }
        (Service::Receive, Some(snippet)) => {
            let (actor, digest) = git_token(&app.db, req.headers(), true).await?;
            let mut command = crate::v4::wiki::receive::pack_command();
            command.arg("-c").arg(format!(
                "receive.maxInputSize={}",
                app.max_git_request_bytes
            ));
            let (id, _) =
                crate::v4::snippets::receive::writable(&app, snippet, &actor, snippet_project)
                    .await?;
            if discovery {
                let (_, guard) =
                    crate::v4::snippets::git_read(&app, snippet, &actor, snippet_project).await?;
                snippet_guard = Some(guard);
            } else {
                snippet_token = Some((snippet, digest));
            }
            (id, actor, command)
        }
        (Service::Upload, None) if wiki => {
            let actor = upload_actor(&app, req.headers()).await?;
            let id =
                crate::access::readable_git_project(&app.db, &actor, &owner, name, true).await?;
            crate::v4::wiki::git_read(&app, id, &actor).await?;
            (id, actor, crate::projects::read_pack_git())
        }
        (Service::Upload, None) => {
            let mut command = crate::projects::read_pack_git();
            let (id, actor) = if let Some(project) =
                crate::access_deploy::repository(&app.db, req.headers(), &owner, name).await?
            {
                (project, String::new())
            } else if let Some((project, actor, receipt)) =
                crate::access::job_checkout(&app.db, req.headers(), &owner, name).await?
            {
                let reference = crate::ci::pipeline_reference(receipt);
                command
                    .arg("-c")
                    .arg(format!("uploadpack.hideRefs=!{reference}"));
                (project, actor)
            } else {
                let actor = upload_actor(&app, req.headers()).await?;
                let id = crate::access::readable_git_project(&app.db, &actor, &owner, name, false)
                    .await?;
                (id, actor)
            };
            (id, actor, command)
        }
        (Service::Receive, None) => {
            let (actor, digest) = git_token(&app.db, req.headers(), true).await?;
            let (id, granted) =
                match authorize(&app.db, &actor, &owner, name, Permission::Write).await {
                    Err(error) if !wiki && error.0 == StatusCode::NOT_FOUND => {
                        // A nonmember may already be able to clone this public repository.
                        // Refine only the denial. Never use readability to authorize a push.
                        let readable: bool = sqlx::query_scalar(
                            "SELECT EXISTS(SELECT 1 FROM forge_visible_projects($1)
                         WHERE id=forge_project_for_route($2,$3) AND visibility='public'
                         AND forge_repository_code_readable(id,$1))",
                        )
                        .bind(&actor)
                        .bind(&owner)
                        .bind(name)
                        .fetch_one(&app.db)
                        .await
                        .map_err(internal)?;
                        if readable {
                            return Err(WebError(
                                StatusCode::FORBIDDEN,
                                "You are not allowed to push code to this project.",
                            ));
                        }
                        return Err(error);
                    }
                    result => result?,
                };
            let mut command = if wiki {
                if discovery {
                    crate::v4::wiki::git_read(&app, id, &actor).await?;
                }
                wiki_token = Some((granted, digest));
                crate::v4::wiki::receive::pack_command()
            } else {
                require_git_code(&app.db, id, &actor, Permission::Write).await?;
                crate::projects::pack_git(
                    &app,
                    id,
                    !discovery,
                    &actor,
                    granted,
                    crate::push_access::Credential::Token(digest),
                )
                .map_err(internal)?
            };
            command.arg("-c").arg(format!(
                "receive.maxInputSize={}",
                app.max_git_request_bytes
            ));
            (id, actor, command)
        }
    };
    let permit = app.transfers.clone().try_acquire_owned().map_err(|_| {
        WebError(
            StatusCode::SERVICE_UNAVAILABLE,
            "All Git transfer slots are busy",
        )
    })?;
    let git_path = if wiki {
        format!("/{id}.git/forge-wiki.git")
    } else {
        format!("/{id}.git")
    };
    let (parts, body) = req.into_parts();
    command
        .arg("http-backend")
        .env("GIT_PROJECT_ROOT", &*app.repos)
        .env("GIT_HTTP_EXPORT_ALL", "1")
        .env("REMOTE_USER", &user)
        .env("REQUEST_METHOD", parts.method.as_str());
    if let Some(protocol) = parts
        .headers
        .get("git-protocol")
        .and_then(|v| v.to_str().ok())
        && matches!(protocol, "version=1" | "version=2")
    {
        command.env("HTTP_GIT_PROTOCOL", protocol);
    }
    let deadline = Instant::now() + IO_TIMEOUT;
    let mut count_fetch = false;
    if discovery {
        command
            .env("PATH_INFO", format!("{git_path}/info/refs"))
            .env("QUERY_STRING", format!("service={}", service.name()))
            .stdin(Stdio::null());
    } else {
        if parts
            .headers
            .get(header::CONTENT_TYPE)
            .and_then(|s| s.to_str().ok())
            != Some(service.content_type())
        {
            return Err(WebError(
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                "Invalid Git content type",
            ));
        }
        if let Some(encoding) = parts.headers.get(header::CONTENT_ENCODING) {
            match encoding.to_str().unwrap_or("") {
                "gzip" => {
                    command.env("HTTP_CONTENT_ENCODING", "gzip");
                }
                "identity" => {}
                _ => {
                    return Err(WebError(
                        StatusCode::UNSUPPORTED_MEDIA_TYPE,
                        "Unsupported content encoding",
                    ));
                }
            }
        }
        if parts
            .headers
            .get(header::CONTENT_LENGTH)
            .and_then(|s| s.to_str().ok()?.parse::<u64>().ok())
            .is_some_and(|n| n > app.max_git_request_bytes)
        {
            return Err(WebError(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Request is too large",
            ));
        }
        let (stdin, length, fetch) = timeout_at(deadline, spool(body, app.max_git_request_bytes))
            .await
            .map_err(|_| WebError(StatusCode::REQUEST_TIMEOUT, "Upload timed out"))??;
        count_fetch = fetch && matches!(service, Service::Upload) && !wiki && snippet.is_none();
        command
            .env("PATH_INFO", format!("{git_path}/{}", service.name()))
            .env("CONTENT_TYPE", service.content_type())
            .env("CONTENT_LENGTH", length.to_string())
            .stdin(stdin);
        if let Some((permission, digest)) = wiki_token {
            let stage = crate::v4::wiki::receive::Stage::new(&app, id, &user).await?;
            command
                .env("GIT_PROJECT_ROOT", stage.root())
                .env("PATH_INFO", "/wiki.git/git-receive-pack");
            wiki_stage = Some((stage, permission, digest));
        }
        if let Some((snippet, digest)) = snippet_token {
            let stage =
                crate::v4::snippets::receive::Stage::new(&app, snippet, &user, snippet_project)
                    .await?;
            command
                .env("GIT_PROJECT_ROOT", stage.root())
                .env("PATH_INFO", "/snippet.git/git-receive-pack");
            snippet_stage = Some((stage, digest));
        }
    }
    let mut child = command.stdout(Stdio::piped()).spawn().map_err(internal)?;
    let mut output = BufReader::new(
        child
            .stdout
            .take()
            .ok_or_else(|| internal("missing CGI stdout"))?,
    );
    let expired = || WebError(StatusCode::GATEWAY_TIMEOUT, "Git operation timed out");
    let (status, headers) = timeout_at(deadline, read_headers(&mut output))
        .await
        .map_err(|_| expired())?
        .map_err(internal)?;
    if wiki_stage.is_some() || snippet_stage.is_some() {
        let mut result = Vec::new();
        timeout_at(deadline, output.take(1048577).read_to_end(&mut result))
            .await
            .map_err(|_| expired())?
            .map_err(internal)?;
        if result.len() > 1048576 {
            return Err(internal("Oversized Git receive response"));
        }
        let exit = timeout_at(deadline, child.wait())
            .await
            .map_err(|_| expired())?
            .map_err(internal)?;
        if !exit.success() {
            return Err(internal("Staged Git receive failed"));
        }
        if status.is_success() {
            if let Some((stage, permission, digest)) = wiki_stage {
                stage
                    .finish(
                        &app,
                        permission,
                        crate::push_access::Credential::Token(digest),
                    )
                    .await?;
            }
            if let Some((stage, digest)) = snippet_stage {
                stage
                    .finish(&app, crate::push_access::Credential::Token(digest))
                    .await?;
            }
        }
        return Ok((status, headers, result).into_response());
    }
    let db = app.db.clone();
    let stream = async_stream::try_stream! {
        let _permit = permit;
        let _snippet_guard = snippet_guard;
        let mut chunks = ReaderStream::new(output);
        while let Some(chunk) = timeout_at(deadline, chunks.next()).await.map_err(io::Error::other)? {
            yield chunk?;
        }
        let exit = timeout_at(deadline, child.wait()).await.map_err(io::Error::other)??;
        if !exit.success() { Err(io::Error::other(format!("git http-backend exited with {exit}")))?; }
        if count_fetch && status.is_success() {
            // A statistics outage must not turn a completed fetch into a failed clone.
            let _=sqlx::query(
                "INSERT INTO project_daily_fetches(project_id,day,fetches)
                 VALUES($1,(now() AT TIME ZONE 'UTC')::date,1)
                 ON CONFLICT(project_id,day) DO UPDATE SET fetches=project_daily_fetches.fetches+1"
            ).bind(id).execute(&db).await;
        }
    };
    fn typed(s: impl futures_util::Stream<Item = io::Result<Bytes>> + Send + 'static) -> Body {
        Body::from_stream(s)
    }
    Ok((status, headers, typed(stream)).into_response())
}
