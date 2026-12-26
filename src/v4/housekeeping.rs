use super::{bad_request, groups, input::Input, issues};
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal},
};
use anyhow::{Context, Result, ensure};
use axum::{
    Json, Router,
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, StatusCode, header},
    routing::post,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs::{File, TryLockError},
    path::Path as FsPath,
    process::Stdio,
    time::Duration,
};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/housekeeping", post(start))
        .route("/projects/{id}/repository_size", post(recalculate))
}

pub(super) async fn statistics(app: &App, project: Uuid, actor: &str) -> WebResult<Value> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    crate::push_access::lock_membership(&mut tx, project, actor, crate::access::Permission::Read)
        .await?;
    let usage: Option<(i64,i64,i64,i64)> = sqlx::query_as(
        "SELECT repository_size,commit_count,lfs_objects_size,wiki_size FROM project_repository_usage WHERE project_id=$1")
        .bind(project).fetch_optional(&mut *tx).await.map_err(internal)?;
    if usage.is_none() {
        sqlx::query("INSERT INTO project_repository_tasks(project_id,kind) VALUES($1,'measure') ON CONFLICT DO NOTHING")
            .bind(project).execute(&mut *tx).await.map_err(internal)?;
    }
    let (repository, commits, lfs, wiki) = usage.unwrap_or_default();
    let (packages, artifacts, uploads): (i64, i64, i64) = sqlx::query_as(
        "SELECT (SELECT coalesce(sum(octet_length(f.data)),0) FROM generic_package_files f
         JOIN generic_packages p ON p.id=f.package_id WHERE p.project_id=$1),
         (SELECT coalesce(sum(octet_length(j.trace)::bigint+coalesce(
             (SELECT sum(octet_length(a.data)) FROM ci_job_artifacts a WHERE a.job_id=j.id),0)+coalesce(
             (SELECT d.size FROM ci_job_dotenv_reports d WHERE d.job_id=j.id),0)),0)::bigint
         FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id WHERE p.project_id=$1),
         (SELECT coalesce(sum(size),0)::bigint FROM project_uploads WHERE project_id=$1)")
        .bind(project).fetch_one(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(
        json!({"commit_count":commits,"repository_size":repository,"lfs_objects_size":lfs,
        "packages_size":packages,"job_artifacts_size":artifacts,"storage_size":repository+lfs+packages+artifacts+wiki+uploads,
        "wiki_size":wiki,"pipeline_artifacts_size":0,"snippets_size":0,"uploads_size":uploads,"container_registry_size":0}),
    )
}

#[derive(Default, Deserialize)]
struct Task {
    task: Option<String>,
}

async fn start(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(query): Query<Task>,
    req: Request,
) -> WebResult<(StatusCode, Json<Value>)> {
    let task = if headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|v| v == "0")
    {
        let Input(body) = Input::<Task>::from_request(req, &app)
            .await
            .map_err(|_| bad_request("Invalid housekeeping parameters"))?;
        body.task.or(query.task)
    } else {
        query.task
    };
    if task.as_deref().unwrap_or("eager") != "eager" {
        return Err(bad_request("Supported housekeeping task is eager"));
    }
    let job = schedule(&app, &headers, &id, true).await?;
    Ok((StatusCode::CREATED, Json(json!(job))))
}

async fn recalculate(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<(StatusCode, Json<bool>)> {
    schedule(&app, &headers, &id, false).await?;
    Ok((StatusCode::CREATED, Json(true)))
}

async fn schedule(app: &App, headers: &HeaderMap, id: &str, eager: bool) -> WebResult<String> {
    let actor = identify_v4(&app.db, headers).await?;
    let p = super::find_from(app, &actor, id, super::READABLE_PROJECTS).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let allowed:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_access WHERE id=$1 AND actor=$2 AND role IN ('owner','maintainer'))")
        .bind(p.id).bind(actor).fetch_one(&mut *tx).await.map_err(internal)?;
    if !allowed {
        return Err(issues::forbidden());
    }
    let job_id: String = if eager {
        sqlx::query_scalar("INSERT INTO project_repository_tasks(project_id,kind) VALUES($1,'eager') ON CONFLICT DO NOTHING RETURNING job_id")
            .bind(p.id).fetch_optional(&mut *tx).await.map_err(internal)?
            .ok_or(WebError(StatusCode::CONFLICT,"Housekeeping already scheduled"))?
    } else {
        sqlx::query_scalar("INSERT INTO project_repository_tasks(project_id,kind) VALUES($1,'measure') ON CONFLICT(project_id,kind)
           DO UPDATE SET due_at=now(),generation=project_repository_tasks.generation+1 RETURNING job_id")
           .bind(p.id).fetch_one(&mut *tx).await.map_err(internal)?
    };
    tx.commit().await.map_err(internal)?;
    Ok(job_id)
}

async fn git(path: &FsPath, args: &[&str]) -> Result<Vec<u8>> {
    let output = crate::projects::git()
        .current_dir(path)
        .args(args)
        .stdin(Stdio::null())
        .output()
        .await?;
    ensure!(
        output.status.success(),
        "Git maintenance command failed: {}",
        output.status
    );
    Ok(output.stdout)
}

async fn measure(path: &FsPath, eager: bool) -> Result<Option<(i64, i64, i64, i64)>> {
    let lock = File::open(path)?;
    match lock.try_lock() {
        Ok(()) => {}
        Err(TryLockError::WouldBlock) => return Ok(None),
        Err(TryLockError::Error(error)) => return Err(error.into()),
    }
    if eager {
        git(
            path,
            &[
                "-c",
                "gc.reflogExpire=never",
                "-c",
                "gc.reflogExpireUnreachable=never",
                "gc",
                "--no-prune",
                "--quiet",
            ],
        )
        .await?;
    }
    let size = git(path, &["rev-list", "--disk-usage", "--objects", "--all"]).await?;
    let head = crate::projects::git()
        .current_dir(path)
        .args(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
        .output()
        .await?;
    let commits = match head.status.code() {
        Some(0) => git(path, &["rev-list", "--count", "HEAD"]).await?,
        Some(1) => b"0".to_vec(),
        _ => anyhow::bail!("could not inspect default branch"),
    };
    let wiki = path.join("forge-wiki.git");
    let wiki_size = if wiki.join("HEAD").is_file() {
        let size = git(
            &wiki,
            &["rev-list", "--disk-usage", "--objects", "--branches"],
        )
        .await?;
        std::str::from_utf8(&size)?.trim().parse()?
    } else {
        0
    };
    let lfs = path.join("forge-lfs");
    let (_, bytes) =
        tokio::task::spawn_blocking(move || crate::lfs::audit::stored_objects(&lfs, false))
            .await??;
    Ok(Some((
        std::str::from_utf8(&size)?.trim().parse()?,
        std::str::from_utf8(&commits)?.trim().parse()?,
        i64::try_from(bytes)?,
        wiki_size,
    )))
}

async fn advance(app: &App) -> Result<()> {
    let candidates:Vec<(Uuid,String)>=sqlx::query_as("SELECT project_id,kind FROM project_repository_tasks WHERE due_at<=now() ORDER BY due_at LIMIT 16")
        .fetch_all(&app.db).await?;
    for (project, kind) in candidates {
        let mut tx = app.db.begin().await?;
        // Keep the job row writable by new pushes while Git holds the repository lock.
        let acquired:bool=sqlx::query_scalar("SELECT pg_try_advisory_xact_lock(hashtextextended('repository-usage:'||$1::uuid::text,0))").bind(project).fetch_one(&mut *tx).await?;
        if !acquired {
            continue;
        }
        let generation:Option<i64>=sqlx::query_scalar("SELECT generation FROM project_repository_tasks WHERE project_id=$1 AND kind=$2 AND due_at<=now()")
            .bind(project).bind(&kind).fetch_optional(&mut *tx).await?;
        let Some(generation) = generation else {
            continue;
        };
        let path = app.repos.join(format!("{project}.git"));
        let result =
            tokio::time::timeout(Duration::from_secs(600), measure(&path, kind == "eager"))
                .await
                .context("repository maintenance timed out")
                .and_then(|v| v);
        match result {
            Ok(Some((size, commits, lfs, wiki))) => {
                sqlx::query("INSERT INTO project_repository_usage(project_id,repository_size,commit_count,lfs_objects_size,wiki_size) VALUES($1,$2,$3,$4,$5)
                    ON CONFLICT(project_id) DO UPDATE SET repository_size=EXCLUDED.repository_size,commit_count=EXCLUDED.commit_count,
                    lfs_objects_size=EXCLUDED.lfs_objects_size,wiki_size=EXCLUDED.wiki_size,measured_at=now()")
                    .bind(project).bind(size).bind(commits).bind(lfs).bind(wiki).execute(&mut *tx).await?;
                sqlx::query("DELETE FROM project_repository_tasks WHERE project_id=$1 AND kind=$2 AND generation=$3")
                    .bind(project).bind(&kind).bind(generation).execute(&mut *tx).await?;
            }
            result => {
                let delay = if let Err(error) = result {
                    eprintln!("repository maintenance {project}: {error:#}");
                    30
                } else {
                    1
                };
                sqlx::query("UPDATE project_repository_tasks SET due_at=now()+$4*interval '1 second' WHERE project_id=$1 AND kind=$2 AND generation=$3")
                   .bind(project).bind(&kind).bind(generation).bind(f64::from(delay)).execute(&mut *tx).await?;
            }
        }
        tx.commit().await?;
    }
    Ok(())
}

pub(crate) async fn worker(app: App) {
    loop {
        if let Err(error) = app.probe.workers.housekeeping.observe(advance(&app).await) {
            eprintln!("repository maintenance queue: {error:#}");
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
}
