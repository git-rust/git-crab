use super::{Environment, StopOutcome, locked_environment};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    repository::Repo,
    v4::{
        environment_access::Access, issues, job_play, lifecycle, pipeline_create, pipeline_retry,
    },
};
use axum::http::StatusCode;
use chrono::{DateTime, Utc};
use sqlx::{Acquire, PgConnection};
use uuid::Uuid;

#[derive(Clone, Copy)]
enum Cause<'a> {
    Request {
        token: &'a [u8; 32],
        force: bool,
    },
    Rest {
        access: &'a Access,
        path: &'a str,
        force: bool,
    },
    Automatic,
}

pub(super) async fn request(
    app: &App,
    repo: &Repo,
    number: i64,
    token: &[u8; 32],
    force: bool,
) -> WebResult<StopOutcome> {
    stop(app, repo, number, Cause::Request { token, force }).await
}

pub(super) async fn request_rest(
    app: &App,
    access: &Access,
    path: &str,
    number: i64,
    force: bool,
) -> WebResult<StopOutcome> {
    let ctx = &access.ctx;
    let repo = Repo::authorized(app, ctx.actor.clone(), ctx.project.id, ctx.permission)?;
    stop(
        app,
        &repo,
        number,
        Cause::Rest {
            access,
            path,
            force,
        },
    )
    .await
}

pub(super) async fn schedule(
    db: &mut PgConnection,
    project: Uuid,
    before: DateTime<Utc>,
) -> WebResult<()> {
    sqlx::query(
        "INSERT INTO ci_environment_stop_requests (environment_id)
         SELECT e.id FROM ci_environments e
         WHERE e.project_id=$1 AND e.state='available' AND e.updated_at<$2
           AND NOT EXISTS (
               SELECT FROM ci_deployment_details d
               WHERE d.project_id=e.project_id AND d.environment_id=e.id AND d.updated_at>=$2
           )
         ORDER BY e.id ON CONFLICT DO NOTHING",
    )
    .bind(project)
    .bind(before)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

pub(in crate::v4) async fn expire(app: &App) -> WebResult<()> {
    let expired: Vec<(Uuid, i64)> = sqlx::query_as(
        "SELECT due.project_id,due.id FROM (
             SELECT e.project_id,e.id,NULL::timestamptz AS at
             FROM ci_environment_stop_requests r JOIN ci_environments e ON e.id=r.environment_id
             UNION ALL
             SELECT e.project_id,e.id,e.auto_stop_at AS at FROM ci_environments e
             WHERE e.state='available' AND e.auto_stop_at<=now()
               AND (e.auto_stop_setting='always'
                    OR EXISTS(SELECT FROM ci_environment_stop_jobs j WHERE j.environment_id=e.id))
               AND NOT EXISTS(SELECT FROM ci_environment_stop_requests r WHERE r.environment_id=e.id)
         ) due JOIN forge_projects p ON p.id=due.project_id
         WHERE p.ready AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
         ORDER BY due.at NULLS FIRST,due.id LIMIT 100",
    )
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    for (project, environment) in expired {
        let repo = Repo::for_import(
            project,
            app.repos.join(format!("{project}.git")),
            String::new(),
        );
        if let Err(error) = stop(app, &repo, environment, Cause::Automatic).await
            && !matches!(error.0, StatusCode::FORBIDDEN | StatusCode::NOT_FOUND)
        {
            eprintln!(
                "CI environment {environment} expiration failed: {}",
                error.1
            );
        }
    }
    Ok(())
}

#[derive(Clone, PartialEq, Eq, sqlx::FromRow)]
struct Pipeline {
    pipeline_id: i64,
    branch: String,
    tag: bool,
}

#[derive(sqlx::FromRow)]
struct BranchStop {
    environment_id: i64,
    #[sqlx(flatten)]
    pipeline: Pipeline,
}

// A delayed push receipt must not stop an environment updated by a newer job.
const DELETED_BRANCH_ENVIRONMENT: &str = "e.project_id=$1 AND e.state='available'
    AND (e.last_ci_job_finished_at IS NULL OR e.last_ci_job_finished_at<=$3)
    AND EXISTS (
        SELECT FROM (
            SELECT d.ref,d.finished_at FROM ci_deployment_details d
            WHERE d.environment_id=e.id AND d.project_id=e.project_id AND d.status='success'
            ORDER BY d.finished_at DESC NULLS LAST,d.id DESC LIMIT 1
        ) latest WHERE latest.ref=$2 AND latest.finished_at<=$3
    )";

pub(crate) async fn stop_for_deleted_branch(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    actor: &str,
    branch: &str,
    deleted_at: DateTime<Utc>,
) -> WebResult<()> {
    let permission =
        match crate::push_access::lock_level(db, repo.id, actor, Permission::Manage).await {
            Ok(permission) => permission,
            Err(error) if error.0.is_client_error() => return Ok(()),
            Err(error) => return Err(error),
        };

    let actions: Vec<BranchStop> = sqlx::query_as(&format!(
        "SELECT DISTINCT e.id AS environment_id,s.pipeline_id,s.branch,s.tag
         FROM ci_environments e JOIN ci_environment_stop_jobs s ON s.environment_id=e.id
         WHERE {DELETED_BRANCH_ENVIRONMENT} ORDER BY s.pipeline_id,e.id",
    ))
    .bind(repo.id)
    .bind(branch)
    .bind(deleted_at)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;

    if !actions.is_empty() {
        // Runner publication takes pipeline locks before it updates environments.
        let pipelines: Vec<_> = actions
            .iter()
            .map(|action| action.pipeline.pipeline_id)
            .collect();
        sqlx::query(
            "SELECT id FROM ci_pipelines WHERE project_id=$1 AND id=ANY($2) ORDER BY id FOR UPDATE",
        )
        .bind(repo.id)
        .bind(&pipelines)
        .execute(&mut *db)
        .await
        .map_err(internal)?;
        for action in actions {
            let mut step = db.begin().await.map_err(internal)?;
            match queue_deleted_branch_action(
                app, &mut step, repo, permission, branch, deleted_at, action,
            )
            .await
            {
                Ok(()) => step.commit().await.map_err(internal)?,
                Err(error) if matches!(error.0, StatusCode::FORBIDDEN | StatusCode::NOT_FOUND) => {
                    step.rollback().await.map_err(internal)?;
                }
                Err(error) => return Err(error),
            }
        }
    }

    sqlx::query(&format!(
        "UPDATE ci_environments e SET state='stopped',auto_stop_at=NULL,updated_at=clock_timestamp()
         WHERE {DELETED_BRANCH_ENVIRONMENT} AND e.auto_stop_setting='always'
           AND NOT EXISTS (SELECT FROM ci_environment_stop_jobs s WHERE s.environment_id=e.id)",
    ))
    .bind(repo.id)
    .bind(branch)
    .bind(deleted_at)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn queue_deleted_branch_action(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    permission: Permission,
    branch: &str,
    deleted_at: DateTime<Utc>,
    action: BranchStop,
) -> WebResult<()> {
    let number = action.environment_id;
    let current = sqlx::query_scalar::<_, bool>(&format!(
        "SELECT true FROM ci_environments e WHERE {DELETED_BRANCH_ENVIRONMENT} AND e.id=$4 FOR UPDATE",
    ))
    .bind(repo.id)
    .bind(branch)
    .bind(deleted_at)
    .bind(number)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?;
    if current.is_none() || plan(db, repo.id, number).await?.as_ref() != Some(&action.pipeline) {
        return Ok(());
    }
    check_ref(repo, &action.pipeline, permission).await?;
    queue(app, db, repo, number, &action.pipeline).await?;
    change_state(db, repo.id, number, "stopping").await?;
    Ok(())
}

async fn plan(db: &mut PgConnection, project: Uuid, number: i64) -> WebResult<Option<Pipeline>> {
    sqlx::query_as("SELECT s.pipeline_id,s.branch,s.tag FROM ci_environment_stop_jobs s
        JOIN ci_pipelines p ON p.id=s.pipeline_id WHERE s.environment_id=$1 AND p.project_id=$2 LIMIT 1")
        .bind(number).bind(project).fetch_optional(db).await.map_err(internal)
}

pub(in crate::v4) async fn allowed(
    app: &App,
    repo: &Repo,
    number: i64,
    state: &str,
) -> WebResult<bool> {
    if repo.permission < Permission::Write {
        return Ok(false);
    }
    if state == "available" {
        let mut db = app.db.acquire().await.map_err(internal)?;
        if let Some(pipeline) = plan(&mut db, repo.id, number).await? {
            return pipeline_create::ref_allowed(
                repo,
                &pipeline.branch,
                pipeline.tag,
                repo.permission,
            )
            .await;
        }
    }
    Ok(true)
}

async fn stop(app: &App, repo: &Repo, number: i64, cause: Cause<'_>) -> WebResult<StopOutcome> {
    let _policy = pipeline_create::lock_policy(repo).await?;
    for _ in 0..4 {
        let mut db = app.db.begin().await.map_err(internal)?;
        let permission = match cause {
            Cause::Request { token, .. } => {
                let role =
                    crate::push_access::lock_level(&mut db, repo.id, &repo.actor, repo.permission)
                        .await?;
                crate::access::lock_token(&mut db, &repo.actor, token).await?;
                Some(role)
            }
            Cause::Rest { access, path, .. } => {
                Some(access.lock_scope(&mut db, path, Permission::Write).await?)
            }
            Cause::Automatic => {
                lifecycle::writable(&mut db, repo.id).await?;
                None
            }
        };

        // Runner publication takes the pipeline before the environment. Check
        // the candidate again after both locks in case another pipeline finished.
        let planned = plan(&mut db, repo.id, number).await?;
        if let Some(pipeline) = &planned {
            let present: bool = sqlx::query_scalar(
                "SELECT true FROM ci_pipelines WHERE id=$1 AND project_id=$2 FOR UPDATE",
            )
            .bind(pipeline.pipeline_id)
            .bind(repo.id)
            .fetch_optional(&mut *db)
            .await
            .map_err(internal)?
            .unwrap_or(false);
            if !present {
                continue;
            }
        }
        if let Cause::Rest { access, .. } = cause {
            access.lock_job(&mut db).await?;
        }
        let row = locked_environment(&mut db, repo.id, number).await?;
        let force = matches!(
            cause,
            Cause::Request { force: true, .. } | Cause::Rest { force: true, .. }
        );
        let requested = if matches!(cause, Cause::Automatic) {
            sqlx::query("DELETE FROM ci_environment_stop_requests WHERE environment_id=$1")
                .bind(number)
                .execute(&mut *db)
                .await
                .map_err(internal)?
                .rows_affected()
                != 0
        } else {
            false
        };
        if row.state == "stopped"
            || (row.state == "stopping" && !force)
            || (matches!(cause, Cause::Automatic)
                && !requested
                && !row.auto_stop_at.is_some_and(|time| time <= Utc::now()))
        {
            if requested {
                db.commit().await.map_err(internal)?;
            }
            return Ok(StopOutcome {
                environment: row,
                error: None,
                job: None,
            });
        }
        if planned != plan(&mut db, repo.id, number).await? {
            continue;
        }
        let mut job = None;
        let state = match planned {
            Some(pipeline) if row.state == "available" => {
                if let Some(permission) = permission {
                    check_ref(repo, &pipeline, permission).await?;
                }
                if force {
                    "stopped"
                } else {
                    if requested {
                        let mut step = db.begin().await.map_err(internal)?;
                        match queue(app, &mut step, repo, number, &pipeline).await {
                            Ok(id) => {
                                step.commit().await.map_err(internal)?;
                                job = id;
                            }
                            Err(error)
                                if matches!(
                                    error.0,
                                    StatusCode::FORBIDDEN | StatusCode::NOT_FOUND
                                ) =>
                            {
                                step.rollback().await.map_err(internal)?;
                                db.commit().await.map_err(internal)?;
                                return Err(error);
                            }
                            Err(error) => return Err(error),
                        }
                    } else {
                        job = queue(app, &mut db, repo, number, &pipeline).await?;
                    }
                    "stopping"
                }
            }
            _ if force || row.auto_stop_setting == "always" => "stopped",
            _ => {
                if requested {
                    db.commit().await.map_err(internal)?;
                }
                return Ok(StopOutcome {
                    environment: row,
                    error: Some(
                        "Attempted to stop the environment but failed to change the status",
                    ),
                    job: None,
                });
            }
        };
        let row = change_state(&mut db, repo.id, number, state).await?;
        db.commit().await.map_err(internal)?;
        return Ok(StopOutcome {
            environment: row,
            error: None,
            job,
        });
    }
    Err(WebError(
        StatusCode::CONFLICT,
        "Environment changed during stop",
    ))
}

async fn change_state(
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
    state: &str,
) -> WebResult<Environment> {
    sqlx::query_as(
        "UPDATE ci_environments SET state=$3,
            auto_stop_at=CASE WHEN $3='stopped' THEN NULL ELSE auto_stop_at END,
            updated_at=clock_timestamp()
         WHERE project_id=$1 AND id=$2 RETURNING *",
    )
    .bind(project)
    .bind(number)
    .bind(state)
    .fetch_one(db)
    .await
    .map_err(internal)
}

async fn check_ref(repo: &Repo, pipeline: &Pipeline, permission: Permission) -> WebResult<()> {
    if !pipeline_create::ref_allowed(repo, &pipeline.branch, pipeline.tag, permission).await? {
        return Err(issues::forbidden());
    }
    Ok(())
}

async fn queue(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    number: i64,
    pipeline: &Pipeline,
) -> WebResult<Option<i64>> {
    let actions: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT s.job_id,s.actor,j.status FROM ci_environment_stop_jobs s
         JOIN ci_jobs j ON j.id=s.job_id
         WHERE s.environment_id=$1 AND s.pipeline_id=$2 ORDER BY s.job_id",
    )
    .bind(number)
    .bind(pipeline.pipeline_id)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    let mut queued = Vec::new();
    for (id, actor, status) in actions {
        let permission =
            crate::push_access::lock_level(db, repo.id, &actor, Permission::Manage).await?;
        check_ref(repo, pipeline, permission).await?;
        let attempt = if status == "manual" {
            if !job_play::enqueue(db, pipeline.pipeline_id, id, &actor)
                .await
                .map_err(internal)?
            {
                return Err(WebError(
                    StatusCode::CONFLICT,
                    "Stop job changed while queuing",
                ));
            }
            Some(id)
        } else {
            pipeline_retry::retry_stop_action(app, db, repo.id, pipeline.pipeline_id, id, &actor)
                .await?
        };
        if let Some(attempt) = attempt {
            queued.push(attempt);
        }
    }
    crate::ci::advance(db, pipeline.pipeline_id)
        .await
        .map_err(internal)?;
    Ok(match queued.as_slice() {
        [id] => Some(*id),
        _ => None,
    })
}
