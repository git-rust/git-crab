use crate::{
    App,
    access::{Permission, WebError, WebResult, authorize, identify, internal, missing},
    projects::git,
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
};
use serde::{Deserialize, Serialize};
use std::{process::Stdio, sync::Arc, time::Duration};
use tokio::{io::AsyncReadExt, sync::OwnedSemaphorePermit, time::timeout};
use uuid::Uuid;

pub const LIST_LIMIT: u64 = 8 * 1024 * 1024;
const PREVIEW_LIMIT: u64 = 128 * 1024;
const HEAD_COMMIT: &str = "HEAD^{commit}";

pub struct Repo {
    pub id: Uuid,
    pub actor: String,
    pub project_url: Option<url::Url>,
    pub permission: Permission,
    pub path: std::path::PathBuf,
    staging: Option<std::path::PathBuf>,
    permit: Option<Arc<OwnedSemaphorePermit>>,
}

mod arguments;
use arguments::repository_args;

#[derive(Debug)]
struct HeadReadError(std::process::ExitStatus);

impl std::fmt::Display for HeadReadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Git could not resolve HEAD ({})", self.0)
    }
}

impl std::error::Error for HeadReadError {}

impl Repo {
    pub(crate) fn for_import(id: Uuid, path: std::path::PathBuf, owner: String) -> Self {
        Self {
            id,
            path,
            actor: owner,
            project_url: None,
            permission: Permission::Manage,
            staging: None,
            permit: None,
        }
    }

    /// Put temporary copies in `directory` instead of the shared staging area.
    pub(crate) fn staged_in(mut self, directory: Option<&std::path::Path>) -> Self {
        self.staging = directory.map(Into::into);
        self
    }

    pub(crate) fn staging(&self) -> WebResult<std::path::PathBuf> {
        if let Some(directory) = &self.staging {
            return Ok(directory.clone());
        }
        let root = self
            .path
            .parent()
            .ok_or_else(|| internal("missing repository root"))?;
        Ok(root.join(crate::v4::forks::STAGING))
    }

    async fn open(app: &App, headers: &HeaderMap, owner: &str, project: &str) -> WebResult<Self> {
        crate::v4::web_repository::open(app, headers, owner, project).await
    }

    pub async fn access(
        app: &App,
        headers: &HeaderMap,
        owner: &str,
        project: &str,
        permission: Permission,
    ) -> WebResult<Self> {
        let actor = identify(&app.db, headers).await?;
        let (id, permission) = authorize(&app.db, &actor, owner, project, permission).await?;
        let code_visible: bool = sqlx::query_scalar("SELECT forge_repository_code_readable($1,$2)")
            .bind(id)
            .bind(&actor)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
        if !code_visible {
            return Err(missing());
        }
        Self::authorized(app, actor, id, permission)
    }

    pub fn authorized(
        app: &App,
        actor: String,
        id: Uuid,
        permission: Permission,
    ) -> WebResult<Self> {
        Self::authorized_in_sequence(app, actor, id, permission, None)
    }

    // One request can visit many repositories serially. Share the slot only
    // when the caller never runs operations on these handles concurrently.
    pub(crate) fn authorized_in_sequence(
        app: &App,
        actor: String,
        id: Uuid,
        permission: Permission,
        previous: Option<&Self>,
    ) -> WebResult<Self> {
        if permission < Permission::Read {
            return Err(WebError(
                StatusCode::FORBIDDEN,
                "Insufficient repository permissions",
            ));
        }
        let permit =
            match previous.and_then(|repo| repo.permit.as_ref()) {
                Some(permit) => Arc::clone(permit),
                None => Arc::new(app.transfers.clone().try_acquire_owned().map_err(|_| {
                    WebError(StatusCode::SERVICE_UNAVAILABLE, "Repository is busy")
                })?),
            };
        Ok(Self {
            id,
            actor,
            project_url: None,
            permission,
            path: app.repos.join(format!("{id}.git")),
            staging: None,
            permit: Some(permit),
        })
    }

    pub async fn output(&self, args: &[&str], limit: u64) -> WebResult<Option<Vec<u8>>> {
        let (status, bytes) = self.run(git(), args, limit).await?;
        Ok(status.success().then_some(bytes))
    }
    pub async fn run(
        &self,
        command: tokio::process::Command,
        args: &[&str],
        limit: u64,
    ) -> WebResult<(std::process::ExitStatus, Vec<u8>)> {
        self.run_with_stdin(command, args, limit, Stdio::null())
            .await
    }

    pub async fn run_with_stdin(
        &self,
        command: tokio::process::Command,
        args: &[&str],
        limit: u64,
        stdin: Stdio,
    ) -> WebResult<(std::process::ExitStatus, Vec<u8>)> {
        Self::run_at(&self.path, command, args, limit, stdin).await
    }

    async fn run_at(
        path: &std::path::Path,
        mut command: tokio::process::Command,
        args: &[&str],
        limit: u64,
        stdin: Stdio,
    ) -> WebResult<(std::process::ExitStatus, Vec<u8>)> {
        let mut child = command
            .arg("--git-dir")
            .arg(path)
            .args(repository_args(args)?)
            .stdin(stdin)
            .stderr(Stdio::null())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(internal)?;
        let work = async {
            let mut output = Vec::new();
            child
                .stdout
                .take()
                .ok_or_else(|| internal("missing repository stdout"))?
                .take(limit + 1)
                .read_to_end(&mut output)
                .await
                .map_err(internal)?;
            if output.len() as u64 > limit {
                return Err(WebError(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "Repository response exceeds the preview limit",
                ));
            }
            let status = child.wait().await.map_err(internal)?;
            Ok((status, output))
        };
        timeout(Duration::from_secs(15), work)
            .await
            .map_err(|_| WebError(StatusCode::GATEWAY_TIMEOUT, "Repository read timed out"))?
    }

    /// A tag or a non-default branch counts. Internal refs do not.
    pub async fn has_visible_refs(&self) -> WebResult<bool> {
        Self::has_visible_refs_at(&self.path).await
    }

    /// The caller has already checked the private project, Guest role and enabled repository.
    /// No repository handle or ref data is returned to the caller.
    pub(crate) async fn guest_empty_repo(app: &App, id: Uuid) -> Option<bool> {
        let _slot = app.transfers.clone().try_acquire_owned().ok()?;
        let path = app.repos.join(format!("{id}.git"));
        Self::has_visible_refs_at(&path)
            .await
            .ok()
            .map(|visible| !visible)
    }

    async fn has_visible_refs_at(path: &std::path::Path) -> WebResult<bool> {
        let (status, marker) = Self::run_at(
            path,
            git(),
            &[
                "for-each-ref",
                "--count=1",
                "--format=1",
                "refs/heads/",
                "refs/tags/",
            ],
            2,
            Stdio::null(),
        )
        .await?;
        if !status.success() {
            return Err(missing());
        }
        match marker.as_slice() {
            b"" => Ok(false),
            b"1\n" => Ok(true),
            _ => Err(internal("invalid repository marker")),
        }
    }

    pub async fn read(&self, args: &[&str], limit: u64) -> WebResult<Vec<u8>> {
        self.output(args, limit).await?.ok_or_else(missing)
    }

    pub(crate) async fn blob_prefix(&self, id: &str, limit: u64) -> WebResult<Vec<u8>> {
        self.git_prefix(&["cat-file", "blob", id], limit, |_| false)
            .await
    }

    pub(crate) async fn git_prefix(
        &self,
        args: &[&str],
        limit: u64,
        mut enough: impl FnMut(&[u8]) -> bool,
    ) -> WebResult<Vec<u8>> {
        let mut child = git()
            .arg("--git-dir")
            .arg(&self.path)
            .args(repository_args(args)?)
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(internal)?;
        let work = async {
            let mut prefix = Vec::new();
            let mut stdout = child
                .stdout
                .take()
                .ok_or_else(|| internal("missing repository stdout"))?
                .take(limit);
            while (prefix.len() as u64) < limit {
                if stdout.read_buf(&mut prefix).await.map_err(internal)? == 0 {
                    return if child.wait().await.map_err(internal)?.success() {
                        Ok(prefix)
                    } else {
                        Err(missing())
                    };
                }
                if enough(&prefix) {
                    break;
                }
            }
            child.kill().await.map_err(internal)?;
            Ok(prefix)
        };
        timeout(Duration::from_secs(15), work)
            .await
            .map_err(|_| WebError(StatusCode::GATEWAY_TIMEOUT, "Repository read timed out"))?
    }

    // Resolve supported refs exactly, then use the immutable ID for the rest of this request.
    pub async fn commit(&self, requested: Option<&str>) -> WebResult<Option<String>> {
        let rev = match requested {
            None | Some("HEAD") => HEAD_COMMIT.to_owned(),
            Some(sha) if sha.len() == 40 && sha.bytes().all(|byte| byte.is_ascii_hexdigit()) => {
                format!("{sha}^{{commit}}")
            }
            Some(reference)
                if reference.len() <= 1024
                    && (reference.starts_with("refs/heads/")
                        || reference.starts_with("refs/tags/"))
                    && !reference.contains('\0') =>
            {
                let bytes = self
                    .read(&["show-ref", "--verify", "--hash", "--", reference], 128)
                    .await?;
                format!("{}^{{commit}}", String::from_utf8_lossy(&bytes).trim())
            }
            _ => {
                return Err(WebError(
                    StatusCode::BAD_REQUEST,
                    "Expected HEAD or a full branch or tag ref",
                ));
            }
        };
        let (status, commit) = self.resolve_commit(&rev).await?;
        if status.success() {
            return Ok(Some(commit));
        }
        if requested.is_some_and(|r| r != "HEAD") {
            return Err(missing());
        }
        if status.code() == Some(1) {
            return self.check_missing_head(status).await;
        }
        Err(internal(HeadReadError(status)))
    }

    async fn resolve_commit(&self, rev: &str) -> WebResult<(std::process::ExitStatus, String)> {
        let (status, commit) = self
            .run(
                git(),
                &["rev-parse", "--verify", "--quiet", "--end-of-options", rev],
                128,
            )
            .await?;
        Ok((status, String::from_utf8_lossy(&commit).trim().to_owned()))
    }

    async fn check_missing_head(
        &self,
        failure: std::process::ExitStatus,
    ) -> WebResult<Option<String>> {
        let Some(target) = self
            .output(&["symbolic-ref", "--quiet", "HEAD"], 4096)
            .await?
        else {
            return Err(internal(HeadReadError(failure)));
        };
        let branch = std::str::from_utf8(&target)
            .map_err(internal)?
            .trim_end_matches('\n');
        if !branch.starts_with("refs/heads/") {
            return Err(internal(HeadReadError(failure)));
        }
        // A branch can exist even when its commit object cannot be read.
        let (status, _) = self
            .run(git(), &["show-ref", "--exists", branch], 128)
            .await?;
        match status.code() {
            Some(2) => Ok(None),
            Some(0) => {
                // The first push may have published the branch since rev-parse.
                let (retry, commit) = self.resolve_commit(HEAD_COMMIT).await?;
                if retry.success() {
                    Ok(Some(commit))
                } else {
                    Err(internal(HeadReadError(retry)))
                }
            }
            _ => Err(internal(HeadReadError(status))),
        }
    }
}

#[derive(Deserialize, Default)]
pub struct Browse {
    #[serde(rename = "ref")]
    reference: Option<String>,
    #[serde(default)]
    path: String,
    limit: Option<u8>,
}

pub fn clean_path(path: &str) -> WebResult<()> {
    if path.len() > 4096
        || path.contains('\0')
        || (!path.is_empty() && path.split('/').any(|p| matches!(p, "" | "." | "..")))
    {
        return Err(WebError(StatusCode::BAD_REQUEST, "Invalid repository path"));
    }
    Ok(())
}

pub async fn references(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Vec<String>>> {
    let repo = Repo::open(&app, &headers, &owner, &name).await?;
    Ok(Json(reference_names(&repo).await?))
}

pub(crate) async fn reference_names(repo: &Repo) -> WebResult<Vec<String>> {
    let refs = repo
        .read(
            &[
                "for-each-ref",
                "--sort=refname",
                "--format=%(refname)",
                "refs/heads",
                "refs/tags",
            ],
            LIST_LIMIT,
        )
        .await?;
    Ok(refs
        .split(|b| *b == b'\n')
        .filter(|line| !line.is_empty())
        .filter_map(|line| std::str::from_utf8(line).ok().map(str::to_owned))
        .collect())
}

#[derive(Serialize)]
pub struct Entry {
    pub mode: String,
    pub kind: String,
    pub id: String,
    pub name: String,
    browseable: bool,
}

#[derive(Serialize)]
pub struct Tree {
    commit: Option<String>,
    entries: Vec<Entry>,
}

pub async fn tree(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Query(q): Query<Browse>,
) -> WebResult<Json<Tree>> {
    let repo = Repo::open(&app, &headers, &owner, &name).await?;
    clean_path(&q.path)?;
    let Some(commit) = repo.commit(q.reference.as_deref()).await? else {
        if !q.path.is_empty() {
            return Err(missing());
        }
        return Ok(Json(Tree {
            commit: None,
            entries: vec![],
        }));
    };
    let entries = tree_entries(&repo, &commit, &q.path, false).await?;
    Ok(Json(Tree {
        commit: Some(commit),
        entries,
    }))
}

pub async fn tree_entries(
    repo: &Repo,
    commit: &str,
    path: &str,
    recursive: bool,
) -> WebResult<Vec<Entry>> {
    clean_path(path)?;
    let object = format!("{commit}:{path}");
    let mut args = vec!["ls-tree", "-z"];
    if recursive {
        args.extend(["-r", "-t"]);
    }
    args.push(&object);
    let raw = repo.read(&args, LIST_LIMIT).await?;
    let mut entries = raw
        .split(|c| *c == 0)
        .filter(|record| !record.is_empty())
        .map(parse_tree_entry)
        .collect::<WebResult<Vec<_>>>()?;
    entries.sort_by(|a, b| (a.kind != "tree", &a.name).cmp(&(b.kind != "tree", &b.name)));
    Ok(entries)
}

/// Identify a single directory without producing the entire child listing.
pub(crate) async fn single_tree_directory(
    repo: &Repo,
    commit: &str,
    path: &str,
) -> WebResult<Option<String>> {
    clean_path(path)?;
    let object = format!("{commit}:{path}");
    // A name that can be appended to a browsable path fits within 4096 bytes.
    // Once any byte follows the first NUL record, this is a multi-entry tree.
    let prefix = repo
        .git_prefix(&["ls-tree", "-z", &object], 8 * 1024, |bytes| {
            bytes
                .iter()
                .position(|&byte| byte == 0)
                .is_some_and(|end| end + 1 < bytes.len())
        })
        .await?;
    if prefix.is_empty() {
        return Ok(None);
    }
    let Some(end) = prefix.iter().position(|&byte| byte == 0) else {
        return Err(WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Repository response exceeds the preview limit",
        ));
    };
    if end + 1 < prefix.len() {
        return Ok(None);
    }
    let entry = parse_tree_entry(&prefix[..end])?;
    Ok((entry.kind == "tree" && entry.browseable).then_some(entry.name))
}

fn parse_tree_entry(record: &[u8]) -> WebResult<Entry> {
    let sep = record
        .iter()
        .position(|b| *b == b'\t')
        .ok_or_else(|| internal("invalid ls-tree output"))?;
    let meta = std::str::from_utf8(&record[..sep]).map_err(internal)?;
    let mut parts = meta.split(' ');
    let (Some(mode), Some(kind), Some(id)) = (parts.next(), parts.next(), parts.next()) else {
        return Err(internal("invalid ls-tree fields"));
    };
    let label = &record[sep + 1..];
    Ok(Entry {
        mode: mode.into(),
        kind: kind.into(),
        id: id.into(),
        name: String::from_utf8_lossy(label).into_owned(),
        browseable: kind != "commit" && std::str::from_utf8(label).is_ok(),
    })
}

#[derive(Serialize)]
pub struct Preview {
    commit: String,
    size: u64,
    text: Option<String>,
}

pub async fn file(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Query(q): Query<Browse>,
) -> WebResult<Json<Preview>> {
    let repo = Repo::open(&app, &headers, &owner, &name).await?;
    clean_path(&q.path)?;
    let commit = repo
        .commit(q.reference.as_deref())
        .await?
        .ok_or_else(missing)?;
    let path = format!("{commit}:{}", q.path);
    // Pin the blob before sizing or reading it. Symlinks are ordinary blobs here.
    let id = repo
        .read(&["rev-parse", "--verify", "--end-of-options", &path], 128)
        .await?;
    let id = std::str::from_utf8(&id).map_err(internal)?.trim();
    if repo.read(&["cat-file", "-t", id], 64).await? != b"blob\n" {
        return Err(missing());
    }
    let size = repo.read(&["cat-file", "-s", id], 64).await?;
    let size: u64 = std::str::from_utf8(&size)
        .map_err(internal)?
        .trim()
        .parse()
        .map_err(internal)?;
    let text = if size <= PREVIEW_LIMIT {
        let raw = repo.read(&["cat-file", "blob", id], PREVIEW_LIMIT).await?;
        if raw.contains(&0) {
            None
        } else {
            String::from_utf8(raw).ok()
        }
    } else {
        None
    };
    Ok(Json(Preview { commit, size, text }))
}

#[derive(Serialize)]
pub struct Commit {
    id: String,
    author: String,
    date: String,
    committed_date: String,
    title: String,
}

pub async fn commits(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Query(q): Query<Browse>,
) -> WebResult<Json<Vec<Commit>>> {
    let repo = Repo::open(&app, &headers, &owner, &name).await?;
    let Some(commit) = repo.commit(q.reference.as_deref()).await? else {
        return Ok(Json(vec![]));
    };
    clean_path(&q.path)?;
    let limit = format!("--max-count={}", q.limit.unwrap_or(25).clamp(1, 25));
    let mut args = vec![
        "--literal-pathspecs",
        "log",
        &limit,
        "-z",
        "--format=%H%x00%an%x00%aI%x00%cI%x00%s",
        &commit,
        "--",
    ];
    if !q.path.is_empty() {
        args.push(&q.path);
    }
    let raw = repo.read(&args, LIST_LIMIT).await?;
    let fields: Vec<_> = raw
        .strip_suffix(&[0])
        .unwrap_or(&raw)
        .split(|b| *b == 0)
        .collect();
    let mut commits = Vec::new();
    let (records, remainder) = fields.as_chunks::<5>();
    if !remainder.is_empty() {
        return Err(internal("invalid git log fields"));
    }
    for entry in records {
        let text = |n: usize| String::from_utf8_lossy(entry[n]).into_owned();
        commits.push(Commit {
            id: text(0),
            author: text(1),
            date: text(2),
            committed_date: text(3),
            title: text(4),
        });
    }
    Ok(Json(commits))
}

#[tokio::test]
async fn first_commit_published_during_head_lookup() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let run = |args: &[&str]| -> anyhow::Result<String> {
        let result = git()
            .into_std()
            .current_dir(root.path())
            .args([
                "-c",
                "user.name=Owner",
                "-c",
                "user.email=owner@example.invalid",
            ])
            .args(args)
            .output()?;
        anyhow::ensure!(result.status.success(), "Git fixture setup failed");
        Ok(String::from_utf8(result.stdout)?.trim().to_owned())
    };
    run(&["init", "--template=", "-b", "main"])?;
    let repo = Repo::for_import(Uuid::nil(), root.path().join(".git"), "owner".into());
    let (status, _) = repo
        .resolve_commit(HEAD_COMMIT)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    assert_eq!(status.code(), Some(1));
    run(&["commit", "--allow-empty", "-m", "First"])?;
    let head = run(&["rev-parse", "HEAD"])?;
    let resolved = repo
        .check_missing_head(status)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    assert_eq!(resolved, Some(head));
    Ok(())
}
