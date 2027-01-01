use super::{Pagination, bad_request, ci_jobs, issues, repository, tree};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::{get, put},
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;

mod resource_groups;
pub(in crate::v4) mod test_reports;

pub(super) const SAME_PROJECT_CHILD_PIPELINE: &str = "
    SELECT child.id,child.child_depth FROM hierarchy parent
    JOIN ci_jobs bridge ON bridge.pipeline_id=parent.id AND NOT bridge.retried
    JOIN ci_pipelines child ON child.id=bridge.downstream_pipeline_id
    WHERE child.project_id=$1 AND child.child_depth=parent.child_depth+1";

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(resource_groups::routes())
        .route("/projects/{id}/pipelines", get(list))
        .route("/projects/{id}/pipelines/latest", get(latest))
        .route("/projects/{id}/pipelines/{number}/metadata", put(metadata))
        .route(
            "/projects/{id}/pipelines/{number}/variables",
            get(super::pipeline_variables::list),
        )
        .route(
            "/projects/{id}/pipelines/{number}",
            get(detail).delete(remove),
        )
        .route(
            "/projects/{id}/pipelines/{number}/test_report",
            get(test_reports::detail),
        )
        .route(
            "/projects/{id}/pipelines/{number}/test_report_summary",
            get(test_reports::summary),
        )
        .route("/projects/{id}/jobs", get(ci_jobs::project_list))
        .route(
            "/projects/{id}/pipelines/{number}/jobs",
            get(ci_jobs::pipeline_list),
        )
        .route(
            "/projects/{id}/pipelines/{number}/bridges",
            get(ci_jobs::bridges),
        )
        .route(
            "/projects/{id}/pipelines/{number}/trigger_jobs",
            get(ci_jobs::bridges),
        )
}

#[derive(sqlx::FromRow, Serialize)]
struct StageJob {
    id: i64,
    name: String,
    stage: String,
    status: String,
    allow_failure: bool,
    playable: bool,
    scheduled_at: Option<DateTime<Utc>>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    external: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    target_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    description: Option<String>,
    #[serde(skip)]
    cross_project: bool,
}

#[derive(Serialize)]
struct PipelineStages {
    can_manage: bool,
    status: String,
    jobs: Vec<StageJob>,
}

pub(crate) async fn stage_jobs(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<Response> {
    use axum::{http::header, response::IntoResponse};

    let (project, repo) = repository(&app, &headers, &id).await?;
    super::ci_visibility::existing_reader(&app.db, &project).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let (branch, is_tag, status): (String, bool, String) =
        sqlx::query_as("SELECT branch,tag,status FROM ci_pipelines WHERE id=$1 AND project_id=$2")
            .bind(number)
            .bind(project.id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    let mut jobs: Vec<StageJob> = sqlx::query_as(
        "SELECT id,name,stage,status,allow_failure,scheduled_at,target_url,description,
           EXISTS(SELECT FROM ci_external_statuses e WHERE e.id=s.id) AS external,
           coalesce(jsonb_typeof(bridge_includes)='object',false) AS cross_project,
           (status IN ('manual','scheduled') AND downstream_pipeline_id IS NULL
            AND NOT ci_job_has_outdated_deployment(id)) AS playable FROM ci_commit_statuses s
         WHERE pipeline_id=$1 AND NOT retried ORDER BY stage_index,id",
    )
    .bind(number)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let can_manage = repo.permission >= Permission::Write
        && super::pipeline_create::ref_allowed(&repo, &branch, is_tag, repo.permission).await?;
    for job in jobs
        .iter_mut()
        .filter(|job| can_manage && job.playable && job.cross_project)
    {
        job.playable = crate::ci::children::manual_bridge_can_play(
            &app,
            &mut tx,
            project.id,
            number,
            job.id,
            &repo.actor,
        )
        .await?;
    }
    tx.commit().await.map_err(internal)?;
    Ok((
        [(header::CACHE_CONTROL, "no-store")],
        Json(PipelineStages {
            can_manage,
            status,
            jobs,
        }),
    )
        .into_response())
}

pub(crate) async fn index_page(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    web_page(&app, &headers, &owner, &name, "pipelines", None, &uri).await
}

pub(crate) async fn web_page(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    kind: &str,
    number: Option<i64>,
    uri: &axum::http::Uri,
) -> WebResult<Response> {
    use axum::response::{IntoResponse, Redirect};

    let ctx = issues::Context::load(app, headers, &format!("{owner}/{name}")).await?;
    let is_new = kind == "new-pipeline";
    let kind = if is_new { "pipelines" } else { kind };
    let creation = if is_new {
        Some(
            super::pipeline_create::creation_policy(&app.db, ctx.project.id, ctx.permission)
                .await?,
        )
    } else {
        None
    };
    if let Some(id) = number {
        let lookup = match kind {
            "pipelines" => {
                "SELECT EXISTS(SELECT 1 FROM ci_pipelines WHERE project_id=$1 AND id=$2)"
            }
            "jobs" => {
                "SELECT EXISTS(SELECT 1 FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id WHERE p.project_id=$1 AND j.id=$2)"
            }
            _ => return Err(missing()),
        };
        let exists: bool = sqlx::query_scalar(lookup)
            .bind(ctx.project.id)
            .bind(id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
        if !exists {
            return Err(missing());
        }
    }
    if ctx.project.owner == owner {
        if kind == "pipelines" && !is_new && number.is_none() {
            return super::web_repository::stock_pipeline::index(app, headers, &ctx, uri).await;
        }
        if let Some(role) = creation
            && super::web_repository::stock_pipeline::new_enabled(app)
        {
            return super::web_repository::stock_pipeline::new_page(app, headers, &ctx, uri, role)
                .await;
        }
        return Err(missing());
    }
    let mut url = app.origin.clone();
    {
        let mut path = url
            .path_segments_mut()
            .map_err(|_| internal("Invalid project URL"))?;
        path.clear()
            .extend(ctx.project.owner.split('/'))
            .extend([name, "-", kind])
            .extend(number.map(|id| id.to_string()));
        if is_new {
            path.push("new");
        }
    }
    url.set_query(uri.query());
    Ok(Redirect::temporary(url.as_str()).into_response())
}

pub(super) const PIPELINE:&str="jsonb_build_object('id',c.id,'iid',c.iid,'project_id',p.api_id,'sha',c.sha,'ref',coalesce(c.merge_request_ref,c.branch),
    'status',c.status,'source',c.source,'created_at',c.created_at,'updated_at',c.updated_at,'name',c.name,
    'web_url',$1||p.owner||'/'||p.name||'/-/pipelines/'||c.id)";

pub(super) async fn last_for_commit(app: &App, project: uuid::Uuid, sha: &str) -> WebResult<Value> {
    let row = sqlx::query_scalar(&format!(
        "SELECT ({PIPELINE})-'name' FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id
        WHERE c.project_id=$2 AND c.sha=$3 AND c.source<>'parent_pipeline' ORDER BY c.id DESC LIMIT 1"
    ))
    .bind(app.origin.as_str())
    .bind(project)
    .bind(sha)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    Ok(row.unwrap_or(Value::Null))
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    paging: Pagination,
    #[serde(rename = "ref")]
    branch: Option<String>,
    sha: Option<String>,
    source: Option<String>,
    status: Option<String>,
    ids: Option<String>,
    iids: Option<String>,
    username: Option<String>,
    name: Option<String>,
    scope: Option<String>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    yaml_errors: Option<bool>,
    created_before: Option<DateTime<Utc>>,
    created_after: Option<DateTime<Utc>>,
    updated_before: Option<DateTime<Utc>>,
    updated_after: Option<DateTime<Utc>>,
    order_by: Option<String>,
    sort: Option<String>,
}

fn pipeline_numbers(ids: Option<&str>) -> WebResult<Option<Vec<i64>>> {
    ids.map(|ids| {
        ids.split(',')
            .map(|value| {
                value
                    .trim()
                    .parse::<i64>()
                    .map_err(|_| bad_request("Invalid pipeline ID"))
            })
            .collect()
    })
    .transpose()
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let ctx = issues::Context::load(&app, &headers, &id).await?;
    super::ci_visibility::existing_reader(&app.db, &ctx.project).await?;
    let page = q.paging.validate()?;
    let sort = issues::direction(q.sort.as_deref())?;
    let order = match q.order_by.as_deref().unwrap_or("id") {
        "id" => format!("c.id {sort}"),
        "ref" => format!("coalesce(c.merge_request_ref,c.branch) {sort}, c.id {sort}"),
        "updated_at" => format!("c.updated_at {sort}, c.id {sort}"),
        "status" => format!("c.status {sort}, c.id {sort}"),
        "user_id" => format!("actor.api_id {sort}, c.id {sort}"),
        _ => return Err(bad_request("Invalid pipeline order")),
    };
    let extra = match q.scope.as_deref() {
        None | Some("all") => "TRUE",
        Some("running") => "c.status='running'",
        Some("pending") => "c.status='pending'",
        Some("finished") => "c.status IN ('success','warning','failed','canceled','skipped')",
        Some("branches") => "NOT c.tag AND c.merge_request_ref IS NULL",
        Some("tags") => "c.tag",
        _ => return Err(bad_request("Invalid pipeline scope")),
    };
    let latest = matches!(q.scope.as_deref(), Some("branches" | "tags"));
    let distinct = if latest { "DISTINCT ON (c.branch)" } else { "" };
    let latest_order = if latest {
        "ORDER BY c.branch,c.id DESC"
    } else {
        ""
    };
    // Neither native pipelines nor imported histories carry the legacy
    // yaml_errors field. Modern configuration failures live in config_error.
    let scope = format!("FROM (SELECT {distinct} c.* FROM ci_pipelines c WHERE c.project_id=$1
        AND ($2::text IS NULL OR coalesce(c.merge_request_ref,c.branch)=$2)
        AND ($3::text IS NULL OR c.sha=$3) AND ($4::text IS NULL OR c.status=$4)
        AND (($5::text IS NULL AND c.source<>'parent_pipeline') OR c.source=$5)
        AND ($6::bigint[] IS NULL OR c.id=ANY($6)) AND ($7::bigint[] IS NULL OR c.iid=ANY($7))
        AND ($8::text IS NULL OR c.actor=$8) AND ($9::text IS NULL OR c.name=$9)
        AND NOT coalesce($10::boolean,false)
        AND ($11::timestamptz IS NULL OR c.created_at<=$11) AND ($12::timestamptz IS NULL OR c.created_at>=$12)
        AND ($13::timestamptz IS NULL OR c.updated_at<=$13) AND ($14::timestamptz IS NULL OR c.updated_at>=$14)
        AND {extra} {latest_order}) c JOIN forge_projects p ON p.id=c.project_id JOIN accounts actor ON actor.username=c.actor");
    use sqlx::Arguments;
    let mut args = sqlx::postgres::PgArguments::default();
    args.add(ctx.project.id).map_err(internal)?;
    let nonblank = |value: Option<String>| value.filter(|text| !text.trim().is_empty());
    for item in [nonblank(q.branch), nonblank(q.sha), q.status, q.source] {
        args.add(item).map_err(internal)?;
    }
    for ids in [q.ids.as_deref(), q.iids.as_deref()] {
        args.add(pipeline_numbers(ids)?).map_err(internal)?;
    }
    args.add(nonblank(q.username)).map_err(internal)?;
    args.add(nonblank(q.name)).map_err(internal)?;
    args.add(q.yaml_errors).map_err(internal)?;
    for date in [
        q.created_before,
        q.created_after,
        q.updated_before,
        q.updated_after,
    ] {
        args.add(date).map_err(internal)?;
    }
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 = sqlx::query_scalar_with(&format!("SELECT count(*) {scope}"), args.clone())
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let fields = PIPELINE.replace("$1||", "$15||");
    let rows: Vec<Value> = sqlx::query_scalar_with(
        &format!("SELECT {fields} {scope} ORDER BY {order} LIMIT $16 OFFSET $17"),
        args,
    )
    .bind(app.origin.as_str())
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, rows, total as u64)
}

#[derive(Deserialize)]
struct Metadata {
    name: String,
}

async fn metadata(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
    super::input::Input(data): super::input::Input<Metadata>,
) -> WebResult<Json<Value>> {
    let name = data.name.trim();
    if !(1..=255).contains(&name.chars().count()) || name.contains('\0') {
        return Err(bad_request(
            "Pipeline name must contain 1 to 255 characters",
        ));
    }
    let mut locked = super::pipeline_cancel::lock(
        &app,
        &id,
        &headers,
        super::pipeline_cancel::Target::Pipeline(number),
        false,
    )
    .await?;
    sqlx::query("UPDATE ci_pipelines SET name=$2 WHERE id=$1")
        .bind(number)
        .bind(name)
        .execute(&mut *locked.tx)
        .await
        .map_err(internal)?;
    locked.tx.commit().await.map_err(internal)?;
    by_id(&app, locked.project, number).await
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (project, repo, token) = super::refs::write::writable(&app, &headers, &id).await?;
    let (_guard, mut tx, permission) =
        super::pipeline_create::management_lease(&app, &repo, &token).await?;
    if permission != Permission::Manage {
        return Err(issues::forbidden());
    }
    super::ci_visibility::existing_reader(&mut *tx, &project).await?;
    let updated = sqlx::query_scalar(
        "SELECT updated_at FROM ci_pipelines WHERE id=$1 AND project_id=$2 FOR UPDATE",
    )
    .bind(number)
    .bind(project.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    super::require_unmodified_since(&headers, updated)?;
    // The foreign keys cascade through jobs and artifacts, leaving child pipelines intact.
    sqlx::query("DELETE FROM ci_pipelines WHERE id=$1 AND project_id=$2")
        .bind(number)
        .bind(project.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let ctx = issues::Context::load(&app, &headers, &id).await?;
    super::ci_visibility::existing_reader(&app.db, &ctx.project).await?;
    by_id(&app, ctx.project.id, number).await
}

pub(super) async fn by_id(app: &App, project: uuid::Uuid, number: i64) -> WebResult<Json<Value>> {
    // Count overlapping job intervals only once, as in the GraphQL pipeline header.
    let mut row:Value = sqlx::query_scalar(&format!("SELECT {PIPELINE} || jsonb_build_object(
        'before_sha',coalesce(c.before_sha,repeat('0',40)), 'config_error',c.config_error,
        'yaml_errors',NULL,'tag',c.tag,'archived',false,'coverage',NULL,'committed_at',NULL,
        'started_at',timing.started_at,'finished_at',timing.finished_at,
        'queued_duration',nullif(floor(extract(epoch FROM (coalesce(timing.started_at,timing.finished_at)-c.created_at))),0),
        'duration',(SELECT floor(sum(extract(epoch FROM upper(period)-lower(period)))) FROM unnest(timing.periods) period),
        'user',jsonb_build_object('id',u.api_id,'username',u.username,'name',u.username))
        FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id JOIN accounts u ON u.username=c.actor
        CROSS JOIN LATERAL (
            SELECT CASE WHEN c.history_finished_at IS NOT NULL THEN c.history_started_at
                        ELSE min(j.started_at) END AS started_at,
                CASE WHEN c.history_finished_at IS NOT NULL THEN c.history_finished_at
                    WHEN c.status IN ('success','failed','skipped','canceled')
                    THEN coalesce(max(j.finished_at),c.updated_at) END AS finished_at,
                range_agg(tstzrange(j.started_at,coalesce(j.finished_at,now()),'[)')) FILTER (
                    WHERE j.started_at IS NOT NULL AND coalesce(j.finished_at,now())>j.started_at
                    AND j.bridge_includes IS NULL) AS periods
            FROM ci_jobs j WHERE j.pipeline_id=c.id AND NOT j.retried
        ) timing WHERE c.id=$2 AND p.id=$3"))
        .bind(app.origin.as_str()).bind(number).bind(project)
        .fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(missing)?;
    let path = format!(
        "/{}",
        row["web_url"]
            .as_str()
            .unwrap_or_default()
            .trim_start_matches(app.origin.as_str())
    );
    let status = row["status"].as_str().unwrap_or_default();
    let mut details = super::web_repository::stock_job::detailed_status(status, &path);
    details["illustration"] = Value::Null;
    details["has_details"] = Value::Bool(false);
    if let Some((text, label)) = match status {
        "manual" => Some(("Blocked", "waiting for manual action")),
        "scheduled" => Some(("Delayed", "waiting for delayed job")),
        _ => None,
    } {
        details["text"] = text.into();
        details["label"] = label.into();
        details["tooltip"] = label.into();
    }
    row["detailed_status"] = details;
    Ok(Json(row))
}

#[derive(Deserialize)]
struct Latest {
    #[serde(rename = "ref")]
    reference: Option<String>,
}

async fn latest(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(query): Query<Latest>,
) -> WebResult<Json<Value>> {
    let (project, repo) = repository(&app, &headers, &id).await?;
    super::ci_visibility::existing_reader(&app.db, &project).await?;
    let branch = query
        .reference
        .as_deref()
        .filter(|r| !r.is_empty())
        .unwrap_or(&project.default_branch);
    let sha = tree::resolve(&repo, Some(branch)).await.map_err(|err| {
        if err.0 == axum::http::StatusCode::NOT_FOUND {
            issues::forbidden()
        } else {
            err
        }
    })?;
    let number = sqlx::query_scalar("SELECT id FROM ci_pipelines WHERE project_id=$1 AND coalesce(merge_request_ref,branch)=$2 AND sha=$3 AND source<>'parent_pipeline' ORDER BY id DESC LIMIT 1")
        .bind(project.id).bind(branch).bind(sha).fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(issues::forbidden)?;
    by_id(&app, project.id, number).await
}
