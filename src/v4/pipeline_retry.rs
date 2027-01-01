use super::{
    bad_request, ci_jobs,
    input::NestedInput,
    job_variables,
    pipeline_cancel::{self, Target},
    pipeline_create, pipeline_variables, pipelines,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    ci::job_inputs,
    repository::Repo,
};
use axum::{
    Json,
    extract::{FromRequest, Path, Request, State},
    http::{HeaderMap, StatusCode, header},
};
use serde_json::Value;

#[derive(Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Options {
    #[serde(default)]
    inputs: job_inputs::Values,
}

pub(super) async fn job(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
    request: Request,
) -> Result<(StatusCode, Json<Value>), job_inputs::SetError> {
    let mut inputs = request
        .uri()
        .query()
        .map(query_inputs)
        .transpose()?
        .unwrap_or_default();
    if headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|n| n == "0")
    {
        let options = NestedInput::<Options>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid retry options"))?
            .0;
        inputs.extend(options.inputs);
    }
    let new_id = retry_job(
        &app,
        &project,
        id,
        &headers,
        Vec::new(),
        job_inputs::Overrides::rest(inputs),
    )
    .await?;
    Ok((
        StatusCode::CREATED,
        ci_jobs::one(&app, &project, new_id, &headers, true).await?,
    ))
}

fn query_inputs(query: &str) -> WebResult<job_inputs::Values> {
    let fragment = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(
            url::form_urlencoded::parse(query.as_bytes())
                .filter(|(key, _)| key == "inputs" || key.starts_with("inputs[")),
        )
        .finish();
    serde_qs::Config::new()
        .use_form_encoding(true)
        .max_depth(5)
        .deserialize_str::<Options>(&fragment)
        .map(|options| options.inputs)
        .map_err(|_| bad_request("Invalid retry inputs"))
}

pub(super) async fn retry_job(
    app: &App,
    project: &str,
    id: i64,
    headers: &HeaderMap,
    mut variables: Vec<pipeline_variables::Input>,
    inputs: job_inputs::Overrides,
) -> Result<i64, job_inputs::SetError> {
    let mut locked =
        pipeline_cancel::lock(app, project, headers, Target::RetryJob(id), false).await?;
    job_variables::validate(&mut locked, id, &mut variables).await?;
    let attempts = retry(
        app,
        &mut locked.tx,
        locked.project,
        locked.pipeline,
        &locked.actor,
        RetryOptions {
            automatic: false,
            job: Some(id),
            variables,
            inputs,
        },
    )
    .await?;
    let new_id = attempts
        .first()
        .ok_or(WebError(StatusCode::FORBIDDEN, "Job is not retryable"))?
        .id;
    locked.tx.commit().await.map_err(internal)?;
    Ok(new_id)
}

pub(super) async fn pipeline(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<(StatusCode, Json<Value>)> {
    let mut locked =
        pipeline_cancel::lock(&app, &project, &headers, Target::RetryPipeline(id), false).await?;
    let attempts = retry(
        &app,
        &mut locked.tx,
        locked.project,
        locked.pipeline,
        &locked.actor,
        RetryOptions::default(),
    )
    .await?;
    if !attempts.is_empty()
        && let Some((pipeline, bridge)) = locked.mirror_source
    {
        reset_source(&mut locked.tx, pipeline, bridge, id).await?;
    }
    locked.tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        pipelines::by_id(&app, locked.project, id).await?,
    ))
}

pub(super) struct MirrorSource {
    pub(super) repo: Repo,
    pipeline: i64,
    bridge: i64,
}

impl MirrorSource {
    pub(super) async fn find(app: &App, target: &Repo, pipeline: i64) -> WebResult<Option<Self>> {
        let source: Option<(i64, i64, i64)> = sqlx::query_as(
            "SELECT p.api_id, source.id, bridge.id FROM ci_jobs bridge
             JOIN ci_pipelines source ON source.id=bridge.pipeline_id
             JOIN forge_projects p ON p.id=source.project_id
             JOIN ci_pipelines child ON child.id=bridge.downstream_pipeline_id
             WHERE child.id=$1 AND child.project_id=$2 AND child.source='pipeline'
             AND source.project_id<>child.project_id AND bridge.bridge_strategy='mirror'
             AND bridge.status='failed' AND NOT bridge.retried AND NOT bridge.bridge_canceled",
        )
        .bind(pipeline)
        .bind(target.id)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?;
        let Some((project, source, bridge)) = source else {
            return Ok(None);
        };
        match super::repository_for(app, target.actor.clone(), &project.to_string()).await {
            Ok((_, repo)) if repo.permission >= Permission::Write => Ok(Some(Self {
                repo,
                pipeline: source,
                bridge,
            })),
            Ok(_) => Ok(None),
            Err(error) if error.0.is_client_error() => Ok(None),
            Err(error) => Err(error),
        }
    }

    pub(super) async fn lock(self, db: &mut sqlx::PgConnection) -> WebResult<Option<(i64, i64)>> {
        let permission = match crate::push_access::lock_level(
            db,
            self.repo.id,
            &self.repo.actor,
            self.repo.permission,
        )
        .await
        {
            Ok(permission) => permission,
            Err(error) if error.0.is_client_error() => return Ok(None),
            Err(error) => return Err(error),
        };
        let source: Option<(String, bool)> = sqlx::query_as(
            "SELECT branch,tag FROM ci_pipelines WHERE id=$1 AND project_id=$2 FOR UPDATE",
        )
        .bind(self.pipeline)
        .bind(self.repo.id)
        .fetch_optional(db)
        .await
        .map_err(internal)?;
        let Some((branch, tag)) = source else {
            return Ok(None);
        };
        Ok(
            pipeline_create::ref_allowed(&self.repo, &branch, tag, permission)
                .await?
                .then_some((self.pipeline, self.bridge)),
        )
    }
}

async fn reset_source(
    db: &mut sqlx::PgConnection,
    pipeline: i64,
    bridge: i64,
    target: i64,
) -> WebResult<()> {
    let stage: Option<i32> = sqlx::query_scalar(
        "UPDATE ci_jobs SET status='pending',pending_at=clock_timestamp(),finished_at=NULL,failure_reason=NULL
         WHERE id=$1 AND pipeline_id=$2 AND downstream_pipeline_id=$3
         AND bridge_strategy='mirror' AND status='failed' AND NOT retried AND NOT bridge_canceled
         RETURNING stage_index",
    )
    .bind(bridge)
    .bind(pipeline)
    .bind(target)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?;
    if let Some(stage) = stage {
        reset_skipped(db, pipeline, stage).await?;
        crate::ci::advance(db, pipeline).await.map_err(internal)?;
    }
    Ok(())
}

#[derive(sqlx::FromRow)]
struct Attempt {
    id: i64,
    stage: i32,
    source: i64,
    manual: bool,
}

#[derive(Default)]
struct RetryOptions {
    automatic: bool,
    job: Option<i64>,
    variables: Vec<pipeline_variables::Input>,
    inputs: job_inputs::Overrides,
}

pub(super) async fn retry_stop_action(
    app: &App,
    db: &mut sqlx::PgConnection,
    project: uuid::Uuid,
    pipeline: i64,
    id: i64,
    actor: &str,
) -> WebResult<Option<i64>> {
    let attempts = retry(
        app,
        db,
        project,
        pipeline,
        actor,
        RetryOptions {
            job: Some(id),
            ..RetryOptions::default()
        },
    )
    .await?;
    Ok(attempts.first().map(|attempt| attempt.id))
}

/// Called with the pipeline locked, before advancing past the failed attempt.
/// Keep the original execution identity, including for previously played jobs.
pub(super) async fn retry_failure(
    app: &App,
    db: &mut sqlx::PgConnection,
    pipeline: i64,
    id: i64,
) -> WebResult<bool> {
    let source: Option<(uuid::Uuid, String)> = sqlx::query_as(
        "SELECT c.project_id,coalesce(j.retry_actor,c.actor)
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
         WHERE c.id=$1 AND j.id=$2 AND j.status='failed' AND NOT j.retried
         AND j.retry_remaining>0 AND c.status NOT IN ('canceled','canceling')",
    )
    .bind(pipeline)
    .bind(id)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?;
    let Some((project, actor)) = source else {
        return Ok(false);
    };
    let attempts = retry(
        app,
        db,
        project,
        pipeline,
        &actor,
        RetryOptions {
            automatic: true,
            job: Some(id),
            ..RetryOptions::default()
        },
    )
    .await?;
    Ok(!attempts.is_empty())
}

async fn retry(
    app: &App,
    db: &mut sqlx::PgConnection,
    project: uuid::Uuid,
    pipeline: i64,
    actor: &str,
    options: RetryOptions,
) -> Result<Vec<Attempt>, job_inputs::SetError> {
    let RetryOptions {
        automatic,
        job,
        variables,
        inputs,
    } = options;
    // Old attempts retain immutable traces, credentials and artifacts. New rows start with fresh execution state.
    // A canceled manual gate without a pending timestamp has never been played.
    // Leave its actor unset on a pipeline retry so both schedulers await an explicit play.
    // Every replacement counts toward the job's retry limit. Only automatic retries
    // require a positive balance, so manual retries can continue at zero.
    let attempts:Vec<Attempt>=sqlx::query_as("WITH old AS (
        UPDATE ci_jobs SET retried=true WHERE pipeline_id=$1 AND NOT retried
        AND failure_reason IS DISTINCT FROM 'rules_parse_failure'
        AND NOT ci_job_has_outdated_deployment(id)
        AND (bridge_includes IS NULL OR status<>'failed' OR (
             failure_reason IS DISTINCT FROM 'pipeline_loop_detected'
             AND failure_reason IS DISTINCT FROM 'reached_max_descendant_pipelines_depth'))
        AND ($2::bigint IS NULL OR id=$2) AND (status IN ('failed','canceled','canceling') OR ($2 IS NOT NULL AND status='success'))
        RETURNING *), new AS (
        INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,artifact_paths,dependencies,yaml_variables,retry_actor,manual_job,allow_failure,image,needs,environment,bridge_includes,bridge_strategy,bridge_forward_yaml,bridge_forward_pipeline,cross_pipeline_needs,artifact_expire_in,artifact_access,environment_id,environment_auto_stop_seconds,timeout_seconds,node_index,node_total,delayed_seconds,artifact_dotenv_paths,allow_failure_exit_codes,run_when,job_input_spec,debug_trace_enabled,
            artifact_junit_paths,artifact_when,cache,artifact_codequality_paths,artifact_coverage_format,artifact_coverage_path,artifact_annotations_paths,pages_publish,resource_group_id,services,retry_remaining)
        SELECT pipeline_id,name,stage,stage_index,script,after_script,tags,'created',artifact_paths,dependencies,yaml_variables,
            CASE WHEN $2 IS NULL AND manual_job AND status='canceled' AND pending_at IS NULL THEN NULL ELSE $3 END,manual_job,
            allow_failure AND allow_failure_exit_codes IS NULL,image,needs,environment,bridge_includes,bridge_strategy,bridge_forward_yaml,bridge_forward_pipeline,cross_pipeline_needs,artifact_expire_in,artifact_access,environment_id,environment_auto_stop_seconds,timeout_seconds,node_index,node_total,delayed_seconds,artifact_dotenv_paths,allow_failure_exit_codes,run_when,job_input_spec,debug_trace_enabled,
            artifact_junit_paths,artifact_when,cache,artifact_codequality_paths,artifact_coverage_format,artifact_coverage_path,artifact_annotations_paths,pages_publish,resource_group_id,services,GREATEST(retry_remaining - 1, 0)
        FROM old ORDER BY stage_index,id RETURNING id,stage_index,name)
        SELECT new.id,new.stage_index AS stage,old.id AS source,
          old.manual_job AND old.bridge_includes IS NULL AS manual
        FROM new JOIN old USING (name) ORDER BY new.id")
        .bind(pipeline).bind(job).bind(actor).fetch_all(&mut *db).await.map_err(internal)?;
    let Some(first) = attempts.iter().map(|attempt| attempt.stage).min() else {
        return Ok(attempts);
    };
    for attempt in &attempts {
        job_inputs::copy(app, db, project, attempt.source, attempt.id).await?;
    }
    if let Some(attempt) = attempts.first().filter(|_| !inputs.is_empty()) {
        job_inputs::set(app, db, project, attempt.id, inputs).await?;
    }
    if let Some(attempt) = attempts.first().filter(|_| !variables.is_empty()) {
        job_variables::save(
            app,
            db,
            project,
            attempt.id,
            job_variables::values(variables),
        )
        .await?;
    } else {
        for attempt in attempts.iter().filter(|attempt| attempt.manual) {
            let inherited = job_variables::load(app, db, project, attempt.source).await?;
            job_variables::save(
                app,
                db,
                project,
                attempt.id,
                inherited
                    .into_iter()
                    .map(|value| (value.key, value.value, value.variable_type)),
            )
            .await?;
        }
    }
    if !automatic {
        reset_skipped(db, pipeline, first).await?;
    }
    // A single retry can be queued even when a peer in the same stage is still failed.
    let ids: Vec<i64> = attempts
        .iter()
        .filter(|attempt| attempt.stage == first)
        .map(|attempt| attempt.id)
        .collect();
    sqlx::query(
        "UPDATE ci_jobs SET status='pending',pending_at=clock_timestamp() WHERE id=ANY($1) AND needs IS NULL AND retry_actor IS NOT NULL",
    )
    .bind(ids)
    .execute(&mut *db)
    .await
    .map_err(internal)?;
    crate::ci::advance(db, pipeline).await.map_err(internal)?;
    Ok(attempts)
}

async fn reset_skipped(db: &mut sqlx::PgConnection, pipeline: i64, stage: i32) -> WebResult<()> {
    sqlx::query(
        "UPDATE ci_jobs SET status='created',pending_at=NULL,finished_at=NULL
         WHERE pipeline_id=$1 AND NOT retried AND status='skipped' AND stage_index>=$2",
    )
    .bind(pipeline)
    .bind(stage)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}
