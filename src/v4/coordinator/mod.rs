pub(in crate::v4) mod artifacts;
pub(crate) use artifacts::validate_gzip_report;
pub(super) use artifacts::{ARCHIVE_READERS, MAX_ARCHIVE};
pub(in crate::v4) mod trace;

use super::{bad_request, input::Input, issues, runners};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
};
use axum::{
    Json, Router,
    extract::{ConnectInfo, Path, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, patch, post, put},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{FromRow, PgConnection};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(artifacts::routes())
        .route("/jobs/request", post(claim))
        .route("/jobs/{id}", put(update))
        .route("/jobs/{id}/trace", patch(trace::append))
        .route("/projects/{id}/jobs/{job}/trace", get(trace::read))
}

#[derive(FromRow)]
struct Assignment {
    resource_group_id: Option<i64>,
    id: i64,
    pipeline_id: i64,
    pipeline_iid: i64,
    project_uuid: Uuid,
    receipt: Uuid,
    project_id: i64,
    user_id: i64,
    namespace_id: i64,
    root_namespace_id: i64,
    project_name: String,
    owner: String,
    path: String,
    default_branch: String,
    actor: String,
    name: String,
    node_index: Option<i32>,
    node_total: i32,
    manual_job: bool,
    has_inputs: bool,
    return_exit_code: bool,
    stage: String,
    tags: Vec<String>,
    script: Vec<String>,
    after_script: Vec<String>,
    timeout_seconds: Option<i32>,
    project_build_timeout: Option<i32>,
    runner_maximum_timeout: Option<i32>,
    artifact_paths: Vec<String>,
    artifact_junit_paths: Vec<String>,
    artifact_dotenv_paths: Vec<String>,
    artifact_codequality_paths: Vec<String>,
    artifact_coverage_format: Option<String>,
    artifact_coverage_path: Option<String>,
    artifact_annotations_paths: Vec<String>,
    artifact_when: String,
    artifact_expire_in: Option<String>,
    cache: sqlx::types::Json<Vec<crate::ci::cache::Cache>>,
    ci_separated_caches: bool,
    jobs_cache_index: Option<i32>,
    maintainer_cache: bool,
    sha: String,
    before_sha: Option<String>,
    branch: String,
    source: String,
    merge_request_ref: Option<String>,
    merge_request_variables: Option<sqlx::types::Json<std::collections::BTreeMap<String, String>>>,
    open_merge_requests: Option<String>,
    schedule_id: Option<i64>,
    tag: bool,
    runner_uuid: Uuid,
    protected_ref: bool,
    image: Option<Value>,
    services: Value,
    environment: Option<sqlx::types::Json<crate::ci::environment::Environment>>,
    environment_id: Option<i64>,
    environment_slug: Option<String>,
    environment_url: Option<String>,
    environment_tier: Option<String>,
    yaml_variables: sqlx::types::Json<std::collections::BTreeMap<String, String>>,
    cross_pipeline_needs: sqlx::types::Json<Vec<crate::ci::needs::CrossPipeline>>,
}

impl Assignment {
    fn configured_timeout(&self) -> Option<i32> {
        let timeout = self.timeout_seconds.or(self.project_build_timeout);
        match self.runner_maximum_timeout {
            Some(cap) => Some(cap.min(timeout.unwrap_or(crate::ci::DEFAULT_JOB_TIMEOUT))),
            None => timeout,
        }
    }

    fn response(
        &self,
        app: &App,
        token: &str,
        integration_vars: Vec<Value>,
        runtime_vars: Vec<Value>,
        protected_cache: Option<bool>,
    ) -> WebResult<Value> {
        let full_path = format!("{}/{}", self.owner, self.path);
        let mut repo = app
            .origin
            .join(&format!("{full_path}.git"))
            .map_err(internal)?;
        repo.set_username("gitlab-ci-token")
            .map_err(|_| internal("invalid Git checkout URL"))?;
        repo.set_password(Some(token))
            .map_err(|_| internal("invalid Git checkout URL"))?;
        let before = self.before_sha.clone().unwrap_or_else(|| "0".repeat(40));
        let (ref_type, ref_variable, source_refspec) = if self.merge_request_ref.is_some() {
            ("branch", None, None)
        } else if self.tag {
            (
                "tag",
                Some("CI_COMMIT_TAG"),
                Some(format!("+refs/tags/{0}:refs/tags/{0}", self.branch)),
            )
        } else {
            (
                "branch",
                Some("CI_COMMIT_BRANCH"),
                Some(format!(
                    "+refs/heads/{0}:refs/remotes/origin/{0}",
                    self.branch
                )),
            )
        };
        // The CE Runner requests the immutable object ID. Public Git clients may
        // complete discovery anonymously even when they have checkout credentials.
        let refspec = format!("+{}:refs/forge-ci/current", self.sha);
        let refspecs = source_refspec
            .into_iter()
            .chain([
                refspec,
                "+refs/heads/*:refs/remotes/origin/*".into(),
                "+refs/tags/*:refs/tags/*".into(),
            ])
            .collect::<Vec<_>>();
        let configured = self.configured_timeout();
        let timeout = configured.unwrap_or(crate::ci::DEFAULT_JOB_TIMEOUT);
        let mut steps = vec![
            json!({"name":"script","script":self.script,"when":"on_success","allow_failure":false,"timeout":timeout}),
        ];
        if !self.after_script.is_empty() {
            let after_timeout = configured.unwrap_or(300);
            steps.push(json!({"name":"after_script","script":self.after_script,"when":"always","allow_failure":true,"timeout":after_timeout}));
        }
        let mut artifacts = Vec::new();
        if !self.artifact_paths.is_empty() {
            artifacts.push(json!({
                "name":"artifacts","paths":self.artifact_paths,"when":self.artifact_when,
                "artifact_type":"archive","artifact_format":"zip",
            }));
        }
        if !self.artifact_junit_paths.is_empty() {
            artifacts.push(json!({
                "name":"junit.xml","paths":self.artifact_junit_paths,"when":"always",
                "artifact_type":"junit","artifact_format":"gzip",
            }));
        }
        if !self.artifact_dotenv_paths.is_empty() {
            artifacts.push(json!({
                "name":".env","paths":self.artifact_dotenv_paths,"when":"always",
                "artifact_type":"dotenv","artifact_format":"gzip",
            }));
        }
        if !self.artifact_codequality_paths.is_empty() {
            artifacts.push(json!({
                "name":"gl-code-quality-report.json","paths":self.artifact_codequality_paths,
                "when":"always","artifact_type":"codequality","artifact_format":"raw",
            }));
        }
        if let Some((kind, path)) = self
            .artifact_coverage_format
            .as_ref()
            .zip(self.artifact_coverage_path.as_ref())
        {
            artifacts.push(json!({
                "name":format!("{kind}-coverage.xml"),"paths":[path],
                "when":"always","artifact_type":kind,"artifact_format":"gzip",
            }));
        }
        if !self.artifact_annotations_paths.is_empty() {
            artifacts.push(json!({
                "name":"gl-annotations.json","paths":self.artifact_annotations_paths,
                "when":"always","artifact_type":"annotations","artifact_format":"gzip",
            }));
        }
        if let Some(duration) = &self.artifact_expire_in {
            for artifact in &mut artifacts {
                artifact["expire_in"] = json!(duration);
            }
        }
        let mut vars = Vec::new();
        for (k, v) in [
            ("CI", "true".into()),
            ("GITLAB_CI", "true".into()),
            ("CI_PIPELINE_SOURCE", self.source.clone()),
            ("CI_PROJECT_ID", self.project_id.to_string()),
            ("CI_PROJECT_PATH", full_path.clone()),
            ("CI_PROJECT_NAME", self.path.clone()),
            ("CI_PROJECT_NAMESPACE", self.owner.clone()),
            ("CI_PROJECT_URL", format!("{}{full_path}", app.origin)),
            (
                "CI_SERVER_URL",
                app.origin.as_str().trim_end_matches('/').into(),
            ),
            ("CI_API_V4_URL", format!("{}api/v4", app.origin)),
            ("CI_COMMIT_SHA", self.sha.clone()),
            ("CI_COMMIT_SHORT_SHA", self.sha.chars().take(8).collect()),
            ("CI_COMMIT_REF_NAME", self.branch.clone()),
            ("CI_COMMIT_REF_SLUG", crate::ci::ref_slug(&self.branch)),
            ("CI_COMMIT_REF_PROTECTED", self.protected_ref.to_string()),
            ("CI_COMMIT_BEFORE_SHA", before.clone()),
            ("CI_DEFAULT_BRANCH", self.default_branch.clone()),
            ("CI_JOB_ID", self.id.to_string()),
            ("CI_JOB_NAME", self.name.clone()),
            (
                "CI_JOB_GROUP_NAME",
                crate::ci::parallel::group_name(&self.name).into(),
            ),
            ("CI_NODE_TOTAL", self.node_total.to_string()),
            ("CI_JOB_STAGE", self.stage.clone()),
            ("CI_PIPELINE_ID", self.pipeline_id.to_string()),
            ("CI_PIPELINE_IID", self.pipeline_iid.to_string()),
            ("GITLAB_USER_LOGIN", self.actor.clone()),
            ("CI_JOB_TOKEN", token.into()),
            ("CI_REPOSITORY_URL", repo.to_string()),
        ] {
            let private = matches!(k, "CI_JOB_TOKEN" | "CI_REPOSITORY_URL");
            vars.push(json!({"key":k,"value":v,"public":!private,"masked":private,"internal":true,"raw":true}));
        }
        if let Some(key) = ref_variable {
            vars.push(json!({"key":key,"value":self.branch,"public":true,"masked":false,"internal":true,"raw":true}));
        }
        if let Some(variables) = &self.merge_request_variables {
            vars.extend(variables.0.iter().map(|(key, value)| {
                json!({"key":key,"value":value,"public":true,"masked":false,"internal":true,"raw":true})
            }));
        }
        if let Some(value) = &self.open_merge_requests {
            vars.push(json!({"key":"CI_OPEN_MERGE_REQUESTS","value":value,"public":true,"masked":false,"internal":true,"raw":true}));
        }
        if let Some(index) = self.node_index {
            vars.push(json!({"key":"CI_NODE_INDEX","value":index.to_string(),"public":true,"masked":false,"internal":true,"raw":true}));
        }
        if self.manual_job {
            vars.push(json!({"key":"CI_JOB_MANUAL","value":"true","public":true,"masked":false,"internal":true,"raw":true}));
        }
        if let Some(registry) = &app.registry_public_url {
            let host = &registry[url::Position::BeforeHost..url::Position::AfterPort];
            let image = format!("{host}/{full_path}");
            for (key, value, private) in [
                ("CI_REGISTRY", host, false),
                ("CI_REGISTRY_IMAGE", image.as_str(), false),
                ("CI_REGISTRY_USER", "gitlab-ci-token", false),
                ("CI_REGISTRY_PASSWORD", token, true),
            ] {
                vars.push(json!({"key":key,"value":value,"public":!private,"masked":private,"internal":true,"raw":true}));
            }
        }
        if self.source == "trigger" {
            vars.push(json!({"key":"CI_PIPELINE_TRIGGERED","value":"true","public":true,"masked":false,"internal":true,"raw":true}));
        }
        if let Some(environment) = &self.environment {
            let environment_id = self.environment_id.map(|id| id.to_string());
            for (key, value) in [
                ("CI_ENVIRONMENT_NAME", Some(environment.name.as_str())),
                ("CI_ENVIRONMENT_ACTION", Some(environment.action.name())),
                ("CI_ENVIRONMENT_ID", environment_id.as_deref()),
                ("CI_ENVIRONMENT_SLUG", self.environment_slug.as_deref()),
                (
                    "CI_ENVIRONMENT_URL",
                    environment
                        .url
                        .as_deref()
                        .or(self.environment_url.as_deref()),
                ),
                (
                    "CI_ENVIRONMENT_TIER",
                    environment
                        .deployment_tier
                        .as_deref()
                        .or(self.environment_tier.as_deref()),
                ),
            ] {
                if let Some(value) = value {
                    vars.push(json!({"key":key,"value":value,"public":true,"masked":false,"internal":true,"raw":true}));
                }
            }
        }
        vars.extend(integration_vars);
        for (key, value) in &self.yaml_variables.0 {
            vars.push(json!({"key":key,"value":value,"public":true,"masked":false,"raw":false,"internal":false}));
        }
        vars.extend(runtime_vars);
        let cache: Vec<_> = self
            .cache
            .0
            .iter()
            .map(|cache| cache.for_runner(self.jobs_cache_index, protected_cache))
            .collect();
        let mut response = json!({"id":self.id,"token":token,"allow_git_fetch":true,
            "job_info":{"id":self.id,"name":self.name,"stage":self.stage,"pipeline_id":self.pipeline_id,
                "project_id":self.project_id,"project_name":self.project_name,"project_full_path":full_path,
                "namespace_id":self.namespace_id,"root_namespace_id":self.root_namespace_id,"tag_list":self.tags,"user_id":self.user_id},
            "git_info":{"repo_url":repo.as_str(),"ref":self.merge_request_ref.as_deref().unwrap_or(&self.branch),"sha":self.sha,"before_sha":before,"ref_type":ref_type,
                "refspecs":refspecs,"depth":0,"repo_object_format":"sha1"},
            "runner_info":{"uuid":self.runner_uuid,"timeout":timeout},"variables":vars,"steps":steps,"inputs":[],
            "features":{"trace_sections":true},
            "services":self.services,"artifacts":artifacts,"cache":cache,"dependencies":[],"credentials":[]});
        if self.return_exit_code {
            response["features"]["return_exit_code"] = json!(true);
        }
        if let Some(image) = &self.image {
            response["image"] = image.clone();
        }
        Ok(response)
    }
}

async fn claim(
    State(app): State<App>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    Input(input): Input<runners::Verification>,
) -> WebResult<Response> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    let runner = runners::contact(&mut tx, &input, peer.ip()).await?;
    // Lock the pipeline before a job in every transition. Other managers can claim independent pipelines.
    let pipeline:Option<i64>=sqlx::query_scalar("SELECT c.id FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id) JOIN ci_project_runners r ON r.project_id=c.project_id
        WHERE r.id=$1 AND NOT r.paused AND (r.access_level='not_protected' OR c.protected_ref)
        AND NOT EXISTS(SELECT FROM accounts WHERE username=c.actor AND blocked)
        AND c.status IN ('pending','running') AND EXISTS(
        SELECT FROM ci_jobs j WHERE j.pipeline_id=c.id AND j.status='pending' AND j.bridge_includes IS NULL AND j.tags<@r.tags AND ci_resource_available(j.resource_group_id,j.pipeline_id)
        AND NOT EXISTS(SELECT FROM accounts WHERE username=j.retry_actor AND blocked)
        AND (r.run_untagged OR cardinality(j.tags)>0)) ORDER BY c.id LIMIT 1 FOR UPDATE OF c SKIP LOCKED")
        .bind(runner).fetch_optional(&mut *tx).await.map_err(internal)?;
    let Some(pipeline) = pipeline else {
        tx.commit().await.map_err(internal)?;
        return Ok(StatusCode::NO_CONTENT.into_response());
    };
    let job:Option<Assignment>=sqlx::query_as("SELECT j.resource_group_id,j.id,c.id pipeline_id,c.iid pipeline_iid,p.id project_uuid,c.checkout_id receipt,c.source,c.merge_request_ref,c.merge_request_variables,c.open_merge_requests,c.schedule_id,c.tag,c.protected_ref,j.yaml_variables,j.cross_pipeline_needs,j.image,j.services,j.environment,p.api_id project_id,u.api_id user_id,
        e.id environment_id,e.slug environment_slug,e.external_url environment_url,e.tier environment_tier,
        j.node_index,j.node_total,j.manual_job,j.job_input_spec<>'[]'::jsonb AS has_inputs,
        coalesce(cardinality(j.allow_failure_exit_codes),0)>0 AS return_exit_code,
        n.id namespace_id,n.traversal_ids[1] root_namespace_id,coalesce(p.display_name,p.name) project_name,
        p.owner,p.name path,p.default_branch,coalesce(j.retry_actor,c.actor) actor,j.name,j.stage,j.tags,j.script,j.after_script,j.timeout_seconds,j.artifact_paths,j.artifact_junit_paths,j.artifact_when,j.artifact_expire_in,c.sha,c.before_sha,c.branch,r.uuid runner_uuid,r.maximum_timeout runner_maximum_timeout,p.build_timeout project_build_timeout,
        j.cache,j.artifact_dotenv_paths,j.artifact_codequality_paths,j.artifact_coverage_format,j.artifact_coverage_path,j.artifact_annotations_paths,p.ci_separated_caches,p.jobs_cache_index,CASE WHEN p.ci_separated_caches AND jsonb_array_length(j.cache)>0 THEN EXISTS (
            SELECT FROM project_access a WHERE a.id=p.id AND a.actor=u.username AND a.role IN ('owner','maintainer')
        ) ELSE false END maintainer_cache
        FROM ci_jobs j JOIN ci_pipelines c ON j.pipeline_id=c.id JOIN forge_projects p ON p.id=c.project_id JOIN accounts u ON u.username=coalesce(j.retry_actor,c.actor)
        JOIN namespaces n ON n.id=p.namespace_id JOIN ci_project_runners r ON r.id=$2
        LEFT JOIN ci_environments e ON e.id=j.environment_id AND e.project_id=c.project_id
        WHERE c.id=$1 AND j.status='pending' AND j.bridge_includes IS NULL AND j.tags<@r.tags AND ci_resource_available(j.resource_group_id,j.pipeline_id) AND NOT u.blocked
        AND (r.run_untagged OR cardinality(j.tags)>0) AND (r.access_level='not_protected' OR c.protected_ref)
        ORDER BY j.id LIMIT 1 FOR UPDATE OF j").bind(pipeline).bind(runner).fetch_optional(&mut *tx).await.map_err(internal)?;
    let Some(job) = job else {
        tx.commit().await.map_err(internal)?;
        return Ok(StatusCode::NO_CONTENT.into_response());
    };
    if !crate::ci::lock_resource(&mut tx, job.resource_group_id, pipeline)
        .await
        .map_err(internal)?
    {
        tx.commit().await.map_err(internal)?;
        return Ok(StatusCode::NO_CONTENT.into_response());
    }
    let token = format!(
        "glcbt-{}{}",
        Uuid::new_v4().simple(),
        Uuid::new_v4().simple()
    );
    // Pipelines created by an earlier server may still be pending after upgrade.
    let repo = crate::repository::Repo::for_import(
        job.project_uuid,
        app.repos.join(format!("{}.git", job.project_uuid)),
        job.actor.clone(),
    );
    crate::ci::retain(&repo, job.receipt, &job.sha)
        .await
        .map_err(internal)?;
    let scope = super::ci_variables::VariableScope {
        reference: &job.branch,
        tag: job.tag,
        protected_at_creation: job.protected_ref,
        environment: job.environment.as_ref().map(|scope| scope.name.as_str()),
    };
    let mut project_vars = super::ci_variables::for_runner(
        &app,
        &mut tx,
        &repo,
        job.pipeline_id,
        job.schedule_id,
        scope,
    )
    .await?;
    let protected_cache = if job.ci_separated_caches && !job.cache.0.is_empty() {
        Some(
            job.maintainer_cache
                || (job.protected_ref
                    && crate::ci::is_protected(&repo, &job.branch, job.tag).map_err(internal)?),
        )
    } else {
        None
    };
    if job.manual_job {
        let manual = super::job_variables::load(&app, &mut tx, job.project_uuid, job.id).await?;
        project_vars.extend(manual.into_iter().map(|variable| {
            json!({"key":variable.key,"value":variable.value,"public":true,"masked":false,
                "raw":false,"internal":false,"file":variable.variable_type=="file"})
        }));
    }
    let higher_priority = project_vars.len();
    let mut integration_vars =
        super::integrations::service::runner_variables(&app, &mut tx, &repo, scope).await?;
    super::pages::runner_variables(&app, &mut tx, job.project_uuid, &mut integration_vars).await?;
    let mut response = job.response(
        &app,
        &token,
        integration_vars,
        project_vars,
        protected_cache,
    )?;
    if job.has_inputs {
        response["inputs"] = json!(
            crate::ci::job_inputs::for_runner(&app, &mut tx, job.project_uuid, job.id).await?
        );
    }
    if !artifacts::grant_cross_pipeline(&mut tx, &job, &response["variables"]).await? {
        sqlx::query("UPDATE ci_jobs SET status='failed',failure_reason='missing_dependency_failure',finished_at=clock_timestamp() WHERE id=$1")
            .bind(job.id).execute(&mut *tx).await.map_err(internal)?;
        crate::ci::advance(&mut tx, pipeline)
            .await
            .map_err(internal)?;
        tx.commit().await.map_err(internal)?;
        return Ok(StatusCode::NO_CONTENT.into_response());
    }
    let reports =
        crate::ci::dotenv::dependency_values(&app, &mut tx, job.id, job.project_uuid).await?;
    let variables = response["variables"]
        .as_array_mut()
        .expect("runner response contains a variable array");
    let position = variables.len() - higher_priority;
    variables.splice(position..position, reports.into_iter().map(|(key,value)| {
        json!({"key":key,"value":value,"public":false,"masked":false,"raw":false,"internal":false})
    }));
    let debug = trace::debug_enabled(variables);
    response["dependencies"] = json!(artifacts::for_job(&mut tx, job.id, pipeline, &token).await?);
    sqlx::query("UPDATE ci_jobs SET status='running',runner_id=$2,manager_system_id=$3,started_at=claim.started_at,
        deadline_at=claim.started_at+make_interval(secs=>$6::integer),job_token_digest=$4,graceful_cancel=$5,
        debug_trace_enabled=debug_trace_enabled OR $7
        FROM (SELECT clock_timestamp() AS started_at) claim WHERE id=$1")
        .bind(job.id).bind(runner).bind(&input.system_id).bind(Sha256::digest(token.as_bytes()).as_slice()).bind(input.graceful_cancel())
        .bind(job.configured_timeout().unwrap_or(crate::ci::DEFAULT_JOB_TIMEOUT)).bind(debug)
        .execute(&mut *tx).await.map_err(internal)?;
    sqlx::query("UPDATE ci_pipelines SET status='running',updated_at=now() WHERE id=$1")
        .bind(pipeline)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        [(axum::http::header::CACHE_CONTROL, "no-store")],
        Json(response),
    )
        .into_response())
}

fn denied() -> WebError {
    WebError(StatusCode::FORBIDDEN, "Invalid or expired job credential")
}

#[derive(Deserialize)]
struct Update {
    token: String,
    state: Option<String>,
    failure_reason: Option<String>,
    exit_code: Option<i32>,
    checksum: Option<String>,
    output: Option<TraceInfo>,
}
#[derive(Default, Deserialize)]
struct TraceInfo {
    bytesize: Option<i64>,
    checksum: Option<String>,
}

// GitLab leaves five minutes for Runner to flush the trace and report the result
// after its executor reaches the job timeout. Resource access still uses deadline_at.
pub(super) const FINAL_UPDATE_GRACE_SECONDS: i32 = 300;

async fn update(
    State(app): State<App>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    Path(id): Path<i64>,
    Input(input): Input<Update>,
) -> WebResult<Response> {
    let target = input.state.as_deref().unwrap_or("running");
    if !matches!(target, "running" | "success" | "failed") {
        return Err(bad_request("Unsupported job state"));
    }
    let digest = Sha256::digest(input.token.as_bytes());
    // Polling may lock the manager before a pipeline, so renew contact outside the job transaction.
    runners::heartbeat_job(&app.db, id, digest.as_slice(), peer.ip()).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let pipeline: i64 = sqlx::query_scalar(
        "SELECT c.id FROM ci_pipelines c JOIN ci_jobs j ON j.pipeline_id=c.id
        WHERE j.id=$1 AND j.job_token_digest=$2
          AND j.deadline_at>now()-make_interval(secs=>$3::integer) FOR UPDATE OF c",
    )
    .bind(id)
    .bind(digest.as_slice())
    .bind(FINAL_UPDATE_GRACE_SECONDS)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(denied)?;
    let current: String = sqlx::query_scalar("SELECT status FROM ci_jobs WHERE id=$1 FOR UPDATE")
        .bind(id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    if !matches!(current.as_str(), "running" | "canceling") && current != target {
        return Err(denied());
    }
    let target = match (current.as_str(), target) {
        ("canceling", "running") => "canceling",
        ("canceling", _) => "canceled",
        (_, target) => target,
    };
    if matches!(current.as_str(), "running" | "canceling")
        && !matches!(target, "running" | "canceling")
    {
        let mut output = input.output.unwrap_or_default();
        output.checksum = output.checksum.or(input.checksum);
        if (output.bytesize.is_some() || output.checksum.is_some())
            && !trace::matches(&mut tx, id, output).await?
        {
            return Err(WebError(
                StatusCode::CONFLICT,
                "Trace has not been received completely",
            ));
        }
        let reason = input
            .failure_reason
            .filter(|s| s.len() <= 128 && !s.chars().any(char::is_control));
        sqlx::query("UPDATE ci_jobs SET status=$2,failure_reason=$3,finished_at=clock_timestamp(),
            allow_failure=allow_failure OR coalesce($2='failed' AND $4=ANY(allow_failure_exit_codes),false)
            WHERE id=$1")
            .bind(id).bind(target).bind(reason).bind(input.exit_code).execute(&mut *tx).await.map_err(internal)?;
        if target != "failed"
            || !super::pipeline_retry::retry_failure(&app, &mut tx, pipeline, id).await?
        {
            crate::ci::advance(&mut tx, pipeline)
                .await
                .map_err(internal)?;
        }
        if target == "success" {
            if app.pages.is_some() {
                super::pages::enqueue(&mut tx, id).await?;
            }
            crate::ci::deployments::publish(&mut tx, id)
                .await
                .map_err(internal)?;
        }
    }
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::OK, [("Job-Status", target)]).into_response())
}

/// A lost manager releases later stages once the final update window closes.
/// A Runner registration and its already-issued job credentials have separate lifetimes.
async fn expire(db: &sqlx::PgPool) -> WebResult<()> {
    loop {
        let mut tx = db.begin().await.map_err(internal)?;
        let pipeline:Option<i64>=sqlx::query_scalar("SELECT c.id FROM ci_pipelines c WHERE EXISTS(SELECT FROM ci_jobs j WHERE j.pipeline_id=c.id AND j.bridge_includes IS NULL AND j.status IN ('running','canceling')
            AND j.deadline_at<=now()-make_interval(secs=>$1::integer)) ORDER BY c.id LIMIT 1 FOR UPDATE OF c SKIP LOCKED")
            .bind(FINAL_UPDATE_GRACE_SECONDS)
            .fetch_optional(&mut *tx).await.map_err(internal)?;
        let Some(pipeline) = pipeline else {
            return Ok(());
        };
        let affected=sqlx::query("UPDATE ci_jobs SET status=CASE WHEN status='canceling' THEN 'canceled' ELSE 'failed' END,finished_at=now(),failure_reason=CASE WHEN status='canceling' THEN NULL ELSE 'job_execution_timeout' END
             WHERE pipeline_id=$1 AND bridge_includes IS NULL AND status IN ('running','canceling')
               AND deadline_at<=now()-make_interval(secs=>$2::integer)")
            .bind(pipeline).bind(FINAL_UPDATE_GRACE_SECONDS).execute(&mut *tx).await.map_err(internal)?.rows_affected();
        if affected > 0 {
            crate::ci::advance(&mut tx, pipeline)
                .await
                .map_err(internal)?;
        }
        tx.commit().await.map_err(internal)?;
    }
}
pub(crate) async fn worker(app: App) {
    tokio::spawn(super::pipelines::test_reports::history::worker(
        app.db.clone(),
    ));
    let db = &app.db;
    loop {
        let mut healthy = true;
        if let Err(err) = expire(db).await {
            healthy = false;
            eprintln!("CI expiration failed: {}", err.1);
        }
        if let Err(err) = artifacts::expire_archives(db).await {
            healthy = false;
            eprintln!("CI artifact expiration failed: {}", err.1);
        }
        if let Err(err) = super::pipelines::test_reports::history::expire(db).await {
            healthy = false;
            eprintln!("CI JUnit history expiration failed: {}", err.1);
        }
        if let Err(err) = super::environments::expire(&app).await {
            healthy = false;
            eprintln!("CI environment expiration failed: {}", err.1);
        }
        app.probe.workers.ci.record(healthy);
        tokio::time::sleep(std::time::Duration::from_secs(30)).await;
    }
}
