use super::{Pagination, bad_request, issues, profiles, refs, repository};
use crate::repository::Repo;
use crate::{
    App,
    access::{WebResult, internal, missing},
};
use axum::http::Uri;
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
};
use serde::Deserialize;
use serde_json::Value;
use sqlx::FromRow;
use std::collections::{BTreeSet, HashMap};

#[derive(FromRow)]
struct JobView {
    entity: Value,
    sha: String,
    actor: String,
    actor_id: i64,
    imported_history: bool,
}

enum JobFormat {
    Rest,
    Web,
}

impl JobFormat {
    fn order_tags(&self, imported: bool, entity: &mut Value) {
        // CE sorts Job.tag_list in REST only. Keep the stored order for the web UI.
        if imported
            && matches!(self, Self::Rest)
            && let Some(tags) = entity.get_mut("tag_list").and_then(Value::as_array_mut)
        {
            tags.sort_unstable_by(|a, b| a.as_str().cmp(&b.as_str()));
        }
    }
}

// Keep the archival inventory until collection. The legacy artifacts_file field only
// describes a ZIP that is still available under the member download retention rule.
const JOB_SELECT: &str = "SELECT c.sha,c.imported_history,coalesce(j.retry_actor,c.actor) actor,u.api_id actor_id,
        jsonb_build_object('id',j.id,'status',j.status,'stage',j.stage,'name',j.name,'ref',coalesce(c.merge_request_ref,c.branch),'tag',c.tag,
          'coverage',NULL,'created_at',j.created_at,'started_at',j.started_at,'finished_at',j.finished_at,'erased_at',j.erased_at,
          'duration',extract(epoch FROM (j.finished_at-j.started_at)),
          'queued_duration',CASE WHEN j.started_at IS NOT NULL THEN extract(epoch FROM (j.started_at-j.pending_at))
                                  WHEN c.imported_history THEN extract(epoch FROM (j.finished_at-j.pending_at))
                                  WHEN j.status='pending' THEN extract(epoch FROM (now()-j.pending_at)) END,
          'allow_failure',j.allow_failure,'tag_list',j.tags,'archived',false,
          'project',jsonb_build_object('ci_job_token_scope_enabled',false),
          'web_url',$1||p.owner||'/'||p.name||'/-/jobs/'||j.id,
          'pipeline',jsonb_build_object('id',c.id,'iid',c.iid,'project_id',p.api_id,'sha',c.sha,'ref',coalesce(c.merge_request_ref,c.branch),'status',c.status,'source',c.source,
            'created_at',c.created_at,'updated_at',c.updated_at,'web_url',$1||p.owner||'/'||p.name||'/-/pipelines/'||c.id),
           'artifacts',CASE WHEN a.job_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
              'file_type','archive','size',octet_length(a.data),'filename',a.filename,'file_format','zip')) END ||
            CASE WHEN junit.job_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
              'file_type','junit','size',octet_length(junit.data),'filename',junit.filename,'file_format','gzip')) END ||
            CASE WHEN d.job_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
              'file_type','dotenv','size',d.size,'filename',d.filename,'file_format','gzip')) END ||
            CASE WHEN codequality.job_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
              'file_type','codequality','size',octet_length(codequality.data),'filename',codequality.filename,'file_format','raw')) END ||
            CASE WHEN coverage.job_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
              'file_type',coverage.file_type,'size',octet_length(coverage.data),'filename',coverage.filename,'file_format','gzip')) END ||
            CASE WHEN annotations.job_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
              'file_type','annotations','size',octet_length(annotations.data),'filename',annotations.filename,'file_format','gzip')) END ||
            CASE WHEN octet_length(j.trace)>0 AND j.finished_at IS NOT NULL THEN
            jsonb_build_array(jsonb_build_object('file_type','trace','size',octet_length(j.trace),'filename','job.log','file_format','raw')) ELSE '[]'::jsonb END,
          'artifacts_expire_at',j.artifacts_expire_at,'runner',forge_runner_entity(r,$1)-'uuid',
          'runner_manager',CASE WHEN m.id IS NULL THEN NULL ELSE jsonb_build_object('id',m.id,'system_id',m.system_id,
            'version',m.version,'revision',m.revision,'platform',m.platform,'architecture',m.architecture,'created_at',m.first_seen_at,
            'contacted_at',m.contacted_at,'ip_address',host(m.ip_address),'status',CASE WHEN m.contacted_at>now()-interval '2 hours' THEN 'online' ELSE 'offline' END,
            'job_execution_status',CASE WHEN EXISTS(SELECT FROM ci_jobs x WHERE x.runner_id=m.runner_id AND x.manager_system_id=m.system_id AND x.status='running')
              THEN 'active' ELSE 'idle' END) END)
        || CASE WHEN a.job_id IS NOT NULL
            AND (a.expires_at<=statement_timestamp() AND j.finished_at IS NOT NULL
                AND forge_ci_artifacts_released(c.id)) IS NOT TRUE
           THEN jsonb_build_object('artifacts_file',jsonb_build_object('filename',a.filename,'size',octet_length(a.data))) ELSE '{}'::jsonb END
        || CASE WHEN j.failure_reason IS NOT NULL AND j.status='failed' THEN jsonb_build_object('failure_reason',j.failure_reason) ELSE '{}'::jsonb END
        || CASE WHEN j.bridge_includes IS NOT NULL THEN jsonb_build_object('downstream_pipeline', CASE WHEN downstream.id IS NOT NULL THEN
            jsonb_build_object('id',downstream.id,'iid',downstream.iid,'project_id',target.api_id,'sha',downstream.sha,'ref',coalesce(downstream.merge_request_ref,downstream.branch),
             'status',downstream.status,'source',downstream.source,'created_at',downstream.created_at,'updated_at',downstream.updated_at,
             'web_url',$1||target.owner||'/'||target.name||'/-/pipelines/'||downstream.id) END) ELSE '{}'::jsonb END entity
        FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id JOIN forge_projects p ON p.id=c.project_id JOIN accounts u ON u.username=coalesce(j.retry_actor,c.actor)
        LEFT JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='archive'
        LEFT JOIN ci_job_artifacts junit ON junit.job_id=j.id AND junit.file_type='junit'
        LEFT JOIN ci_job_dotenv_reports d ON d.job_id=j.id
        LEFT JOIN ci_job_artifacts codequality ON codequality.job_id=j.id AND codequality.file_type='codequality'
        LEFT JOIN ci_job_artifacts coverage ON coverage.job_id=j.id AND coverage.file_type=j.artifact_coverage_format
        LEFT JOIN ci_job_artifacts annotations ON annotations.job_id=j.id AND annotations.file_type='annotations'
        LEFT JOIN ci_project_runners r ON r.id=j.runner_id LEFT JOIN ci_runner_managers m ON m.runner_id=r.id AND m.system_id=j.manager_system_id
        LEFT JOIN ci_pipelines downstream ON downstream.id=j.downstream_pipeline_id
        LEFT JOIN forge_projects target ON target.id=downstream.project_id";

async fn entities(
    app: &App,
    repo: &Repo,
    jobs: Vec<JobView>,
    format: JobFormat,
) -> WebResult<Vec<Value>> {
    let ids: BTreeSet<_> = jobs.iter().map(|job| job.sha.clone()).collect();
    let commits = refs::commits(repo, &ids.into_iter().collect::<Vec<_>>()).await?;
    Ok(jobs
        .into_iter()
        .map(|job| {
            let mut entity = job.entity;
            format.order_tags(job.imported_history, &mut entity);
            entity["user"] = profiles::basic(app, job.actor_id, &job.actor);
            entity["commit"] = commits.get(&job.sha).cloned().unwrap_or(Value::Null);
            entity
        })
        .collect())
}

pub(super) async fn deployables(
    app: &App,
    db: &mut sqlx::PgConnection,
    repo: &Repo,
    ids: &[i64],
) -> WebResult<HashMap<i64, Value>> {
    by_ids(app, db, repo, ids, false).await
}

async fn by_ids(
    app: &App,
    db: &mut sqlx::PgConnection,
    repo: &Repo,
    ids: &[i64],
    include_bridges: bool,
) -> WebResult<HashMap<i64, Value>> {
    if ids.is_empty() {
        return Ok(HashMap::new());
    }
    let rows = sqlx::query_as(&format!(
        "{JOB_SELECT} WHERE j.id=ANY($2) AND c.project_id=$3 AND ($4 OR j.bridge_includes IS NULL)"
    ))
    .bind(app.origin.as_str())
    .bind(ids)
    .bind(repo.id)
    .bind(include_bridges)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    Ok(entities(app, repo, rows, JobFormat::Rest)
        .await?
        .into_iter()
        .filter_map(|job| job["id"].as_i64().map(|id| (id, job)))
        .collect())
}

pub(super) async fn resource_group_jobs(
    app: &App,
    db: &mut sqlx::PgConnection,
    repo: &Repo,
    ids: &[i64],
) -> WebResult<Vec<Value>> {
    // Bridge jobs can retain a resource too. Only return CE JobBasic fields,
    // keeping downstream, runner and artifact metadata out of the queue.
    let mut jobs = by_ids(app, db, repo, ids, true).await?;
    let mut ordered = Vec::with_capacity(ids.len());
    for id in ids {
        let mut job = jobs.remove(id).ok_or_else(missing)?;
        if let Value::Object(fields) = &mut job {
            fields.retain(|name, _| {
                matches!(
                    name.as_str(),
                    "id" | "status"
                        | "stage"
                        | "name"
                        | "ref"
                        | "tag"
                        | "coverage"
                        | "allow_failure"
                        | "created_at"
                        | "started_at"
                        | "finished_at"
                        | "erased_at"
                        | "duration"
                        | "queued_duration"
                        | "user"
                        | "commit"
                        | "pipeline"
                        | "web_url"
                        | "project"
                )
            });
        }
        ordered.push(job);
    }
    Ok(ordered)
}

pub(super) async fn detail(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    one(&app, &project, id, &headers, false).await
}

pub(super) async fn one(
    app: &App,
    project: &str,
    id: i64,
    headers: &HeaderMap,
    include_bridges: bool,
) -> WebResult<Json<Value>> {
    let (_, repo) = repository(app, headers, project).await?;
    load_job(app, &repo, id, include_bridges, JobFormat::Rest)
        .await
        .map(Json)
}

pub(super) async fn for_repo(
    app: &App,
    repo: &Repo,
    id: i64,
    include_bridges: bool,
) -> WebResult<Value> {
    load_job(app, repo, id, include_bridges, JobFormat::Web).await
}

async fn load_job(
    app: &App,
    repo: &Repo,
    id: i64,
    include_bridges: bool,
    format: JobFormat,
) -> WebResult<Value> {
    let job = sqlx::query_as(&format!(
        "{JOB_SELECT} WHERE j.id=$2 AND c.project_id=$3 AND ($4 OR j.bridge_includes IS NULL)"
    ))
    .bind(app.origin.as_str())
    .bind(id)
    .bind(repo.id)
    .bind(include_bridges)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    entities(app, repo, vec![job], format)
        .await?
        .pop()
        .ok_or_else(missing)
}

#[derive(Deserialize)]
pub(super) struct JobFilter {
    #[serde(flatten)]
    paging: Pagination,
    #[serde(default)]
    include_retried: bool,
    #[serde(rename = "ref")]
    branch: Option<String>,
}

fn status_filter(uri: &Uri) -> WebResult<Vec<String>> {
    let mut statuses = Vec::new();
    for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        if key == "scope"
            || key == "scope[]"
            || key
                .strip_prefix("scope[")
                .and_then(|k| k.strip_suffix(']'))
                .is_some_and(|k| k.parse::<usize>().is_ok())
        {
            if !matches!(
                value.as_ref(),
                "created"
                    | "waiting_for_resource"
                    | "preparing"
                    | "waiting_for_callback"
                    | "pending"
                    | "running"
                    | "success"
                    | "failed"
                    | "canceling"
                    | "canceled"
                    | "skipped"
                    | "manual"
                    | "scheduled"
            ) {
                return Err(bad_request("Invalid job status"));
            }
            statuses.push(value.into_owned());
        }
    }
    Ok(statuses)
}

pub(super) async fn project_list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<JobFilter>,
) -> WebResult<Response> {
    list(&app, &headers, &id, None, &uri, filter, false).await
}

pub(super) async fn pipeline_list(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<JobFilter>,
) -> WebResult<Response> {
    list(&app, &headers, &id, Some(number), &uri, filter, false).await
}

pub(super) async fn bridges(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<JobFilter>,
) -> WebResult<Response> {
    list(&app, &headers, &id, Some(number), &uri, filter, true).await
}

async fn list(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    pipeline: Option<i64>,
    uri: &Uri,
    filter: JobFilter,
    bridges: bool,
) -> WebResult<Response> {
    let (project, repo) = repository(app, headers, id).await?;
    let page = filter.paging.validate()?;
    let statuses = status_filter(uri)?;
    let mut tx = issues::snapshot(&app.db).await?;
    if let Some(pid) = pipeline {
        sqlx::query("SELECT id FROM ci_pipelines WHERE id=$1 AND project_id=$2")
            .bind(pid)
            .bind(project.id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    }
    const FILTER: &str = "WHERE c.project_id=$1 AND ($2::bigint IS NULL OR c.id=$2)
      AND ($2::bigint IS NULL OR $5 OR NOT j.retried) AND ($3::text IS NULL OR coalesce(c.merge_request_ref,c.branch)=$3) AND (cardinality($4::text[])=0 OR j.status=ANY($4))
      AND (j.bridge_includes IS NOT NULL)=$6";
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM ci_jobs j JOIN ci_pipelines c ON j.pipeline_id=c.id {FILTER}"
    ))
    .bind(project.id)
    .bind(pipeline)
    .bind(&filter.branch)
    .bind(&statuses)
    .bind(filter.include_retried)
    .bind(bridges)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let fields = JOB_SELECT.replace("$1", "$7");
    let jobs = sqlx::query_as(&format!(
        "{fields} {FILTER} ORDER BY j.id DESC LIMIT $8 OFFSET $9"
    ))
    .bind(project.id)
    .bind(pipeline)
    .bind(&filter.branch)
    .bind(&statuses)
    .bind(filter.include_retried)
    .bind(bridges)
    .bind(app.origin.as_str())
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        uri,
        entities(app, &repo, jobs, JobFormat::Rest).await?,
        total as u64,
    )
}

#[test]
fn only_imported_rest_jobs_sort_tags() {
    use serde_json::json;

    for (format, imported, expected) in [
        (JobFormat::Rest, true, ["A", "beta", "z"]),
        (JobFormat::Web, true, ["z", "A", "beta"]),
        (JobFormat::Rest, false, ["z", "A", "beta"]),
        (JobFormat::Web, false, ["z", "A", "beta"]),
    ] {
        let mut job = json!({"tag_list":["z","A","beta"],"tag":false});
        format.order_tags(imported, &mut job);
        assert_eq!(job, json!({"tag_list":expected,"tag":false}));
    }
}
