use super::{
    bad_request, compare::object_view, files::edit::oid, input::Input, refs::write,
    review_changes::first_parent, tree::resolve,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
    projects::git,
    protection::branches::Policy,
    repository::{LIST_LIMIT, Repo},
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::json;

#[derive(Deserialize)]
pub(super) struct Preview {
    branch: String,
    #[serde(default, deserialize_with = "super::boolean")]
    dry_run: bool,
}

pub(super) async fn cherry_pick(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, sha)): Path<(String, String)>,
    Input(input): Input<Preview>,
) -> WebResult<Response> {
    let (_, repo, _) = write::writable(&app, &headers, &id).await?;
    preview(&repo, &sha, input, Direction::Pick).await
}

pub(super) async fn revert(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, sha)): Path<(String, String)>,
    Input(input): Input<Preview>,
) -> WebResult<Response> {
    let (_, repo, _) = write::writable(&app, &headers, &id).await?;
    preview(&repo, &sha, input, Direction::Revert).await
}

#[derive(Clone, Copy)]
pub(super) enum Direction {
    Pick,
    Revert,
}

async fn preview(
    repo: &Repo,
    sha: &str,
    input: Preview,
    direction: Direction,
) -> WebResult<Response> {
    if !input.dry_run {
        return Err(bad_request("Only dry_run=true is supported"));
    }
    let source = resolve(repo, Some(sha)).await?;
    match prepare(repo, &source, &input.branch, direction, false).await? {
        Outcome::Applied(_) => Ok(Json(json!({"dry_run":"success"})).into_response()),
        Outcome::Rejected { code, message } => Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":message,"error_code":code,"dry_run":"error"})),
        )
            .into_response()),
    }
}

pub(super) struct Change {
    _temporary: tempfile::TempDir,
    pub stage: Repo,
    pub tree: String,
    pub head: String,
}
pub(super) enum Outcome {
    Applied(Box<Change>),
    Rejected { code: &'static str, message: String },
}

// A review branch starts at the selected head but never updates it. Its own
// protection rules are enforced by receive-pack at publication.
pub(super) async fn prepare(
    repo: &Repo,
    source: &str,
    branch: &str,
    direction: Direction,
    new_branch: bool,
) -> WebResult<Outcome> {
    let full = write::new_name(repo, "refs/heads/", branch).await?;
    let head = repo.commit(Some(&full)).await?.ok_or_else(missing)?;
    if !new_branch {
        let path = repo.path.clone();
        let policy = tokio::task::spawn_blocking(move || Policy::load(&path))
            .await
            .map_err(internal)?
            .map_err(internal)?;
        if !policy.can_push(branch.as_bytes(), repo.permission.level()) {
            return Err(super::issues::forbidden());
        }
    }
    // merge-tree writes result trees, even in a preview. Keep all writes in
    // a disposable object database with read-only access to the project.
    let (_temporary, staging) = object_view(repo, None).await?;
    let stage = Repo::for_import(repo.id, staging, repo.actor.clone());
    let parent = match first_parent(repo, source).await? {
        Some(parent) => parent,
        None => oid(&stage.read(&["write-tree"], 128).await?)?.to_owned(),
    };
    let (base, incoming, verb, preposition) = match direction {
        Direction::Pick => (parent.as_str(), source, "cherry-pick", "into"),
        Direction::Revert => (source, parent.as_str(), "revert", "in"),
    };
    let (status, out) = stage
        .run(
            git(),
            &[
                "merge-tree",
                "--write-tree",
                "--no-messages",
                &format!("--merge-base={base}"),
                &head,
                incoming,
            ],
            LIST_LIMIT,
        )
        .await?;
    let (code, message) = if status.code() == Some(1) {
        (
            "conflict",
            format!("Commit {verb} failed: There are conflicts in {branch}."),
        )
    } else if status.success() {
        let current = repo
            .read(&["show", "--no-patch", "--format=%T", &head, "--"], 128)
            .await?;
        if oid(&out)? != oid(&current)? {
            return Ok(Outcome::Applied(Box::new(Change {
                _temporary,
                stage,
                tree: oid(&out)?.to_owned(),
                head,
            })));
        }
        (
            "empty",
            format!("Commit {verb} failed: There is nothing to {verb} {preposition} {branch}."),
        )
    } else {
        return Err(bad_request("Cannot preview this change"));
    };
    Ok(Outcome::Rejected { code, message })
}
