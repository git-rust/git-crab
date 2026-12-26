//! Replay commits in an isolated bare repository. No checkout, filters or
//! project-provided hooks run while a change is being prepared.
use super::Job;
use crate::{
    App,
    access::{WebResult, internal, missing},
    projects::git,
    repository::{LIST_LIMIT, Repo},
    v4::{
        bad_request,
        compare::object_view,
        files::edit::{oid, stage_command, validate_commit},
        refs::{self, write},
    },
};

pub(super) async fn prepare(app: &App, repo: &Repo, job: &Job) -> WebResult<(String, Vec<u8>)> {
    let base = &job.base_sha;
    let original = &job.head_sha;
    let (status, _) = repo
        .run(git(), &["merge-base", "--is-ancestor", base, original], 64)
        .await?;
    if status.success() {
        return Ok((original.clone(), Vec::new()));
    }
    if status.code() != Some(1)
        || repo
            .output(&["merge-base", base, original], 128)
            .await?
            .is_none()
    {
        return Err(bad_request("Unrelated histories"));
    }
    let commits = refs::range_commits(repo, base, original).await?;
    if commits.len() > 256 {
        return Err(bad_request("Too many commits for a server-side rebase"));
    }
    let identity = crate::commit_identity::load(&app.db, &repo.actor)
        .await
        .map_err(internal)?;
    let (_temporary, staging) = object_view(repo, None).await?;
    let stage = Repo::for_import(repo.id, staging, repo.actor.clone());
    let mut head = base.clone();
    for commit in commits {
        let field = |key: &str| commit[key].as_str().ok_or_else(missing);
        let source = field("id")?;
        let parents = commit["parent_ids"].as_array().ok_or_else(missing)?;
        let [parent] = parents.as_slice() else {
            return Err(bad_request("Rebase non-linear histories locally"));
        };
        let parent = parent.as_str().ok_or_else(missing)?;
        let (status, output) = stage
            .run(
                git(),
                &[
                    "merge-tree",
                    "--write-tree",
                    "--no-messages",
                    &format!("--merge-base={parent}"),
                    &head,
                    source,
                ],
                LIST_LIMIT,
            )
            .await?;
        if !status.success() {
            return Err(bad_request("Rebase conflict"));
        }
        let tree = oid(&output)?;
        let previous = stage
            .read(&["show", "--no-patch", "--format=%T", &head, "--"], 128)
            .await?;
        if oid(&previous)? == tree {
            continue;
        }
        let name = field("author_name")?;
        let email = field("author_email")?;
        let message = field("message")?;
        validate_commit(message, Some(name), Some(email))?;
        let mut command = git();
        command
            .env("GIT_COMMITTER_NAME", &identity.name)
            .env("GIT_COMMITTER_EMAIL", identity.email())
            .env("GIT_COMMITTER_DATE", job.queued_at.to_rfc3339())
            .env("GIT_AUTHOR_NAME", name)
            .env("GIT_AUTHOR_EMAIL", email)
            .env("GIT_AUTHOR_DATE", field("authored_date")?);
        let new = stage_command(
            &stage,
            command,
            &["commit-tree", tree, "-p", &head],
            write::input(message.as_bytes())?,
            128,
        )
        .await?;
        head = oid(&new)?.to_owned();
    }
    let revisions = format!("{head}\n^{original}\n^{base}\n");
    let pack = stage_command(
        &stage,
        git(),
        &["pack-objects", "--stdout", "--revs"],
        write::input(revisions.as_bytes())?,
        LIST_LIMIT,
    )
    .await?;
    Ok((head, pack))
}
