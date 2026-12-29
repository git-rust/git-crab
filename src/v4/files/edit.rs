use axum::{
    Json,
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::Deserialize;
use serde_json::json;
use std::process::Stdio;

use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    projects::git,
    repository::{LIST_LIMIT, Repo, clean_path},
    v4::{bad_request, compare::object_view, refs::write},
};

#[derive(Deserialize)]
struct CommitInput {
    branch: String,
    commit_message: String,
    start_branch: Option<String>,
    author_name: Option<String>,
    author_email: Option<String>,
}

#[derive(Deserialize)]
struct Content {
    last_commit_id: Option<String>,
    content: Option<String>,
    encoding: Option<String>,
    execute_filemode: Option<bool>,
}

#[derive(Deserialize)]
pub(in crate::v4) struct Edit {
    #[serde(flatten)]
    commit: CommitInput,
    #[serde(flatten)]
    file: Content,
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum Operation {
    Create,
    Update,
    Delete,
    #[serde(skip)]
    UpdateGitlink,
}
#[derive(Deserialize)]
struct Action {
    action: Operation,
    file_path: String,
    #[serde(flatten)]
    file: Content,
}
#[derive(Deserialize)]
pub(in crate::v4) struct Batch {
    #[serde(flatten)]
    commit: CommitInput,
    actions: Vec<Action>,
}

impl Content {
    fn validate(&self, path: &str, method: &Method) -> WebResult<Vec<u8>> {
        clean_path(path)?;
        if path.is_empty()
            || path
                .split('/')
                .any(|part| part.eq_ignore_ascii_case(".git"))
        {
            return Err(bad_request("Invalid file path"));
        }
        if method == Method::DELETE {
            return Ok(Vec::new());
        }
        let content = self
            .content
            .as_deref()
            .ok_or_else(|| bad_request("Missing file content"))?;
        match self.encoding.as_deref().unwrap_or("text") {
            "text" => Ok(content.as_bytes().to_vec()),
            "base64" => STANDARD
                .decode(content)
                .map_err(|_| bad_request("Invalid base64")),
            _ => Err(bad_request("Invalid encoding")),
        }
    }
}

pub(in crate::v4) fn validate_commit(
    message: &str,
    author_name: Option<&str>,
    author_email: Option<&str>,
) -> WebResult<()> {
    if message.trim().is_empty() || message.len() > 65536 || message.contains('\0') {
        return Err(bad_request("Invalid commit message"));
    }
    for field in [author_name, author_email].into_iter().flatten() {
        if field.trim().is_empty()
            || field.len() > 1024
            || field.contains(['\n', '\r', '\0', '<', '>'])
        {
            return Err(bad_request("Invalid author identity"));
        }
    }
    Ok(())
}

pub(in crate::v4) async fn stage_command(
    repo: &Repo,
    command: tokio::process::Command,
    args: &[&str],
    data: Stdio,
    limit: u64,
) -> WebResult<Vec<u8>> {
    let (status, out) = repo.run_with_stdin(command, args, limit, data).await?;
    if !status.success() {
        return Err(bad_request("Git could not apply this file change"));
    }
    Ok(out)
}

pub(in crate::v4) fn oid(value: &[u8]) -> WebResult<&str> {
    let result = std::str::from_utf8(value).map_err(internal)?.trim_end();
    if result.len() != 40 || !result.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(internal("invalid Git object ID"));
    }
    Ok(result)
}

pub(in crate::v4) async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    method: Method,
    Path((id, path)): Path<(String, String)>,
    request: Request,
) -> WebResult<Response> {
    let edit = if method == Method::DELETE
        && request.uri().query().is_some()
        && request
            .headers()
            .get(axum::http::header::CONTENT_LENGTH)
            .is_none_or(|v| v == "0")
    {
        Query::<Edit>::try_from_uri(request.uri())
            .map_err(|_| bad_request("Invalid file deletion parameters"))?
            .0
    } else {
        super::super::input::Input::<Edit>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid file parameters"))?
            .0
    };
    let op = if method == Method::DELETE {
        Operation::Delete
    } else if method == Method::POST {
        Operation::Create
    } else {
        Operation::Update
    };
    let branch = edit.commit.branch.clone();
    let actions = vec![Action {
        action: op,
        file_path: path.clone(),
        file: edit.file,
    }];
    publish(
        &app,
        &headers,
        &id,
        edit.commit,
        actions,
        None,
        method == Method::POST,
    )
    .await?;
    if method == Method::DELETE {
        return Ok(StatusCode::NO_CONTENT.into_response());
    }
    let status = if method == Method::POST {
        StatusCode::CREATED
    } else {
        StatusCode::OK
    };
    Ok((status, Json(json!({"branch":branch,"file_path":path}))).into_response())
}

pub(in crate::v4) async fn batch(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    crate::v4::input::NestedInput(input): crate::v4::input::NestedInput<Batch>,
) -> WebResult<Response> {
    let (repo, sha) = publish_actions(&app, &headers, &id, input, true).await?;
    commit_response(repo, sha, StatusCode::CREATED).await
}

#[derive(Deserialize)]
pub(in crate::v4) struct Submodule {
    branch: String,
    commit_sha: String,
    commit_message: Option<String>,
    author_name: Option<String>,
    author_email: Option<String>,
}

pub(in crate::v4) async fn submodule(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, path)): Path<(String, String)>,
    crate::v4::input::Input(input): crate::v4::input::Input<Submodule>,
) -> WebResult<Response> {
    let sha = input.commit_sha.to_ascii_lowercase();
    if sha.len() != 40 || !sha.bytes().all(|c| c.is_ascii_hexdigit()) || sha == write::ZERO {
        return Err(bad_request("Invalid submodule commit SHA"));
    }
    let edit = CommitInput {
        branch: input.branch,
        start_branch: None,
        commit_message: input
            .commit_message
            .unwrap_or_else(|| format!("Update {path} to {sha}")),
        author_name: input.author_name,
        author_email: input.author_email,
    };
    let actions = vec![Action {
        action: Operation::UpdateGitlink,
        file_path: path,
        file: Content {
            content: Some(sha),
            encoding: None,
            last_commit_id: None,
            execute_filemode: None,
        },
    }];
    let (repo, sha) = publish(&app, &headers, &id, edit, actions, None, false).await?;
    commit_response(repo, sha, StatusCode::OK).await
}

async fn commit_response(repo: Repo, sha: String, status: StatusCode) -> WebResult<Response> {
    let commit = crate::v4::refs::commits(&repo, std::slice::from_ref(&sha))
        .await?
        .remove(&sha)
        .ok_or_else(|| internal("missing new commit"))?;
    Ok((status, Json(commit)).into_response())
}

pub(in crate::v4) async fn publish_batch(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    input: Batch,
) -> WebResult<(Repo, String)> {
    publish_actions(app, headers, id, input, false).await
}

async fn publish_actions(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    input: Batch,
    api_create: bool,
) -> WebResult<(Repo, String)> {
    if input.actions.is_empty() || input.actions.len() > 128 {
        return Err(bad_request("Expected 1 to 128 file actions"));
    }
    publish(
        app,
        headers,
        id,
        input.commit,
        input.actions,
        None,
        api_create,
    )
    .await
}

async fn publish(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    edit: CommitInput,
    actions: Vec<Action>,
    expected_head: Option<&str>,
    api_create: bool,
) -> WebResult<(Repo, String)> {
    // A public reader need not be a member. Only refine the initial denial
    // for the two creation endpoints, never a missing branch or file.
    let (_, repo, token) = match write::writable(app, headers, id).await {
        Err(error) if api_create && error.0 == StatusCode::NOT_FOUND => {
            if let Ok((project, repo)) =
                crate::v4::readable_repository_for_route(app, headers, id, false).await
                && project.visibility == "public"
                && project.code_visible()
                && repo.permission < Permission::Write
            {
                return Err(WebError(
                    StatusCode::FORBIDDEN,
                    "403 Forbidden - You are not allowed to push into this branch",
                ));
            }
            return Err(error);
        }
        result => result?,
    };
    validate_commit(
        &edit.commit_message,
        edit.author_name.as_deref(),
        edit.author_email.as_deref(),
    )?;
    let full = write::new_name(&repo, "refs/heads/", &edit.branch).await?;
    let current = repo
        .output(&["show-ref", "--verify", "--hash", "--", &full], 128)
        .await?;
    let old = current.as_deref().map(oid).transpose()?;
    if expected_head.is_some() && old != expected_head {
        return Err(bad_request("Branch changed while generating the changelog"));
    }
    let start = edit.start_branch.as_deref().unwrap_or(&edit.branch);
    let parent = if start == edit.branch {
        if old.is_none()
            && !repo
                .read(&["for-each-ref", "--count=1", "--format=%(refname)"], 8192)
                .await?
                .is_empty()
        {
            return Err(bad_request("Target branch does not exist"));
        }
        old.map(str::to_owned)
    } else {
        if old.is_some() {
            return Err(bad_request("Target branch already exists"));
        }
        let source = write::new_name(&repo, "refs/heads/", start).await?;
        let raw = repo
            .output(&["show-ref", "--verify", "--hash", "--", &source], 128)
            .await?
            .ok_or_else(|| bad_request("Start branch does not exist"))?;
        Some(oid(&raw)?.to_owned())
    };
    let (_temporary, staging) = object_view(&repo, None).await?;
    let stage = Repo::for_import(repo.id, staging, repo.actor.clone());
    if let Some(base) = &parent {
        stage_command(&stage, git(), &["read-tree", base], Stdio::null(), 128).await?;
    }
    for action in actions {
        let method = match action.action {
            Operation::Create => Method::POST,
            Operation::Update | Operation::UpdateGitlink => Method::PUT,
            Operation::Delete => Method::DELETE,
        };
        let path = action.file_path;
        let file = action.file;
        let content = file.validate(&path, &method)?;
        let previous = stage
            .read(
                &[
                    "--literal-pathspecs",
                    "ls-files",
                    "--stage",
                    "-z",
                    "--",
                    &path,
                ],
                8192,
            )
            .await?;
        if !previous.is_empty()
            && !previous
                .strip_suffix(&[0])
                .and_then(|entry| {
                    entry
                        .iter()
                        .position(|b| *b == b'\t')
                        .map(|index| entry.split_at(index + 1))
                })
                .is_some_and(|(_, actual)| actual == path.as_bytes())
        {
            return Err(bad_request("Expected a regular file"));
        }
        if method == Method::POST && !previous.is_empty() {
            return Err(bad_request("File already exists"));
        }
        if method != Method::POST && previous.is_empty() {
            return Err(bad_request("File does not exist"));
        }
        if matches!(action.action, Operation::UpdateGitlink) {
            if !previous.starts_with(b"160000 ") {
                return Err(bad_request("Expected a submodule"));
            }
            // A gitlink may point into a different repository. Never fetch
            // the submodule or materialize its target as a blob here.
            let target = std::str::from_utf8(&content).map_err(internal)?;
            if previous.get(7..47) == Some(content.as_slice()) {
                return Err(bad_request("Submodule is already at this commit"));
            }
            stage_command(
                &stage,
                git(),
                &["update-index", "--cacheinfo", "160000", target, &path],
                Stdio::null(),
                128,
            )
            .await?;
            continue;
        }
        if !previous.is_empty()
            && !previous.starts_with(b"100644 ")
            && !previous.starts_with(b"100755 ")
        {
            return Err(bad_request("Expected a regular file"));
        }
        if let (Some(expected), Some(base)) = (&file.last_commit_id, &parent) {
            let last = repo
                .read(
                    &[
                        "--literal-pathspecs",
                        "log",
                        "-1",
                        "--format=%H",
                        base,
                        "--",
                        &path,
                    ],
                    128,
                )
                .await?;
            if std::str::from_utf8(&last).map_err(internal)?.trim() != expected {
                return Err(bad_request("File changed since last commit"));
            }
        }
        if method == Method::DELETE {
            let line = format!("0 {}\t{path}\0", write::ZERO);
            stage_command(
                &stage,
                git(),
                &["update-index", "-z", "--index-info"],
                write::input(line.as_bytes())?,
                128,
            )
            .await?;
        } else {
            let attr = stage
                .read(
                    &["check-attr", "--cached", "-z", "filter", "--", &path],
                    8192,
                )
                .await?;
            let content =
                if attr.ends_with(b"\0filter\0lfs\0") && crate::lfs::enabled(app, repo.id).await? {
                    // The ordinary LFS upload checks access again before publishing the object.
                    let (_, authorized, _) = write::writable(app, headers, id).await?;
                    if authorized.id != repo.id {
                        return Err(bad_request("Project has moved"));
                    }
                    crate::lfs::store_file_content(app, &authorized, &content).await?
                } else {
                    content
                };
            let blob = stage_command(
                &stage,
                git(),
                &["hash-object", "-w", "--stdin"],
                write::input(&content)?,
                128,
            )
            .await?;
            let executable = file
                .execute_filemode
                .unwrap_or_else(|| previous.starts_with(b"100755 "));
            let mode = if executable { "100755" } else { "100644" };
            // Without --replace Git rejects a parent file that would become a directory.
            stage_command(
                &stage,
                git(),
                &[
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    mode,
                    oid(&blob)?,
                    &path,
                ],
                Stdio::null(),
                128,
            )
            .await?;
        }
    }
    let tree = stage_command(&stage, git(), &["write-tree"], Stdio::null(), 128).await?;
    let new = publish_tree(
        app,
        &repo,
        token,
        &stage,
        TreeUpdate {
            tree: oid(&tree)?,
            parent: parent.as_deref(),
            full: &full,
            old,
            message: &edit.commit_message,
            author_name: edit.author_name.as_deref(),
            author_email: edit.author_email.as_deref(),
        },
    )
    .await?;
    Ok((repo, new))
}

pub(in crate::v4) struct TreeUpdate<'a> {
    pub tree: &'a str,
    pub parent: Option<&'a str>,
    pub full: &'a str,
    pub old: Option<&'a str>,
    pub message: &'a str,
    pub author_name: Option<&'a str>,
    pub author_email: Option<&'a str>,
}

// Both file edits and commit actions publish through receive-pack. The old
// destination tip is independent of the parent when creating a review branch.
pub(in crate::v4) async fn publish_tree(
    app: &App,
    repo: &Repo,
    token: [u8; 32],
    stage: &Repo,
    update: TreeUpdate<'_>,
) -> WebResult<String> {
    let TreeUpdate {
        tree,
        parent,
        full,
        old,
        message,
        author_name,
        author_email,
    } = update;
    validate_commit(message, author_name, author_email)?;
    let mut args = vec!["commit-tree", tree];
    if let Some(base) = parent {
        args.extend(["-p", base]);
    }
    let identity = crate::commit_identity::load(&app.db, &repo.actor)
        .await
        .map_err(internal)?;
    let default_email = identity.email();
    let mut command = git();
    command
        .env("GIT_COMMITTER_NAME", &identity.name)
        .env("GIT_COMMITTER_EMAIL", &default_email)
        .env("GIT_AUTHOR_NAME", author_name.unwrap_or(&identity.name))
        .env("GIT_AUTHOR_EMAIL", author_email.unwrap_or(&default_email));
    let new = stage_command(
        stage,
        command,
        &args,
        write::input(message.as_bytes())?,
        128,
    )
    .await?;
    let new = oid(&new)?;
    let mut revisions = format!("{new}\n");
    if let Some(base) = parent {
        revisions.push_str(&format!("^{base}\n"));
    }
    let pack = stage_command(
        stage,
        git(),
        &["pack-objects", "--stdout", "--revs"],
        write::input(revisions.as_bytes())?,
        LIST_LIMIT,
    )
    .await?;
    write::publish_pack(
        app,
        repo,
        token,
        full,
        old.unwrap_or(write::ZERO),
        new,
        &pack,
    )
    .await?;
    Ok(new.to_owned())
}

pub(in crate::v4) struct WebChange<'a> {
    pub branch: &'a str,
    pub start: &'a str,
    pub path: String,
    pub message: String,
    pub content: Option<String>,
    pub expected: Option<String>,
}

pub(in crate::v4) async fn web_change(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    change: WebChange<'_>,
) -> WebResult<()> {
    let operation = if change.content.is_some() {
        Operation::Create
    } else {
        Operation::Delete
    };
    publish_change(app, headers, project, change, operation, None).await
}

pub(in crate::v4) async fn save_changelog(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    change: WebChange<'_>,
    head: &str,
    exists: bool,
) -> WebResult<()> {
    let operation = if exists {
        Operation::Update
    } else {
        Operation::Create
    };
    publish_change(app, headers, id, change, operation, Some(head)).await
}

async fn publish_change(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    change: WebChange<'_>,
    operation: Operation,
    expected_head: Option<&str>,
) -> WebResult<()> {
    let edit = CommitInput {
        branch: change.branch.to_owned(),
        start_branch: Some(change.start.to_owned()),
        commit_message: change.message,
        author_name: None,
        author_email: None,
    };
    let action = Action {
        action: operation,
        file_path: change.path,
        file: Content {
            last_commit_id: change.expected,
            content: change.content,
            encoding: None,
            execute_filemode: None,
        },
    };
    publish(
        app,
        headers,
        project,
        edit,
        vec![action],
        expected_head,
        false,
    )
    .await?;
    Ok(())
}
