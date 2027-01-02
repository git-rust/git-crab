use super::{Reference, branch_values, read_tags};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal},
    projects::{git, locked_git, pack_git},
    repository::{LIST_LIMIT, Repo},
    v4::{
        Project, bad_request,
        compare::object_view,
        files::edit::{oid, stage_command},
        json, repository_for, tree,
    },
};
use axum::{
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use serde::Deserialize;
use std::{
    io::{Seek, Write},
    process::Stdio,
    time::SystemTime,
};

pub(in crate::v4) const ZERO: &str = "0000000000000000000000000000000000000000";
// An empty Git pack, version 2, followed by the SHA-1 of its 12-byte header.
// All objects referenced by these requests are already in the repository.
const EMPTY_PACK: &[u8] = b"PACK\0\0\0\x02\0\0\0\0\x02\x9d\x08\x82\x3b\xd8\xa8\xea\xb5\x10\xad\x6a\xc7\x5c\x82\x3c\xfd\x3e\xd3\x1e";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(in crate::v4) struct NewBranch {
    pub(super) branch: String,
    #[serde(rename = "ref")]
    pub(super) source: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(in crate::v4) struct NewTag {
    pub(in crate::v4) tag_name: String,
    #[serde(rename = "ref")]
    pub(in crate::v4) source: String,
    pub(in crate::v4) message: Option<String>,
}

pub(in crate::v4) async fn writable(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo, [u8; 32])> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let (project, repo) = repository_for(app, actor, id).await?;
    if repo.permission < Permission::Write {
        return Err(WebError(StatusCode::FORBIDDEN, "Write access required"));
    }
    Ok((project, repo, digest))
}

pub(in crate::v4) async fn new_name(repo: &Repo, prefix: &str, name: &str) -> WebResult<String> {
    let full = format!("{prefix}{name}");
    if name.is_empty()
        || name.len() > 1024
        || name.contains('\0')
        || name.starts_with('-')
        || name.starts_with("refs/heads/")
        || name.starts_with("refs/remotes/")
        || name == "HEAD"
        || repo
            .output(&["check-ref-format", &full], 64)
            .await?
            .is_none()
    {
        return Err(bad_request("Invalid reference name"));
    }
    Ok(full)
}

pub(in crate::v4) async fn source_commit(repo: &Repo, source: &str) -> WebResult<String> {
    tree::resolve(repo, Some(source))
        .await
        .map_err(source_error)
}

fn source_error(err: WebError) -> WebError {
    if err.0 == StatusCode::NOT_FOUND {
        bad_request("Source reference does not exist")
    } else {
        err
    }
}

pub(in crate::v4) fn input(bytes: &[u8]) -> WebResult<Stdio> {
    let mut file = tempfile::tempfile().map_err(internal)?;
    file.write_all(bytes).map_err(internal)?;
    file.rewind().map_err(internal)?;
    Ok(Stdio::from(file))
}

fn packet(line: &str) -> Vec<u8> {
    let mut data = format!("{:04x}", line.len() + 4).into_bytes();
    data.extend_from_slice(line.as_bytes());
    data
}

pub(in crate::v4) async fn publish(
    app: &App,
    repo: &Repo,
    digest: [u8; 32],
    full: &str,
    old: &str,
    new: &str,
) -> WebResult<()> {
    publish_pack(app, repo, digest, full, old, new, EMPTY_PACK).await
}

pub(in crate::v4) async fn publish_pack(
    app: &App,
    repo: &Repo,
    digest: [u8; 32],
    full: &str,
    old: &str,
    new: &str,
    pack: &[u8],
) -> WebResult<()> {
    publish_update(
        app,
        repo,
        digest,
        Update {
            full,
            old,
            new,
            pack,
        },
        None,
    )
    .await
}

pub(in crate::v4) struct Update<'a> {
    pub full: &'a str,
    pub old: &'a str,
    pub new: &'a str,
    pub pack: &'a [u8],
}

pub(in crate::v4) async fn publish_update(
    app: &App,
    repo: &Repo,
    digest: [u8; 32],
    update: Update<'_>,
    rebase: Option<&crate::v4::rebase::Job>,
) -> WebResult<()> {
    receive_pack(app, repo, digest, update, None, rebase).await
}

async fn receive_pack(
    app: &App,
    repo: &Repo,
    digest: [u8; 32],
    update: Update<'_>,
    initial_default: Option<&str>,
    rebase: Option<&crate::v4::rebase::Job>,
) -> WebResult<()> {
    let Update {
        full,
        old,
        new,
        pack,
    } = update;
    let mut ok = packet("unpack ok\n");
    let mut request = if let Some(default) = initial_default {
        // Reject both creations if either ref is protected or has appeared meanwhile.
        ok.extend(packet(&format!("ok {default}\n")));
        let mut commands = packet(&format!("{ZERO} {new} {default}\0report-status atomic\n"));
        commands.extend(packet(&format!("{old} {new} {full}\n")));
        commands
    } else {
        packet(&format!("{old} {new} {full}\0report-status\n"))
    };
    ok.extend(packet(&format!("ok {full}\n")));
    ok.extend_from_slice(b"0000");
    request.extend_from_slice(b"0000");
    if new != ZERO {
        request.extend_from_slice(pack);
    }
    // The same receive-pack as SSH and HTTP holds the policy lock through the
    // pre-receive hook and atomically compares the old object ID before writing.
    let mut command = pack_git(
        app,
        repo.id,
        true,
        &repo.actor,
        repo.permission,
        crate::push_access::Credential::Token(digest),
    )
    .map_err(internal)?;
    command
        .current_dir(&repo.path)
        .env("FORGE_API_REF_UPDATE", "1");
    if let Some(job) = rebase {
        job.configure(&mut command);
    }
    let (status, report) = repo
        .run_with_stdin(
            command,
            &["receive-pack", "--stateless-rpc", "."],
            8192,
            input(&request)?,
        )
        .await?;
    if !status.success() {
        return Err(internal("receive-pack failed to process reference update"));
    }
    if report != ok {
        return Err(bad_request(
            "Reference update rejected by policy or concurrent change",
        ));
    }
    Ok(())
}

pub(in crate::v4) async fn annotated(
    repo: &Repo,
    name: &str,
    commit: &str,
    message: &str,
) -> WebResult<String> {
    if message.len() > 65_536 || message.contains('\0') {
        return Err(bad_request("Invalid tag message (64 KiB maximum)"));
    }
    let time = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .map_err(internal)?
        .as_secs();
    let actor = &repo.actor;
    let contents = format!(
        "object {commit}\ntype commit\ntag {name}\ntagger {actor} <{actor}@forge.local> {time} +0000\n\n{message}\n"
    );
    let (status, oid) = repo
        .run_with_stdin(
            locked_git(&repo.path),
            &["mktag"],
            128,
            input(contents.as_bytes())?,
        )
        .await?;
    if !status.success() {
        return Err(bad_request("Tag object rejected by Git"));
    }
    Ok(String::from_utf8(oid).map_err(internal)?.trim().to_owned())
}

async fn initial_branches(
    app: &App,
    repo: &Repo,
    digest: [u8; 32],
    default: &str,
    full: &str,
) -> WebResult<String> {
    let (_temporary, staging) = object_view(repo, None).await?;
    let stage = Repo::for_import(repo.id, staging, repo.actor.clone());
    // CE's first branch request seeds a zero-byte README, unlike project initialization.
    let blob = stage_command(
        &stage,
        git(),
        &["hash-object", "-w", "--stdin"],
        Stdio::null(),
        128,
    )
    .await?;
    stage_command(
        &stage,
        git(),
        &[
            "update-index",
            "--add",
            "--cacheinfo",
            "100644",
            oid(&blob)?,
            "README.md",
        ],
        Stdio::null(),
        128,
    )
    .await?;
    let tree = stage_command(&stage, git(), &["write-tree"], Stdio::null(), 128).await?;
    let identity = crate::commit_identity::load(&app.db, &repo.actor)
        .await
        .map_err(internal)?;
    let email = identity.email();
    let mut command = git();
    command
        .env("GIT_AUTHOR_NAME", &identity.name)
        .env("GIT_AUTHOR_EMAIL", &email)
        .env("GIT_COMMITTER_NAME", &identity.name)
        .env("GIT_COMMITTER_EMAIL", &email);
    let commit = stage_command(
        &stage,
        command,
        &["commit-tree", oid(&tree)?],
        input(b"Add README.md")?,
        128,
    )
    .await?;
    let new = oid(&commit)?;
    let pack = stage_command(
        &stage,
        git(),
        &["pack-objects", "--stdout", "--revs"],
        input(format!("{new}\n").as_bytes())?,
        LIST_LIMIT,
    )
    .await?;
    let update = Update {
        full,
        old: ZERO,
        new,
        pack: &pack,
    };
    receive_pack(app, repo, digest, update, Some(default), None).await?;
    Ok(new.to_owned())
}

pub(in crate::v4) async fn create_branch(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    crate::v4::input::Input(data): crate::v4::input::Input<NewBranch>,
) -> WebResult<Response> {
    let (project, repo, digest) = writable(&app, &headers, &id).await?;
    let full = new_name(&repo, "refs/heads/", &data.branch).await?;
    match tree::resolve(&repo, Some(&data.source)).await {
        Ok(oid) => {
            let response = created_branch(&repo, &project, data.branch, &oid).await?;
            publish(&app, &repo, digest, &full, ZERO, &oid).await?;
            Ok(response)
        }
        Err(WebError(StatusCode::NOT_FOUND, _))
            if data.source == project.default_branch
                && data.branch != data.source
                && repo
                    .read(&["for-each-ref", "--count=1", "--format=%(refname)"], 8192)
                    .await?
                    .is_empty() =>
        {
            let default = new_name(&repo, "refs/heads/", &data.source).await?;
            let oid = initial_branches(&app, &repo, digest, &default, &full).await?;
            created_branch(&repo, &project, data.branch, &oid).await
        }
        Err(err) => Err(source_error(err)),
    }
}

async fn created_branch(
    repo: &Repo,
    project: &Project,
    name: String,
    oid: &str,
) -> WebResult<Response> {
    let item = Reference {
        name,
        oid: oid.to_owned(),
        kind: "commit".into(),
    };
    let mut response = json::response(&branch_values(repo, project, vec![item]).await?.remove(0))?;
    *response.status_mut() = StatusCode::CREATED;
    Ok(response)
}

pub(in crate::v4) async fn create_tag(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    crate::v4::input::Input(data): crate::v4::input::Input<NewTag>,
) -> WebResult<Response> {
    let (_, repo, digest) = writable(&app, &headers, &id).await?;
    let full = new_name(&repo, "refs/tags/", &data.tag_name).await?;
    // The receive hook checks the final policy again while publishing the reference.
    let policy = crate::protection::tags::Policy::load(&repo.path).map_err(internal)?;
    if !policy.can_create(data.tag_name.as_bytes(), repo.permission.level()) {
        return Err(bad_request(
            "You are not allowed to create this tag as it is protected.",
        ));
    }
    let commit = source_commit(&repo, &data.source).await?;
    let (oid, kind) = match data
        .message
        .as_deref()
        .map(str::trim)
        .filter(|m| !m.is_empty())
    {
        Some(message) => (
            annotated(&repo, &data.tag_name, &commit, message).await?,
            "tag",
        ),
        None => (commit, "commit"),
    };
    let item = Reference {
        name: data.tag_name,
        oid: oid.clone(),
        kind: kind.into(),
    };
    let mut tag = read_tags(&app, &repo, vec![item]).await?.remove(0);
    // CE only includes the tagger timestamp on subsequent reads.
    tag.created_at = None;
    let mut response = json::response(&tag)?;
    publish(&app, &repo, digest, &full, ZERO, &oid).await?;
    *response.status_mut() = StatusCode::CREATED;
    Ok(response)
}

async fn remove(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    prefix: &str,
    name: &str,
) -> WebResult<StatusCode> {
    let (_, repo, digest) = writable(app, headers, id).await?;
    let full = format!("{prefix}{name}");
    let item = super::one(&repo, prefix, name).await?;
    publish(app, &repo, digest, &full, &item.oid, ZERO).await?;
    if prefix == "refs/tags/" {
        crate::push_events::drain(app, repo.id)
            .await
            .map_err(internal)?;
    }
    Ok(StatusCode::NO_CONTENT)
}

pub(in crate::v4) async fn delete_branch(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<StatusCode> {
    remove(&app, &headers, &id, "refs/heads/", &name).await
}

pub(in crate::v4) async fn delete_tag(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<StatusCode> {
    remove(&app, &headers, &id, "refs/tags/", &name).await
}

pub(in crate::v4) async fn delete_merged(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<(StatusCode, axum::Json<serde_json::Value>)> {
    let (project, repo, digest) = writable(&app, &headers, &id).await?;
    let default = format!("refs/heads/{}", project.default_branch);
    let path = repo.path.clone();
    let policy = tokio::task::spawn_blocking(move || super::Policy::load(&path))
        .await
        .map_err(internal)?
        .map_err(internal)?;
    if let Some(head) = repo.commit(None).await? {
        let finished = crate::v4::merge_requests::states(&app.db, &repo)
            .await?
            .into_keys()
            .collect::<Vec<_>>();
        // Closed/merged markers live in the target repository. For outgoing
        // fork proposals conservatively keep the source until it detaches.
        let in_use = sqlx::query_scalar::<_, String>(
            "SELECT target_branch FROM reviews WHERE project_id=$1 AND NOT (id=ANY($2))
             UNION
             SELECT r.source_branch FROM reviews r LEFT JOIN review_sources s ON s.review_id=r.id
             WHERE coalesce(s.source_project_id,r.project_id)=$1 AND NOT coalesce(s.detached,false)
               AND NOT (r.id=ANY($2))",
        )
        .bind(repo.id)
        .bind(&finished)
        .fetch_all(&app.db)
        .await
        .map_err(internal)?
        .into_iter()
        .collect::<std::collections::HashSet<_>>();
        for item in super::merged_branches(&repo, &head).await? {
            if item.name == project.default_branch
                || policy.matches(item.name.as_bytes())
                || in_use.contains(&item.name)
            {
                continue;
            }
            if repo.commit(Some(&default)).await?.as_ref() != Some(&head) {
                return Err(bad_request("Default branch changed during cleanup"));
            }
            // receive-pack rechecks protected branches and refuses a moved tip.
            let full = format!("refs/heads/{}", item.name);
            publish(&app, &repo, digest, &full, &item.oid, ZERO).await?;
        }
    }
    Ok((
        StatusCode::ACCEPTED,
        axum::Json(serde_json::json!({"message":"202 Accepted"})),
    ))
}
