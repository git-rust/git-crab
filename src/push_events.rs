pub(crate) mod publication;
mod webhook;

use crate::{App, issue_closures, repository::Repo, reviews::push_options::Options};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::Acquire;
use std::{collections::BTreeSet, io, path::Path, time::Duration};
use tokio::io::{AsyncBufReadExt, BufReader};
use uuid::Uuid;

pub(crate) const PENDING: &str = "forge-pending-pushes";

pub(crate) fn retained_head(id: Uuid) -> String {
    format!("refs/forge/push-receipts/{id}")
}

#[derive(Serialize, Deserialize)]
struct Push {
    id: Uuid,
    actor: String,
    at: DateTime<Utc>,
    branch: String,
    default: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    initial_pending: bool,
    #[serde(default)]
    tag: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    tag_commit: Option<String>,
    #[serde(default)]
    protected: bool,
    before: Option<String>,
    after: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    retained: bool,
    // New topic branches count commits not yet in the default branch at push time.
    base: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    merge_request: Option<Options>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    skip_ci: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    suppress_pipelines: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    skip_ref_webhook: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    webhook_changes: Option<Vec<webhook::RefChange>>,
}

impl Push {
    fn git_commit(&self) -> Option<&str> {
        if self.tag {
            self.tag_commit.as_deref()
        } else {
            self.after.as_deref()
        }
    }

    async fn details(&self, repo: &Repo) -> Result<(i64, Option<String>, BTreeSet<i64>)> {
        let mut issues = BTreeSet::new();
        let Some(tip) = self.git_commit() else {
            return Ok((0, None, issues));
        };
        if self.tag {
            let (title, _) =
                tokio::time::timeout(Duration::from_secs(60), push_messages(repo, tip, false))
                    .await??;
            return Ok((1, Some(title), issues));
        }
        let range = self
            .base
            .as_ref()
            .map_or_else(|| tip.to_owned(), |base| format!("{base}..{tip}"));
        let count = repo
            .read(&["rev-list", "--count", &range, "--"], 128)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?;
        let count = std::str::from_utf8(&count)?.trim().parse::<i64>()?;
        if count == 0 {
            return Ok((0, None, issues));
        }
        // Use a streamed log so one large message cannot make the whole receipt unprocessable.
        let (title, references) = tokio::time::timeout(
            Duration::from_secs(60),
            push_messages(repo, &range, self.default),
        )
        .await??;
        issues.extend(references);
        Ok((count, Some(title), issues))
    }
}

fn commit_title(line: &[u8]) -> String {
    let decoded = String::from_utf8_lossy(line);
    let mut chars = decoded.trim().chars();
    let mut title: String = chars.by_ref().take(70).collect();
    if chars.next().is_some() {
        title = title.chars().take(67).collect();
        title.push_str("...");
    }
    title
}

async fn push_messages(repo: &Repo, range: &str, default: bool) -> Result<(String, BTreeSet<i64>)> {
    use std::process::Stdio;
    let mut child = crate::projects::git()
        .arg("--git-dir")
        .arg(&repo.path)
        .args([
            "log",
            if default { "-100" } else { "-1" },
            "-z",
            "--format=%B",
            range,
            "--",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let mut stream = BufReader::new(child.stdout.take().context("missing Git log output")?);
    let mut first = None;
    let mut issues = BTreeSet::new();
    let mut line = Vec::new();
    loop {
        let buf = stream.fill_buf().await?;
        if buf.is_empty() {
            break;
        }
        let end = buf.iter().position(|&b| b == b'\n' || b == 0);
        let bytes = end.unwrap_or(buf.len());
        // Closing clauses are single lines. Bound temporary memory on imported large commits.
        let available = (1024 * 1024usize).saturating_sub(line.len());
        line.extend_from_slice(&buf[..bytes.min(available)]);
        stream.consume(bytes + usize::from(end.is_some()));
        if end.is_some() {
            first.get_or_insert_with(|| commit_title(&line));
            if default {
                issues.extend(issue_closures::references(&String::from_utf8_lossy(&line)));
            }
            line.clear();
        }
    }
    ensure!(
        child.wait().await?.success(),
        "Git could not read pushed commits"
    );
    Ok((first.unwrap_or_default(), issues))
}

async fn process(app: &App, repo: &Repo, path: &Path, event: Push) -> Result<()> {
    let id = event.id;
    let deleted_ref = event.before.is_some() && event.after.is_none();
    let deleted_branch = !event.tag && deleted_ref;
    let deleted_tag = event.tag && !event.protected && deleted_ref;
    let tag_guard = if deleted_tag {
        let path = repo.path.clone();
        Some(
            tokio::task::spawn_blocking(move || {
                let dir = std::fs::File::open(path)?;
                dir.lock()?;
                Ok::<_, std::io::Error>(dir)
            })
            .await??,
        )
    } else {
        None
    };
    let _policy = if !event.tag && (deleted_branch || event.git_commit().is_some()) {
        Some(
            crate::v4::pipeline_create::lock_policy(repo)
                .await
                .map_err(|error| anyhow::anyhow!("lock branch policy: {}", error.1))?,
        )
    } else {
        None
    };
    let mut tx = app.db.begin().await?;
    if event.retained {
        sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 190))")
            .bind(id.to_string())
            .execute(&mut *tx)
            .await?;
        if sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT FROM push_events WHERE receipt=$1)")
            .bind(id)
            .fetch_one(&mut *tx)
            .await?
        {
            tx.commit().await?;
            return finish(repo, path, &event).await;
        }
    }
    let (count, title, issues) = event.details(repo).await?;
    let inserted=sqlx::query("INSERT INTO push_events(receipt,project_id,actor,created_at,branch,old_oid,new_oid,commit_count,commit_title,tag)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT(receipt) DO NOTHING")
        .bind(id).bind(repo.id).bind(&event.actor).bind(event.at).bind(&event.branch).bind(&event.before).bind(&event.after).bind(count).bind(title).bind(event.tag)
        .execute(&mut *tx).await?.rows_affected();
    if inserted != 0 {
        webhook::enqueue(app, &mut tx, repo, &event, count).await?;
    }
    let mut review_targets = Vec::new();
    if inserted != 0
        && !event.tag
        && let Some(head) = &event.after
    {
        if event.retained {
            review_targets = crate::review_sources::record_push(
                &mut tx,
                repo,
                &event.branch,
                head,
                id,
                event.at,
            )
            .await
            .map_err(|error| anyhow::anyhow!("record fork merge request diff: {}", error.1))?;
        }
        let local = crate::reviews::versions::source_pushed(
            &mut tx,
            repo,
            &event.branch,
            head,
            id,
            event.at,
        )
        .await
        .map_err(|error| anyhow::anyhow!("record merge request diff: {}", error.1))?;
        review_targets.extend(local.into_iter().map(|review| (repo.id, review)));
    }
    if inserted != 0
        && let Some(sha) = event.git_commit()
    {
        if !event.suppress_pipelines {
            crate::ci::on_push(
                app,
                &mut tx,
                repo,
                crate::ci::Revision {
                    name: &event.branch,
                    before: event.before.as_deref(),
                    sha,
                    actor: &event.actor,
                    tag: event.tag,
                    push_receipt: Some(id),
                    protected: event.protected,
                    merge_request: None,
                    open_merge_requests: None,
                },
                event.skip_ci,
                !review_targets.is_empty(),
            )
            .await?;
            if !event.tag {
                crate::v4::merge_request_pipeline::on_push(
                    app,
                    &mut tx,
                    repo,
                    id,
                    &event.actor,
                    &event.branch,
                    sha,
                )
                .await
                .map_err(|error| anyhow::anyhow!("create merge request pipeline: {}", error.1))?;
            }
        }
        if !event.tag {
            for (project, review) in review_targets {
                let target = Repo::for_import(
                    project,
                    app.repos.join(format!("{project}.git")),
                    event.actor.clone(),
                );
                crate::reviews::webhook::enqueue(
                    app,
                    &mut tx,
                    &target,
                    review,
                    &event.actor,
                    crate::reviews::webhook::Change::Push {
                        before: event.before.as_deref(),
                        head: sha,
                    },
                )
                .await
                .map_err(|error| anyhow::anyhow!("push merge request hook: {}", error.1))?;
            }
        }
    }
    let retired_release = if inserted != 0 && deleted_tag {
        let reference = format!("refs/tags/{}", event.branch);
        let (status, _) = repo
            .run(
                crate::projects::git(),
                &["show-ref", "--exists", &reference],
                128,
            )
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?;
        match status.code() {
            // A tag re-created before the receipt was processed may own a release again.
            Some(0) => None,
            Some(2) => {
                crate::v4::remove_for_deleted_tag(app, &mut tx, repo, &event.branch, event.at)
                    .await?
            }
            _ => anyhow::bail!("could not verify whether the deleted tag is still absent"),
        }
    } else {
        None
    };
    if inserted != 0 && deleted_branch {
        crate::reviews::source_deletion::close(
            app,
            &mut tx,
            repo,
            &event.actor,
            &event.branch,
            id,
            event.at,
        )
        .await
        .map_err(|error| anyhow::anyhow!("close merge request for deleted branch: {}", error.1))?;
        crate::v4::stop_for_deleted_branch(
            app,
            &mut tx,
            repo,
            &event.actor,
            &event.branch,
            event.at,
        )
        .await
        .map_err(|error| anyhow::anyhow!("stop environment for deleted branch: {}", error.1))?;
    }
    if inserted != 0
        && let (Some(options), Some(sha)) = (&event.merge_request, &event.after)
    {
        let mut step = tx.begin().await?;
        match options
            .apply(app, &mut step, repo.id, &event.actor, &event.branch, sha)
            .await
        {
            Ok(()) => step.commit().await?,
            Err(error) if error.0.is_client_error() => {
                step.rollback().await?;
                eprintln!(
                    "Merge request push option ignored for receipt {id}: {}",
                    error.1
                );
            }
            Err(error) => return Err(anyhow::anyhow!("merge request push option: {}", error.1)),
        }
    }
    if inserted != 0 && !issues.is_empty() {
        let numbers: Vec<_> = issues.into_iter().collect();
        let closed = sqlx::query_as(
            "WITH targets AS MATERIALIZED (
                SELECT id,updated_at FROM issues WHERE project_id=$3 AND iid=ANY($4)
                  AND forge_issues_available($3,$1)
                  AND NOT is_closed AND created_at <= $2
                  AND (last_state_change IS NULL OR last_state_change <= $2)
                ORDER BY id FOR UPDATE
             )
             UPDATE issues i SET is_closed=true,closed_by=$1,closed_at=$2,updated_at=GREATEST(i.updated_at,$2)
             FROM targets WHERE i.id=targets.id
             RETURNING i.iid,i.closed_by,targets.updated_at AS previous_updated_at",
        )
        .bind(&event.actor)
        .bind(event.at)
        .bind(repo.id)
        .bind(&numbers)
        .fetch_all(&mut *tx)
        .await?;
        crate::v4::issues::enqueue_closed(app, &mut tx, repo.id, closed)
            .await
            .map_err(|error| anyhow::anyhow!("push issue hook: {}", error.1))?;
    }
    tx.commit().await?;
    drop(tag_guard);
    if let Some(release) = retired_release {
        crate::v4::retire_release_pin(app, repo, release).await;
    }
    finish(repo, path, &event).await
}

async fn finish(repo: &Repo, path: &Path, event: &Push) -> Result<()> {
    if event.retained {
        let reference = retained_head(event.id);
        let (status, _) = repo
            .run(
                crate::projects::git(),
                &["update-ref", "-d", &reference],
                128,
            )
            .await
            .map_err(|error| anyhow::anyhow!("release pushed Git objects: {}", error.1))?;
        ensure!(status.success(), "could not release pushed Git objects");
    }
    match tokio::fs::remove_file(path).await {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        result => Ok(result?),
    }
}

pub async fn drain(app: &App, project: Uuid) -> Result<()> {
    let root = app.repos.join(format!("{project}.git"));
    publication::recover(&root).await?;
    let mut entries = match tokio::fs::read_dir(root.join(PENDING)).await {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        result => result?,
    };
    let repo = Repo::for_import(project, root, String::new());
    let mut pending = Vec::new();
    while let Some(entry) = entries.next_entry().await? {
        let Ok(id) = Uuid::parse_str(&entry.file_name().to_string_lossy()) else {
            continue;
        };
        let path = entry.path();
        let bytes = match tokio::fs::read(&path).await {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            result => result?,
        };
        let event: Push = serde_json::from_slice(&bytes)?;
        ensure!(event.id == id, "invalid push receipt");
        pending.push((event, path));
    }
    // Replayed create and edit instructions must retain push order after a restart.
    pending.sort_unstable_by_key(|(event, _)| (event.at, event.id));
    let initializes_default = pending.iter().any(|(event, _)| {
        event.initial_pending && !event.tag && event.before.is_none() && event.after.is_some()
    });
    if initializes_default
        && let Some(branch) =
            crate::protection::branches::finish_initial_default(app, &repo).await?
    {
        for (event, _) in &mut pending {
            if event.initial_pending && !event.tag {
                event.default = event.branch == branch;
                if event.default {
                    event.protected = true;
                    event.base = event.before.clone();
                }
            }
        }
    }
    for (event, path) in pending {
        let id = event.id;
        process(app, &repo, &path, event)
            .await
            .with_context(|| format!("process push {id}"))?;
    }
    Ok(())
}

pub async fn recover(app: &App) -> Result<()> {
    let result = recover_projects(app).await;
    app.probe.workers.push.record(matches!(result, Ok(true)));
    result.map(|_| ())
}

async fn recover_projects(app: &App) -> Result<bool> {
    let mut healthy = true;
    let mut roots = tokio::fs::read_dir(&*app.repos).await?;
    while let Some(entry) = roots.next_entry().await? {
        let name = entry.file_name();
        let Some(id) = name
            .to_str()
            .and_then(|n| n.strip_suffix(".git"))
            .and_then(|s| Uuid::parse_str(s).ok())
        else {
            continue;
        };
        if let Err(error) = crate::default_branch::recover_project(app, id).await {
            healthy = false;
            eprintln!("project {id} default branch recovery: {error:#}");
        }
        if let Err(error) = drain(app, id).await {
            healthy = false;
            eprintln!("project {id} pending pushes: {error:#}");
        }
    }
    Ok(healthy)
}

pub async fn worker(app: App) {
    loop {
        tokio::time::sleep(Duration::from_secs(60)).await;
        if let Err(error) = recover(&app).await {
            eprintln!("pending push recovery: {error:#}");
        }
    }
}
