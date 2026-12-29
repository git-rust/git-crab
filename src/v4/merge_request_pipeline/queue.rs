use super::{
    INSUFFICIENT_PERMISSION, Revision, can_create_in_target, launch, load, may_create,
    target_readable,
};
use crate::{
    App,
    access::{Permission, WebResult, internal},
    ci::{TriggerResult, secrets::Scope},
    repository::Repo,
    v4::{pipeline_create, pipeline_variables},
};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use std::time::{Duration, Instant};
use uuid::Uuid;

const KEY: &str = "payload";
const NO_COMMITS: &str = "Cannot create a pipeline for this merge request: no commits to build.";

#[derive(Deserialize, Serialize)]
pub(super) struct Payload {
    pub variables: Vec<pipeline_variables::Input>,
    pub inputs: Option<yaml_serde::Mapping>,
}

pub(super) async fn enqueue(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    target: Uuid,
    revision: Revision<'_>,
    visible_in_merge_request: bool,
    payload: Payload,
) -> WebResult<Uuid> {
    let id = Uuid::new_v4();
    let payload = serde_json::to_string(&payload).map_err(internal)?;
    let payload = app
        .ci_key
        .seal(
            repo.id,
            KEY,
            Scope::MergeRequestPipelineRequest(id),
            &payload,
        )
        .map_err(internal)?;
    sqlx::query(
        "INSERT INTO ci_merge_request_pipeline_requests
        (id,project_id,target_project_id,merge_request_id,actor,branch,sha,payload,visible_in_merge_request)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
    )
    .bind(id)
    .bind(repo.id)
    .bind(target)
    .bind(revision.merge_request.id)
    .bind(&repo.actor)
    .bind(revision.branch)
    .bind(revision.head)
    .bind(payload)
    .bind(visible_in_merge_request)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(id)
}

pub(crate) async fn enqueue_automatic(
    db: &mut PgConnection,
    target: Uuid,
    review: Uuid,
    head: &str,
) -> WebResult<()> {
    sqlx::query("INSERT INTO ci_merge_request_pipeline_requests
        (id,project_id,target_project_id,merge_request_id,actor,branch,sha,visible_in_merge_request,user_initiated)
        SELECT $1,s.source_project_id,r.project_id,r.id,r.author,r.source_branch,$4,true,false
        FROM reviews r JOIN review_sources s ON s.review_id=r.id
        WHERE r.id=$2 AND r.project_id=$3 AND NOT s.detached")
        .bind(Uuid::new_v4()).bind(review).bind(target).bind(head).execute(db).await.map_err(internal)?;
    Ok(())
}

#[derive(sqlx::FromRow)]
struct Work {
    user_initiated: bool,
    target_project_id: Uuid,
    parent_fork_run: bool,
    merge_request_id: Uuid,
    branch: String,
    sha: String,
    payload: Option<Vec<u8>>,
}

async fn run(app: &App, id: Uuid, project: Uuid, actor: String) -> WebResult<()> {
    let repo = Repo::for_import(project, app.repos.join(format!("{project}.git")), actor);
    let _policy = pipeline_create::lock_policy(&repo).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let Some(work): Option<Work> = sqlx::query_as(
        "SELECT q.target_project_id,q.merge_request_id,q.branch,q.sha,q.payload,q.user_initiated,
            q.target_project_id=q.project_id AND EXISTS(SELECT FROM review_sources f
                WHERE f.review_id=q.merge_request_id AND f.source_project_id<>q.target_project_id) parent_fork_run
        FROM ci_merge_request_pipeline_requests q WHERE q.id=$1 AND q.finished_at IS NULL
        FOR UPDATE OF q SKIP LOCKED",
    )
    .bind(id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    else {
        return Ok(());
    };
    let outcome = finish(app, &mut tx, &repo, id, work).await;
    let (pipeline, error) = match outcome {
        Ok(TriggerResult::Started(pipeline)) => (Some(pipeline), None),
        Ok(TriggerResult::Invalid(message)) => (None, Some(message)),
        Ok(TriggerResult::Rejected(message)) => (None, Some(message.into())),
        Err(error) if error.0.is_client_error() => (None, Some(error.1.into())),
        Err(error) => return Err(error),
    };
    sqlx::query(
        "UPDATE ci_merge_request_pipeline_requests SET finished_at=clock_timestamp(),
        pipeline_id=$2,error=$3,payload=NULL WHERE id=$1",
    )
    .bind(id)
    .bind(pipeline)
    .bind(error)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(())
}

async fn finish(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    id: Uuid,
    work: Work,
) -> WebResult<TriggerResult> {
    let role =
        crate::push_access::lock_membership(db, repo.id, &repo.actor, Permission::Manage).await?;
    let allowed = if work.parent_fork_run {
        can_create_in_target(db, repo, role, &work.branch, true).await?
    } else {
        may_create(db, repo, role, Some(&work.branch)).await?
    };
    if !allowed || !target_readable(db, work.target_project_id, &repo.actor).await? {
        return Ok(TriggerResult::Rejected(INSUFFICIENT_PERMISSION));
    }
    crate::v4::lifecycle::writable(db, repo.id).await?;
    let repo = Repo::authorized(app, repo.actor.clone(), repo.id, role)?;
    let Some(merge_request) = load(
        app,
        db,
        &repo,
        work.target_project_id,
        work.merge_request_id,
        &work.sha,
        !work.user_initiated,
    )
    .await?
    else {
        return Ok(TriggerResult::Rejected(NO_COMMITS));
    };
    let Payload {
        mut variables,
        inputs,
    } = match work.payload {
        Some(payload) => {
            let payload = app
                .ci_key
                .open(
                    repo.id,
                    KEY,
                    Scope::MergeRequestPipelineRequest(id),
                    &payload,
                )
                .map_err(internal)?;
            serde_json::from_str(&payload).map_err(internal)?
        }
        None => Payload {
            variables: Vec::new(),
            inputs: None,
        },
    };
    pipeline_variables::validate(db, repo.id, role, &mut variables).await?;
    let overrides = pipeline_variables::for_rules(&variables);
    let result = launch(
        app,
        db,
        &repo,
        Revision {
            merge_request: &merge_request,
            branch: &work.branch,
            head: &work.sha,
        },
        &overrides,
        inputs.as_ref(),
    )
    .await?;
    if let TriggerResult::Started(pipeline) = result {
        pipeline_variables::save(&app.ci_key, db, repo.id, pipeline, variables).await?;
    }
    Ok(result)
}

#[derive(sqlx::FromRow)]
pub(in crate::v4) struct Request {
    pub id: Uuid,
    pub project_id: Uuid,
    pub user_initiated: bool,
    pub finished_at: Option<chrono::DateTime<chrono::Utc>>,
    pub pipeline_id: Option<i64>,
    pub error: Option<String>,
}

pub(in crate::v4) async fn visible(
    app: &App,
    project: Uuid,
    review: Option<Uuid>,
    request: Option<Uuid>,
) -> WebResult<Vec<Request>> {
    sqlx::query_as("SELECT id,project_id,user_initiated,finished_at,pipeline_id,error FROM ci_merge_request_pipeline_requests
       WHERE (($2::uuid IS NULL AND project_id=$1 AND NOT visible_in_merge_request)
          OR ($2::uuid IS NOT NULL AND target_project_id=$1 AND merge_request_id=$2 AND visible_in_merge_request))
         AND ($3::uuid IS NULL OR id=$3) AND (finished_at IS NULL OR finished_at>now()-interval '5 minutes')
       ORDER BY created_at DESC,id DESC LIMIT 100")
        .bind(project).bind(review).bind(request).fetch_all(&app.db).await.map_err(internal)
}

pub(crate) async fn worker(app: App) {
    let mut last_pruned = Instant::now();
    loop {
        let next: Result<Vec<(Uuid, Uuid, String)>, _> = sqlx::query_as(
            "SELECT id,project_id,actor FROM ci_merge_request_pipeline_requests
             WHERE finished_at IS NULL ORDER BY created_at,id LIMIT 32",
        )
        .fetch_all(&app.db)
        .await;
        let mut healthy = true;
        match next {
            Ok(requests) => {
                for (id, project, actor) in requests {
                    if let Err(error) = run(&app, id, project, actor).await {
                        healthy = false;
                        eprintln!("Merge request pipeline request {id}: {}", error.1);
                    }
                }
            }
            Err(error) => {
                healthy = false;
                eprintln!("Merge request pipeline requests: {error}");
            }
        }
        if last_pruned.elapsed() >= Duration::from_secs(60) {
            if let Err(error) = sqlx::query(
                "DELETE FROM ci_merge_request_pipeline_requests
                WHERE finished_at<=now()-interval '5 minutes'",
            )
            .execute(&app.db)
            .await
            {
                healthy = false;
                eprintln!("Expire merge request pipeline requests: {error}");
            }
            last_pruned = Instant::now();
        }
        app.probe.workers.ci_merge_request.record(healthy);
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}
