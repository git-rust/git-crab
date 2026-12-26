// Receive into a private temporary clone. Git only reports success to the client after
// both the page history and the published wiki branch are durable.
use super::{Page, access, content, page, record, storage, title_path};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    projects::git,
    repository::Repo,
    v4::bad_request,
};
use axum::http::StatusCode;
use std::{fs::File, path::Path, process::Stdio};
use tempfile::TempDir;
use uuid::Uuid;

pub(crate) fn pack_command() -> tokio::process::Command {
    let mut command = crate::projects::read_pack_git();
    command.args([
        "-c",
        "http.receivepack=true",
        "-c",
        "receive.hideRefs=refs/",
        "-c",
        "receive.hideRefs=!refs/heads/main",
        "-c",
        "receive.denyDeletes=true",
        "-c",
        "receive.denyNonFastForwards=true",
    ]);
    command
}

pub(crate) struct Stage {
    root: TempDir,
    canonical: Repo,
    staged: Repo,
    parent: Option<String>,
    _lock: File,
}

impl Stage {
    pub(crate) async fn new(app: &App, project: Uuid, actor: &str) -> WebResult<Self> {
        access(
            &mut *app.db.acquire().await.map_err(internal)?,
            project,
            actor,
        )
        .await?;
        Self::open(&app.db, &app.repos, project, actor).await
    }

    pub(super) async fn open(
        db: &sqlx::PgPool,
        repos: &Path,
        project: Uuid,
        actor: &str,
    ) -> WebResult<Self> {
        let lock = storage::locked(repos, project).await?;
        let canonical = Repo::for_import(project, storage::path(repos, project), actor.into());
        storage::initialize(&canonical).await?;
        let parent = storage::head(db, project).await?;
        storage::publish(&canonical, parent.as_deref()).await?;
        let root = tempfile::tempdir().map_err(internal)?;
        let staged = Repo::for_import(project, root.path().join("wiki.git"), actor.into());
        let status = git()
            .args(["clone", "--bare", "--shared", "--no-tags", "--template="])
            .arg(&canonical.path)
            .arg(&staged.path)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .await
            .map_err(internal)?;
        if !status.success() {
            return Err(internal("Could not stage wiki repository"));
        }
        staged
            .read(&["symbolic-ref", "HEAD", "refs/heads/main"], 128)
            .await?;
        Ok(Self {
            root,
            canonical,
            staged,
            parent,
            _lock: lock,
        })
    }

    pub(crate) fn path(&self) -> &Path {
        &self.staged.path
    }

    pub(crate) fn root(&self) -> &Path {
        self.root.path()
    }

    pub(crate) async fn finish(
        &self,
        app: &App,
        permission: Permission,
        credential: crate::push_access::Credential,
    ) -> WebResult<()> {
        let repo = &self.staged;
        let (mut tx, _) =
            crate::push_access::lease(&app.db, repo.id, &repo.actor, permission).await?;
        access(&mut tx, repo.id, &repo.actor).await?;
        if !credential
            .valid(&mut tx, &repo.actor)
            .await
            .map_err(internal)?
        {
            return Err(WebError(
                StatusCode::FORBIDDEN,
                "Wiki credential is no longer valid",
            ));
        }
        self.publish_transaction(tx).await
    }

    pub(super) async fn publish_transaction(
        &self,
        mut tx: sqlx::Transaction<'_, sqlx::Postgres>,
    ) -> WebResult<()> {
        let repo = &self.staged;
        let Some(head) = repo.commit(Some("refs/heads/main")).await? else {
            return Ok(());
        };
        if self.parent.as_ref() == Some(&head) {
            return Ok(());
        }
        let mut args = vec![
            "rev-list",
            "--reverse",
            "--first-parent",
            "--parents",
            &head,
        ];
        let exclude = self.parent.as_ref().map(|s| format!("^{s}"));
        if let Some(exclude) = &exclude {
            args.push(exclude);
        }
        let commits = repo.read(&args, 24 * 1024).await?;
        let commits = std::str::from_utf8(&commits).map_err(internal)?;
        if commits.lines().count() > 128 {
            return Err(bad_request("Wiki push exceeds the commit limit"));
        }
        let mut previous = self.parent.as_deref();
        let mut edits = 0;
        let mut bytes = 0;
        for line in commits.lines() {
            let mut ids = line.split_whitespace();
            let sha = ids.next().ok_or_else(|| internal("Missing wiki commit"))?;
            if ids.next() != previous || ids.next().is_some() {
                return Err(WebError(
                    StatusCode::CONFLICT,
                    "A linear wiki history is required",
                ));
            }
            let seq = sqlx::query_scalar(
                "INSERT INTO wiki_commits(project_id,sha) VALUES($1,$2) RETURNING seq",
            )
            .bind(repo.id)
            .bind(sha)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
            let diff = repo
                .read(
                    &[
                        "diff-tree",
                        "--root",
                        "--no-commit-id",
                        "-r",
                        "-z",
                        "--name-status",
                        "-M",
                        sha,
                    ],
                    1024 * 1024,
                )
                .await?;
            for change in changes(repo, sha, &diff).await? {
                let before = change.before;
                let after = change.after;
                edits += 1;
                if edits > 512 {
                    return Err(bad_request("Wiki push exceeds the file limit"));
                }
                let old = match before.and_then(page_file) {
                    Some((stem, _)) => page(&mut tx, repo.id, stem, None)
                        .await?
                        .filter(|p| Some(p.file_path.as_str()) == before),
                    None => None,
                };
                let new = match after
                    .and_then(|name| page_file(name).map(|(stem, fmt)| (name, stem, fmt)))
                {
                    Some((name, stem, fmt)) => {
                        // Git already supplies the page path. Only an edit through
                        // the wiki title form should turn spaces into hyphens.
                        let (_, title) = title_path(stem, None)?;
                        let slug = stem.to_owned();
                        let meta = repo
                            .read(
                                &["--literal-pathspecs", "ls-tree", "-z", sha, "--", name],
                                4096,
                            )
                            .await?;
                        if !(meta.starts_with(b"100644 blob ") || meta.starts_with(b"100755 blob "))
                        {
                            return Err(bad_request("Wiki pages must be regular files"));
                        }
                        if let Some(other) = page(&mut tx, repo.id, &slug, None).await?
                            && old.as_ref().is_none_or(|p| p.page_id != other.page_id)
                        {
                            return Err(WebError(StatusCode::CONFLICT, "Duplicate wiki page path"));
                        }
                        let blob = repo
                            .read(
                                &["cat-file", "blob", &format!("{sha}:{name}")],
                                2 * 1024 * 1024,
                            )
                            .await?;
                        bytes += blob.len();
                        if bytes > 20 * 1024 * 1024 {
                            return Err(bad_request("Wiki push exceeds the content limit"));
                        }
                        let (text, front) = content(
                            std::str::from_utf8(&blob)
                                .map_err(|_| bad_request("Wiki pages require UTF-8"))?,
                            None,
                        )?;
                        let page_id = match &old {
                            Some(p) => p.page_id,
                            None => sqlx::query_scalar("SELECT nextval('wiki_page_ids')")
                                .fetch_one(&mut *tx)
                                .await
                                .map_err(internal)?,
                        };
                        Some(Page {
                            file_path: name.into(),
                            page_id,
                            slug,
                            title,
                            format: fmt.into(),
                            content: text,
                            front_matter: front,
                            removed: false,
                        })
                    }
                    None => None,
                };
                if let Some(old) = &old
                    && new.as_ref().is_none_or(|p| p.slug != old.slug)
                {
                    record(&mut tx, repo.id, seq, old, true).await?;
                }
                if let Some(new) = &new {
                    record(&mut tx, repo.id, seq, new, false).await?;
                }
            }
            previous = Some(sha);
        }
        if previous != Some(head.as_str()) {
            return Err(WebError(StatusCode::CONFLICT, "Wiki history diverged"));
        }
        let source = repo
            .path
            .to_str()
            .ok_or_else(|| internal("Invalid wiki staging path"))?;
        self.canonical
            .read(
                &[
                    "-c",
                    "protocol.file.allow=always",
                    "fetch",
                    "--no-tags",
                    "--no-write-fetch-head",
                    source,
                    "+refs/heads/main:refs/forge/wiki-prepared",
                ],
                1024,
            )
            .await?;
        tx.commit().await.map_err(internal)?;
        storage::publish(&self.canonical, Some(&head)).await
    }
}

struct Change<'a> {
    before: Option<&'a str>,
    after: Option<&'a str>,
}

async fn changes<'a>(repo: &Repo, sha: &str, diff: &'a [u8]) -> WebResult<Vec<Change<'a>>> {
    let mut fields = diff
        .strip_suffix(&[0])
        .unwrap_or(diff)
        .split(|b| *b == 0)
        .filter(|s| !s.is_empty());
    let mut changes = Vec::new();
    while let Some(code) = fields.next() {
        let name = next_path(&mut fields)?;
        let (before, after) = match code.first() {
            Some(b'D') => (Some(name), None),
            Some(b'A') => (None, Some(name)),
            Some(b'M' | b'T') => (Some(name), Some(name)),
            Some(b'R') => (Some(name), Some(next_path(&mut fields)?)),
            _ => return Err(bad_request("Unsupported wiki change")),
        };
        changes.push(Change { before, after });
        if changes.len() > 512 {
            return Err(bad_request("Wiki push exceeds the file limit"));
        }
    }
    // CE records path changes even if the rewritten content is too different for Git's
    // rename detection. Match only source removals and new files in this same commit.
    if changes.iter().any(|c| c.after == Some(storage::REDIRECTS)) {
        let redirects = storage::redirects(repo, sha).await?;
        let mut added = std::collections::HashMap::new();
        let mut deleted = std::collections::HashMap::new();
        for (i, c) in changes.iter().enumerate() {
            if let (None, Some((stem, _))) = (c.before, c.after.and_then(page_file)) {
                added.insert(stem, i);
            }
            if let (Some((stem, _)), None) = (c.before.and_then(page_file), c.after) {
                deleted.insert(stem, i);
            }
        }
        for (from, to) in redirects {
            if let (Some(&del), Some(add)) = (deleted.get(from.as_str()), added.remove(to.as_str()))
            {
                changes[add].before = changes[del].before.take();
            }
        }
        changes.retain(|c| c.before.is_some() || c.after.is_some());
    }
    Ok(changes)
}

fn next_path<'a>(fields: &mut impl Iterator<Item = &'a [u8]>) -> WebResult<&'a str> {
    let raw = fields
        .next()
        .ok_or_else(|| internal("Incomplete wiki change"))?;
    std::str::from_utf8(raw).map_err(|_| bad_request("Wiki paths require UTF-8"))
}

fn page_file(path: &str) -> Option<(&str, &'static str)> {
    if path.starts_with("uploads/") || path.split('/').any(|s| s.starts_with('.')) {
        return None;
    }
    let (stem, ext) = path.rsplit_once('.')?;
    let fmt = match ext {
        "md" | "markdown" => "markdown",
        "adoc" | "asciidoc" => "asciidoc",
        "rdoc" => "rdoc",
        "org" => "org",
        _ => return None,
    };
    Some((stem, fmt))
}
