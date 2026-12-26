//! Durable same-project rebases. Compute against immutable objects and publish
//! only a single source ref through the normal guarded receive-pack path.
use super::{
    bad_request,
    input::Input,
    issues::forbidden,
    lifecycle,
    merge_requests::{self, locked_review},
    pipeline_create::lock_policy,
    refs::write,
    repository_for,
};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    protection::branches::Policy,
    repository::Repo,
    reviews,
};
use anyhow::{Result, ensure};
use axum::{
    Json,
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, StatusCode, header},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::time::Duration;
use uuid::Uuid;

mod replay;

#[derive(Default, Deserialize)]
pub(super) struct Options {
    #[serde(default, deserialize_with = "super::optional_boolean")]
    skip_ci: Option<bool>,
}

pub(super) async fn enqueue(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<Options>,
    request: Request,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (_, repo, digest) = write::writable(&app, &headers, &id).await?;
    let body = if headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|n| n == "0")
    {
        Input::<Options>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid rebase parameters"))?
            .0
    } else {
        Options::default()
    };
    if query.skip_ci.zip(body.skip_ci).is_some_and(|(a, b)| a != b) {
        return Err(bad_request("Conflicting skip_ci values"));
    }
    let skip_ci = query.skip_ci.or(body.skip_ci).unwrap_or_default();
    let row = merge_requests::find_row(&app, repo.id, iid).await?;
    if row.source_api_id.is_some() || row.historical {
        return Err(forbidden());
    }
    let _policy = lock_policy(&repo).await?;
    let (mut tx, review) = locked_review(&app, &repo, &row, &digest).await?;
    check_source(&repo, &review.source_branch)?;
    let status = row.status(&app, &repo).await?;
    if status.state != "open"
        || row.target_branch != review.target_branch
        || row.source_branch != review.source_branch
    {
        return Err(changed());
    }
    let tips = status.revisions.ok_or_else(forbidden)?;
    // A repeat while pending coalesces with the original snapshot, including
    // the original actor, authorization and CI choice.
    sqlx::query("INSERT INTO review_rebases(review_id,actor,token_digest,source_branch,target_branch,head_sha,base_sha,skip_ci)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
        ON CONFLICT(review_id) DO UPDATE SET queued_at=excluded.queued_at,completed_at=NULL,
        actor=excluded.actor,token_digest=excluded.token_digest,source_branch=excluded.source_branch,
        target_branch=excluded.target_branch,head_sha=excluded.head_sha,base_sha=excluded.base_sha,
        skip_ci=excluded.skip_ci,result_sha=NULL,failed=false WHERE review_rebases.completed_at IS NOT NULL")
        .bind(row.id).bind(&repo.actor).bind(digest.as_slice()).bind(review.source_branch)
        .bind(review.target_branch).bind(tips.head).bind(tips.base).bind(skip_ci)
        .execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"rebase_in_progress":true})),
    ))
}

fn check_source(repo: &Repo, branch: &str) -> WebResult<()> {
    if !Policy::load(&repo.path)
        .map_err(internal)?
        .can_rebase(branch.as_bytes(), repo.permission)
    {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Source branch cannot be force pushed",
        ));
    }
    Ok(())
}

pub(super) async fn status(app: &App, review: Uuid) -> WebResult<(bool, bool)> {
    Ok(
        sqlx::query_as("SELECT completed_at IS NULL,failed FROM review_rebases WHERE review_id=$1")
            .bind(review)
            .fetch_optional(&app.db)
            .await
            .map_err(internal)?
            .unwrap_or_default(),
    )
}

fn changed() -> WebError {
    WebError(StatusCode::CONFLICT, "Merge request changed before rebase")
}

#[derive(sqlx::FromRow)]
pub(super) struct Job {
    review_id: Uuid,
    project_id: Uuid,
    project_api_id: i64,
    iid: i64,
    actor: String,
    token_digest: Vec<u8>,
    source_branch: String,
    target_branch: String,
    base_sha: String,
    head_sha: String,
    result_sha: Option<String>,
    queued_at: DateTime<Utc>,
    skip_ci: bool,
}

impl Job {
    pub(super) fn configure(&self, command: &mut tokio::process::Command) {
        command
            .env(
                "FORGE_REBASE_TARGET",
                format!("refs/heads/{}", self.target_branch),
            )
            .env("FORGE_REBASE_BASE", &self.base_sha)
            .env("FORGE_REBASE_REVIEW", self.review_id.to_string());
        if self.skip_ci {
            command.env("FORGE_REBASE_SKIP_CI", "1");
        }
    }

    async fn publish(&self, app: &App) -> WebResult<()> {
        let token: [u8; 32] = self.token_digest.as_slice().try_into().map_err(internal)?;
        let (_, repo) =
            repository_for(app, self.actor.clone(), &self.project_api_id.to_string()).await?;
        if repo.id != self.project_id || repo.permission < crate::access::Permission::Write {
            return Err(forbidden());
        }
        let source = write::new_name(&repo, "refs/heads/", &self.source_branch).await?;
        let target = write::new_name(&repo, "refs/heads/", &self.target_branch).await?;
        let old = reviews::object(&repo, &source).await?.ok_or_else(missing)?;
        if self.result_sha.as_ref() == Some(&old) {
            // The process exited after receive-pack but before the SQL update.
            return Ok(());
        }
        if old != self.head_sha
            || reviews::object(&repo, &target).await?.as_ref() != Some(&self.base_sha)
        {
            return Err(changed());
        }
        let row = merge_requests::find_row(app, repo.id, self.iid).await?;
        if row.id != self.review_id || row.source_api_id.is_some() || row.historical {
            return Err(forbidden());
        }
        let (new, pack) = replay::prepare(app, &repo, self).await?;
        let _lifecycle = lifecycle::lock(app, repo.id, false).await?;
        let _policy = lock_policy(&repo).await?;
        let (tx, review) = locked_review(app, &repo, &row, &token).await?;
        if review.source_branch != self.source_branch || review.target_branch != self.target_branch
        {
            return Err(changed());
        }
        check_source(&repo, &self.source_branch)?;
        if old != new {
            // Persist the anticipated result separately before publishing, so
            // restart recovery can identify an already-applied update.
            let recorded=sqlx::query("UPDATE review_rebases SET result_sha=$2 WHERE review_id=$1 AND completed_at IS NULL AND queued_at=$3")
                .bind(self.review_id).bind(&new).bind(self.queued_at)
                .execute(&app.db).await.map_err(internal)?;
            if recorded.rows_affected() != 1 {
                return Err(changed());
            }
            write::publish_update(
                app,
                &repo,
                token,
                write::Update {
                    full: &source,
                    old: &old,
                    new: &new,
                    pack: &pack,
                },
                Some(self),
            )
            .await?;
        }
        tx.commit().await.map_err(internal)?;
        Ok(())
    }
}

// The Git child receives only trusted values from the server. Its parent
// holds the publication gate while this pre-receive check and source CAS run.
pub(crate) fn verify_target() -> Result<()> {
    let Some(target) = std::env::var_os("FORGE_REBASE_TARGET") else {
        return Ok(());
    };
    let target = target
        .into_string()
        .map_err(|_| anyhow::anyhow!("invalid rebase target"))?;
    let expected = std::env::var("FORGE_REBASE_BASE")?;
    let review = std::env::var("FORGE_REBASE_REVIEW")?.parse::<Uuid>()?;
    let refs = std::process::Command::new("git")
        .args([
            "for-each-ref",
            "--format=%(objectname) %(refname)",
            "--",
            &target,
            &format!("refs/forge/closed/{review}"),
            &format!("refs/forge/merged/{review}/head"),
        ])
        .output()?;
    ensure!(
        refs.status.success() && refs.stdout == format!("{expected} {target}\n").as_bytes(),
        "target or merge request state changed during rebase"
    );
    Ok(())
}

async fn process(app: &App) -> Result<bool> {
    let job:Option<Job>=sqlx::query_as("SELECT q.*,r.project_id,p.api_id AS project_api_id,r.iid
        FROM review_rebases q JOIN reviews r ON r.id=q.review_id JOIN projects p ON p.id=r.project_id
        WHERE q.completed_at IS NULL ORDER BY q.queued_at,q.review_id LIMIT 1")
        .fetch_optional(&app.db).await?;
    let Some(job) = job else {
        return Ok(false);
    };
    let failed = match job.publish(app).await {
        Ok(()) => {
            // A completed poll should already see the new version and CI state.
            crate::push_events::drain(app, job.project_id).await?;
            false
        }
        Err(WebError(StatusCode::SERVICE_UNAVAILABLE, _)) => return Ok(false),
        Err(_) => true,
    };
    sqlx::query(
        "UPDATE review_rebases SET token_digest=NULL,failed=$2,completed_at=clock_timestamp()
        WHERE review_id=$1 AND completed_at IS NULL AND queued_at=$3",
    )
    .bind(job.review_id)
    .bind(failed)
    .bind(job.queued_at)
    .execute(&app.db)
    .await?;
    Ok(true)
}

// One worker runs under the server's exclusive database and storage lease.
pub(crate) async fn worker(app: App) {
    loop {
        let cycle = process(&app).await;
        app.probe.workers.rebase.record(cycle.is_ok());
        match cycle {
            Ok(true) => continue,
            Ok(false) => {}
            Err(_) => eprintln!("merge request rebase queue unavailable"),
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}
