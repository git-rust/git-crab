mod codec;
use super::{
    Project, bad_request, query_token, readable_repository, readable_repository_for_route,
    releases, tree, web_repository,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
    projects::{clean_command, git},
    repository::{Repo, clean_path},
};
use axum::{
    Router,
    body::{Body, Bytes},
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Method, StatusCode, header},
    middleware::from_fn,
    response::Response,
    routing::get,
};
pub(crate) use codec::run as run_codec;
use futures_util::StreamExt;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{io, process::Stdio, time::Duration};
use tokio::time::{Instant, timeout_at};
use tokio_util::io::ReaderStream;

pub(super) const FORMATS: [&str; 4] = ["zip", "tar.gz", "tar.bz2", "tar"];
#[derive(Clone, Copy, PartialEq)]
enum Format {
    Tar,
    Gzip,
    Bzip2,
    Zip,
}
impl Format {
    fn parse(ext: &str) -> Option<Self> {
        match ext {
            "tar" => Some(Self::Tar),
            "" | "gz" | "tgz" | "tar.gz" => Some(Self::Gzip),
            "bz2" | "tbz" | "tb2" | "tbz2" | "tar.bz2" => Some(Self::Bzip2),
            "zip" => Some(Self::Zip),
            _ => None,
        }
    }
    fn ext(self) -> &'static str {
        match self {
            Self::Tar => "tar",
            Self::Gzip => "tar.gz",
            Self::Bzip2 => "tar.bz2",
            Self::Zip => "zip",
        }
    }
    fn media(self) -> &'static str {
        match self {
            Self::Zip => "application/zip",
            Self::Tar | Self::Gzip | Self::Bzip2 => "application/octet-stream",
        }
    }
}
pub(super) fn routes() -> Router<App> {
    let root = "/projects/{id}/repository/archive";
    let mut routes = Router::new().route(root, get(download));
    for ext in [
        "tar", "tar.gz", "gz", "tgz", "tar.bz2", "bz2", "tb2", "tbz", "tbz2", "zip",
    ] {
        routes = routes.route(&format!("{root}.{ext}"), get(download));
    }
    routes
}
pub(crate) fn release_routes() -> Router<App> {
    Router::new()
        .route(
            "/{owner}/{project}/-/archive/{*reference}",
            get(release_download),
        )
        .layer(from_fn(query_token::extract))
}

pub(super) fn short_reference(reference: &str) -> &str {
    reference
        .strip_prefix("refs/heads/")
        .or_else(|| reference.strip_prefix("refs/tags/"))
        .unwrap_or(reference)
}

fn prefix(project: &str, reference: &str, commit: Option<&str>, path: &str) -> String {
    let mut name = format!("{project}-{}", short_reference(reference).replace('/', "-"));
    if let Some(commit) = commit {
        name.push('-');
        name.push_str(commit);
    }
    if !path.is_empty() {
        name.push('-');
        name.push_str(&path.replace('/', "-"));
    }
    name
}

async fn historical_filename(
    app: &App,
    project: &Project,
    stem: &str,
    reference: &str,
    commit: &str,
    path: &str,
) -> WebResult<bool> {
    let valid_suffixes = [
        prefix("", reference, None, ""),
        prefix("", reference, Some(commit), ""),
        prefix("", reference, None, path),
        prefix("", reference, Some(commit), path),
    ];
    let names = valid_suffixes
        .iter()
        .filter_map(|suffix| stem.strip_suffix(suffix))
        .filter(|name| crate::access::valid_name(name))
        .map(str::to_owned)
        .collect::<Vec<_>>();
    if names.is_empty() {
        return Ok(false);
    }
    sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM project_redirects
        WHERE project_id=$1 AND split_part(full_path,'/',-1)=ANY($2))",
    )
    .bind(project.id)
    .bind(names)
    .fetch_one(&app.db)
    .await
    .map_err(internal)
}

fn qualified(reference: Option<&str>, kind: Option<&str>) -> WebResult<Option<String>> {
    match (kind, reference) {
        (None, reference) => Ok(reference.map(String::from)),
        (Some(kind @ ("heads" | "tags")), Some(name)) if !name.starts_with("refs/") => {
            Ok(Some(format!("refs/{kind}/{name}")))
        }
        _ => Err(bad_request(
            "ref_type requires heads or tags and a short reference name",
        )),
    }
}

async fn resolve(repo: &Repo, reference: Option<&str>) -> WebResult<String> {
    match (tree::resolve(repo, reference).await, reference) {
        (Err(crate::access::WebError(StatusCode::NOT_FOUND, _)), Some(name)) if name.len() < 40 => {
            web_repository::resolve_commit_prefix(repo, name).await
        }
        (result, _) => result,
    }
}

pub(super) fn release_url(app: &App, path: &str, tag: &str, format: &str) -> WebResult<url::Url> {
    let (_, name) = path.rsplit_once('/').ok_or_else(missing)?;
    let filename = format!("{name}-{}.{format}", tag.replace('/', "-"));
    let mut url = app.origin.clone();
    url.path_segments_mut()
        .map_err(|_| internal("invalid origin"))?
        .clear()
        .extend(path.split('/'))
        .extend(["-", "archive"])
        .extend(tag.split('/'))
        .push(&filename);
    Ok(url)
}

async fn release_download(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, reference)): Path<(String, String, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    Query(q): Query<ArchiveQuery>,
) -> WebResult<Response> {
    let (reference, filename) = reference.rsplit_once('/').ok_or_else(missing)?;
    if reference.is_empty() || reference.len() > 1024 || reference.chars().any(char::is_control) {
        return Err(missing());
    }
    let project_path = format!("{owner}/{name}");
    let (project, repo) =
        match readable_repository_for_route(&app, &headers, &project_path, false).await {
            Ok(repository) => repository,
            Err(error) => return releases::web_assets::release_error(&app, &headers, &uri, error),
        };
    let suffix = FORMATS
        .into_iter()
        .find(|suffix| filename.ends_with(&format!(".{suffix}")))
        .ok_or_else(missing)?;
    let stem = &filename[..filename.len() - suffix.len() - 1];
    let format = Format::parse(suffix).ok_or_else(missing)?;
    let selected = qualified(Some(reference), q.ref_type.as_deref())?;
    // A branch selection is independent even if a release carries the same tag name.
    let pinned: Option<String> = if selected
        .as_deref()
        .is_some_and(|name| name.starts_with("refs/heads/"))
    {
        None
    } else {
        sqlx::query_scalar(
            "SELECT commit_sha FROM project_releases WHERE project_id=$1 AND tag_name=$2",
        )
        .bind(project.id)
        .bind(short_reference(reference))
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
    };
    let immutable_release = pinned.is_some();
    let repo = if immutable_release {
        // Release source URLs retain release permissions and the immutable recorded commit.
        drop(repo);
        match releases::web_assets::release_repository(&app, &headers, &project_path).await {
            Ok((_, repo)) => repo,
            Err(error) => return releases::web_assets::release_error(&app, &headers, &uri, error),
        }
    } else {
        repo
    };
    let commit = match pinned {
        Some(sha) => sha,
        None => resolve(&repo, selected.as_deref()).await?,
    };
    let path = if immutable_release {
        String::new()
    } else {
        q.path
    };
    clean_path(&path)?;
    let short = prefix(&project.name, reference, None, "");
    let full = prefix(&project.name, reference, Some(&commit), "");
    let short_path = prefix(&project.name, reference, None, &path);
    let full_path = prefix(&project.name, reference, Some(&commit), &path);
    let archive_name = if stem == short || stem == short_path {
        short_path
    } else if stem == full || stem == full_path {
        full_path
    } else if historical_filename(&app, &project, stem, reference, &commit, &path).await? {
        // A project redirect preserves the old requested filename. As with CE,
        // the archive metadata itself uses the current project slug.
        if short_reference(reference) == commit {
            short_path
        } else {
            full_path
        }
    } else {
        return Err(missing());
    };
    verify_path(&repo, &commit, &path).await?;
    respond(
        &app,
        repo,
        ArchiveContent {
            commit,
            prefix: archive_name,
            format,
            path,
            include_lfs_blobs: immutable_release || q.include_lfs_blobs,
            excludes: Vec::new(),
            web: true,
        },
        headers,
        method,
    )
    .await
}

fn default_lfs() -> bool {
    true
}
#[derive(Deserialize)]
struct ArchiveQuery {
    sha: Option<String>,
    ref_type: Option<String>,
    #[serde(default)]
    path: String,
    #[serde(default = "default_lfs", deserialize_with = "super::boolean")]
    include_lfs_blobs: bool,
}
struct ArchiveContent {
    commit: String,
    prefix: String,
    format: Format,
    path: String,
    include_lfs_blobs: bool,
    excludes: Vec<String>,
    web: bool,
}

// Validate both live and pinned release inputs before constructing argv.
// Disallow revision syntax and always prefix literal pathspecs after "--".
fn archive_args(
    commit: &str,
    prefix: &str,
    path: &str,
    excludes: &[String],
) -> WebResult<Vec<String>> {
    if commit.len() != 40 || !commit.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(missing());
    }
    if prefix.is_empty() || prefix.contains(['/', '\0']) || matches!(prefix, "." | "..") {
        return Err(bad_request("Invalid archive prefix"));
    }
    let mut args = vec![
        "archive".into(),
        "--format=tar".into(),
        format!("--prefix={prefix}/"),
        commit.into(),
        "--".into(),
    ];
    if !path.is_empty() {
        clean_path(path)?;
        args.push(format!(":(top,literal){path}"));
    }
    for name in excludes {
        clean_path(name)?;
        if name.is_empty() {
            return Err(bad_request("Excluded path cannot be empty"));
        }
        args.push(format!(":(top,exclude,literal){name}"));
    }
    Ok(args)
}

async fn verify_path(repo: &Repo, commit: &str, path: &str) -> WebResult<()> {
    if !path.is_empty() {
        // A submodule is a tree entry whose commit lives in a different repository.
        let entry = repo
            .read(
                &[
                    "--literal-pathspecs",
                    "ls-tree",
                    "--name-only",
                    "-z",
                    commit,
                    "--",
                    path,
                ],
                8192,
            )
            .await?;
        if entry.strip_suffix(&[0]) != Some(path.as_bytes()) {
            return Err(missing());
        }
    }
    Ok(())
}
async fn download(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    Query(q): Query<ArchiveQuery>,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let suffix = uri
        .path()
        .rsplit('/')
        .next()
        .and_then(|s| s.strip_prefix("archive"))
        .unwrap_or("")
        .trim_start_matches('.');
    let format = Format::parse(suffix).ok_or_else(missing)?;
    let reference = qualified(
        q.sha.as_deref().filter(|name| !name.is_empty()),
        q.ref_type.as_deref(),
    )?;
    let commit = resolve(&repo, reference.as_deref()).await?;
    clean_path(&q.path)?;
    verify_path(&repo, &commit, &q.path).await?;
    let mut excludes = Vec::new();
    for (key, val) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        if key == "exclude_paths[]" {
            excludes.push(val.into_owned());
        } else if key == "exclude_paths" {
            excludes.extend(val.split(',').filter(|p| !p.is_empty()).map(String::from));
        }
    }
    if excludes.len() > 128 {
        return Err(bad_request("At most 128 excluded paths are supported"));
    }
    let prefix = prefix(
        &project.name,
        reference.as_deref().unwrap_or(&project.default_branch),
        Some(&commit),
        &q.path,
    );
    respond(
        &app,
        repo,
        ArchiveContent {
            commit,
            prefix,
            format,
            path: q.path,
            include_lfs_blobs: q.include_lfs_blobs,
            excludes,
            web: false,
        },
        headers,
        method,
    )
    .await
}

async fn respond(
    app: &App,
    repo: Repo,
    archive: ArchiveContent,
    headers: HeaderMap,
    method: Method,
) -> WebResult<Response> {
    let ArchiveContent {
        commit,
        prefix,
        format,
        path,
        include_lfs_blobs,
        excludes,
        web,
    } = archive;
    let args = archive_args(&commit, &prefix, &path, &excludes)?;
    let include_lfs_blobs = include_lfs_blobs && crate::lfs::enabled(app, repo.id).await?;
    let filename = format!("{prefix}.{}", format.ext());
    let mut digest = Sha256::new();
    if web {
        digest.update(commit.as_bytes());
        digest.update([0]);
    }
    for v in std::iter::once(filename.as_str())
        .chain([
            &path[..],
            if include_lfs_blobs { "lfs" } else { "pointers" },
        ])
        .chain(excludes.iter().map(String::as_str))
    {
        digest.update(v.as_bytes());
        digest.update([0]);
    }
    let etag = format!("W/\"{:x}\"", digest.finalize());
    let token = etag.trim_start_matches("W/");
    let matched = headers
        .get_all(header::IF_NONE_MATCH)
        .iter()
        .filter_map(|h| h.to_str().ok())
        .flat_map(|h| h.split(','))
        .map(str::trim)
        .any(|v| v == "*" || v.trim_start_matches("W/") == token);
    let mut builder = Response::builder().header(header::ETAG, &etag);
    if web {
        builder = builder.header(header::CACHE_CONTROL, "private, no-cache");
    }
    if matched {
        return builder
            .status(StatusCode::NOT_MODIFIED)
            .body(Body::empty())
            .map_err(internal);
    }
    let safe: String = filename
        .chars()
        .map(|ch| {
            if ch.is_ascii() && !ch.is_ascii_control() {
                ch
            } else {
                '_'
            }
        })
        .collect();
    let quoted = safe.replace('\\', "\\\\").replace('"', "\\\"");
    let mut disposition = format!("attachment; filename=\"{quoted}\"");
    if method == Method::HEAD || safe != filename {
        let encoded: String = url::form_urlencoded::byte_serialize(filename.as_bytes()).collect();
        let encoded = encoded.replace('+', "%20");
        disposition.push_str(&format!("; filename*=UTF-8''{encoded}"));
    }
    builder = builder
        .header(header::CONTENT_TYPE, format.media())
        .header(header::CONTENT_DISPOSITION, disposition)
        .header("x-commit-id", &commit);
    if method == Method::HEAD {
        return builder.body(Body::empty()).map_err(internal);
    }
    // Git applies committed export-ignore/export-subst and emits filenames as raw bytes.
    let mut cmd = git();
    cmd.arg("--git-dir").arg(&repo.path).args(args);
    let mut source = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(internal)?;
    let input: Stdio = source
        .stdout
        .take()
        .ok_or_else(|| internal("missing Git archive output"))?
        .try_into()
        .map_err(internal)?;
    #[cfg(target_os = "linux")]
    let executable = "/proc/self/exe";
    #[cfg(not(target_os = "linux"))]
    let executable = std::env::current_exe().map_err(internal)?;
    let mut codec = clean_command(executable)
        .arg("internal-archive")
        .arg(format.ext())
        .arg(if include_lfs_blobs {
            "objects"
        } else {
            "pointers"
        })
        .arg(&repo.path)
        .arg(&commit)
        .stdin(input)
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .map_err(internal)?;
    let output = codec
        .stdout
        .take()
        .ok_or_else(|| internal("missing archive codec output"))?;
    let stream = async_stream::try_stream! {
        let _repository_permit=repo;
        let deadline=Instant::now()+Duration::from_secs(900);
        let mut chunks=ReaderStream::with_capacity(output,65536);
        // Keep the final bytes until both producers succeed. A failed export cannot acquire a valid footer.
        let mut tail=None;
        while let Some(chunk)=timeout_at(deadline,chunks.next()).await.map_err(io::Error::other)? {
            if let Some(previous)=tail.replace(chunk?){yield previous;}
        }
        let statuses=timeout_at(deadline,async{tokio::try_join!(source.wait(),codec.wait())}).await.map_err(io::Error::other)??;
        if !statuses.0.success()||!statuses.1.success(){Err(io::Error::other("Repository archive generation failed"))?;}
        if let Some(last)=tail{yield last;}
    };
    fn body(s: impl futures_util::Stream<Item = io::Result<Bytes>> + Send + 'static) -> Body {
        Body::from_stream(s)
    }
    builder.body(body(stream)).map_err(internal)
}

#[cfg(test)]
mod tests {
    use super::archive_args;

    #[test]
    fn requires_a_commit_and_separates_literal_archive_paths() {
        let commit = "a".repeat(40);
        let args = archive_args(&commit, "project", "-a", &["*.md".into()]).unwrap();
        assert_eq!(
            &args[4..],
            ["--", ":(top,literal)-a", ":(top,exclude,literal)*.md"]
        );
        assert!(archive_args("HEAD", "project", "", &[]).is_err());
        assert!(archive_args(&commit, "../project", "", &[]).is_err());
        assert!(archive_args(&commit, "project", "", &["../a".into()]).is_err());
    }
}
