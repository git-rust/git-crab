use super::stock_shell;
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    ci::OverrideRole,
    repository::Repo,
    sessions,
    v4::{
        Project, ci_jobs, ci_visibility, coordinator::trace, issues, pipeline_cancel,
        pipeline_create, pipeline_retry, readable_repository,
    },
    web::escape,
};
use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode, Uri, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};

mod artifact;
#[path = "../../../interop/ce-web/src/pipeline_inputs/job/trace.rs"]
mod trace_format;

const ENTRY: &str = "/assets/webpack/pages.projects.jobs.show.565ab5e5.chunk.js";
const ASSETS: &str = include_str!("stock_job_assets.html");
const EMPTY_TRACE: &str = "/assets/illustrations/empty-state/empty-job-skipped-md-16780423e245929a6d2ee14fbfd2414b5c58290b6490373fe51de1d353b17db0.svg";
const PENDING_TRACE: &str = "/assets/illustrations/empty-state/empty-job-pending-md-e493f75e52fdae96e059502a9ea46c60231c69319d22f6bd6ff26c6f5d9cab14.svg";

pub(crate) fn enabled(app: &App) -> bool {
    stock_shell::enabled(app)
        && app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(ENTRY))
}

#[derive(Clone, Copy)]
pub(crate) enum Read<'a> {
    Page,
    Details,
    Trace,
    Raw,
    Artifact(artifact::Read<'a>),
}

pub(crate) fn read_action(reference: &str) -> Option<(i64, Read<'_>)> {
    let split = reference.find(['.', '/']).unwrap_or(reference.len());
    let (number, suffix) = reference.split_at(split);
    let id = number.parse::<i64>().ok().filter(|id| *id > 0)?;
    let action = match suffix {
        "" => Read::Page,
        ".json" => Read::Details,
        "/trace" | "/trace.json" => Read::Trace,
        "/raw" => Read::Raw,
        _ => Read::Artifact(artifact::Read::parse(suffix)?),
    };
    Some((id, action))
}

#[derive(sqlx::FromRow)]
struct JobState {
    branch: String,
    tag: bool,
    retried: bool,
    has_trace: bool,
    annotations: sqlx::types::Json<Value>,
    online_runner: bool,
    active_runner: bool,
    archived: bool,
    imported_history: bool,
    outdated_deployment: bool,
    pipeline_variable_role: OverrideRole,
}

struct Job {
    project: Project,
    repo: Repo,
    path: String,
    project_path: String,
    pipeline_path: String,
    entity: Value,
    state: JobState,
}

impl Job {
    async fn load(app: &App, headers: &HeaderMap, project: &str, id: i64) -> WebResult<Self> {
        let (project, repo) = readable_repository(app, headers, project).await?;
        ci_visibility::existing_reader(&app.db, &project).await?;
        let state = sqlx::query_as(
            "SELECT c.branch,c.tag,j.retried,octet_length(j.trace)>0 AS has_trace,j.job_annotations AS annotations,
                forge_job_has_online_runner(c.project_id,c.protected_ref,j.tags) AS online_runner,
                EXISTS(SELECT FROM ci_project_runners r WHERE r.project_id=c.project_id AND NOT r.paused) AS active_runner,
                p.archived OR p.deletion_marked_at IS NOT NULL OR forge_group_pending_deletion(p.namespace_id) AS archived,c.imported_history,p.pipeline_variable_role,
                ci_job_has_outdated_deployment(j.id) AS outdated_deployment
             FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
             JOIN projects p ON p.id=c.project_id
             WHERE j.id=$1 AND c.project_id=$2 AND j.bridge_includes IS NULL",
        )
        .bind(id)
        .bind(project.id)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        let entity = ci_jobs::for_repo(app, &repo, id, false).await?;
        let project_path = format!("{}/{}", project.owner, project.name);
        let root = stock_shell::with_path(&app.origin, project_path.split('/'))?;
        let path = format!("{}/-/jobs/{id}", root.path());
        let pipeline = entity["pipeline"]["id"].as_i64().ok_or_else(missing)?;
        let pipeline_path = format!("{}/-/pipelines/{pipeline}", root.path());
        Ok(Self {
            project,
            repo,
            path,
            project_path,
            pipeline_path,
            entity,
            state,
        })
    }

    fn status(&self) -> &str {
        self.entity["status"].as_str().unwrap_or_default()
    }

    fn complete(&self) -> bool {
        matches!(self.status(), "success" | "failed" | "canceled" | "skipped")
    }

    fn cancelable(&self, force: bool) -> bool {
        if force {
            self.status() == "canceling" && self.repo.permission >= Permission::Maintain
        } else {
            matches!(self.status(), "created" | "pending" | "running")
        }
    }

    async fn manageable(&self) -> WebResult<bool> {
        Ok(!self.state.archived
            && !self.state.imported_history
            && !self.state.retried
            && !self.state.outdated_deployment
            && self.repo.permission >= Permission::Write
            && pipeline_create::ref_allowed(
                &self.repo,
                &self.state.branch,
                self.state.tag,
                self.repo.permission,
            )
            .await?)
    }

    async fn page(&self, app: &App, headers: &HeaderMap) -> WebResult<Response> {
        let root = stock_shell::with_path(&app.origin, self.project_path.split('/'))?;
        let body = format!(
            r#"<div id="js-job-page" data-page-path="{path}" data-job-endpoint="{path}.json"
            data-log-endpoint="{path}/trace" data-project-path="{project}"
            data-can-set-pipeline-variables="{variables}" data-runner-settings-url="{root}/-/settings/ci_cd"
            data-artifact-help-url="/help/ci/jobs/job_artifacts"
            data-deployment-help-url="/help/ci/environments"
            data-retry-outdated-job-docs-url="/help/ci/jobs"
            data-test-report-summary-url="" data-pipeline-test-report-url="" data-log-viewer-path=""></div>"#,
            path = escape(&self.path),
            root = escape(root.path()),
            project = escape(&self.project_path),
            variables = self
                .state
                .pipeline_variable_role
                .allows(self.repo.permission),
        );
        let title = format!(
            "{} (#{})",
            self.entity["name"].as_str().unwrap_or_default(),
            self.entity["id"]
        );
        let language = sessions::page_locale(headers);
        stock_shell::render(
            app,
            &self.project,
            &self.repo.actor,
            stock_shell::Page {
                lang: language,
                active: "build/jobs",
                body: &body,
                assets: ASSETS,
                id: "projects:jobs:show",
                type_id: &self.entity["id"].to_string(),
                title: &title,
                reference: None,
                globals: None,
            },
        )
        .await
    }

    async fn details(&self) -> WebResult<Value> {
        let job = &self.entity;
        let pipeline = &job["pipeline"];
        let status = self.status();
        let pipeline_status = pipeline["status"].as_str().unwrap_or_default();
        let branch = percent_encoding::utf8_percent_encode(
            &self.state.branch,
            percent_encoding::NON_ALPHANUMERIC,
        );
        let project_root = self
            .path
            .split_once("/-/")
            .map(|(root, _)| root)
            .unwrap_or_default();
        let commit = &job["commit"];
        let commit = commit["id"].as_str().map(|sha| {
            json!({"id":sha,"short_id":commit["short_id"],"title":commit["title"],
                   "commit_path":format!("{project_root}/-/commit/{sha}")})
        });
        let manageable = self.manageable().await?;
        let playable = manageable && matches!(status, "manual" | "scheduled");
        let pipeline = json!({
            "id":pipeline["id"], "path":self.pipeline_path, "commit":commit,
            "details":{"stages":[],"status":detailed_status(pipeline_status,&self.pipeline_path)},
            "ref":{"name":pipeline["ref"],"path":format!("{project_root}/-/commits/{branch}"),
                   "branch":!self.state.tag,"tag":self.state.tag},
            "source":pipeline["source"],
            "updated_at":pipeline["updated_at"],
        });
        let mut detail = json!({
            "id":job["id"], "name":job["name"], "stage":job["stage"], "source":pipeline["source"],
            "status":detailed_status(status,&self.path), "build_path":self.path,
            "raw_path":format!("{}/raw",self.path), "archived":self.state.archived,
            "started":!job["started_at"].is_null(), "complete":self.complete(),
            "scheduled":status=="scheduled", "playable":playable,
            "stuck":status=="pending" && !self.state.online_runner,
            "has_trace":self.state.has_trace, "tags":job["tag_list"],
            "created_at":job["created_at"], "queued_at":job["queued_at"],
            "updated_at":pipeline["updated_at"], "started_at":job["started_at"],
            "finished_at":job["finished_at"], "duration":job["duration"],
            "queued_duration":job["queued_duration"], "coverage":job["coverage"],
            "erased_at":job["erased_at"], "user":job["user"], "annotations":self.state.annotations.0,
            "reports":[], "runner":job["runner"],
            "runners":{"online":self.state.online_runner,"available":self.state.active_runner},
            "metadata":{}, "test_suite_name":job["name"],
            "pipeline": pipeline,
        });
        if status == "failed"
            && let Some(reason) = job["failure_reason"].as_str()
        {
            detail["failure_reason"] = reason.into();
        }
        if !self.state.has_trace {
            let (image, title) = if matches!(status, "created" | "pending") {
                (
                    PENDING_TRACE,
                    "This job is waiting for a runner to pick it up.",
                )
            } else {
                (EMPTY_TRACE, "This job does not have a trace.")
            };
            detail["status"]["illustration"] = json!({
                "image":image, "size":"", "title":title
            });
        }
        let cancel_path = format!("{}/cancel", self.path);
        let retry_path = format!("{}/retry", self.path);
        if manageable && self.cancelable(false) {
            detail["cancel_path"] = format!("{cancel_path}?{}", self.cancel_query(false)).into();
            detail["status"]["action"] =
                action("cancel", "Cancel", &cancel_path, "Cancel this job");
        } else if manageable && self.cancelable(true) {
            let query = self.cancel_query(true);
            detail["force_cancel_path"] = format!("{cancel_path}?{query}").into();
            detail["status"]["action"] = action(
                "cancel",
                "Force cancel",
                &format!("{cancel_path}?force=true"),
                "Force cancel this job",
            );
        }
        if manageable && matches!(status, "success" | "failed" | "canceled") {
            detail["retry_path"] = retry_path.clone().into();
            detail["status"]["action"] = action("retry", "Retry", &retry_path, "Retry this job");
        }
        if playable {
            let play = format!("{}/play", self.path);
            detail["play_path"] = play.clone().into();
            detail["status"]["action"] = action("play", "Run", &play, "Run this job");
        }
        Ok(detail)
    }

    fn cancel_query(&self, force: bool) -> String {
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        query.append_pair("continue[to]", &self.path);
        if force {
            query.append_pair("force", "true");
        }
        query.finish()
    }
}

fn action(icon: &str, title: &str, path: &str, button_title: &str) -> Value {
    json!({"icon":icon,"title":title,"path":path,"method":"post",
           "button_title":button_title,"confirmation_message":null})
}

pub(in crate::v4) fn detailed_status(status: &str, path: &str) -> Value {
    let (label, text, icon) = match status {
        "success" => ("passed", "Passed", "status_success"),
        "warning" => ("warning", "Passed with warnings", "status_warning"),
        "failed" => ("failed", "Failed", "status_failed"),
        "canceled" => ("canceled", "Canceled", "status_canceled"),
        "canceling" => ("canceling", "Canceling", "status_canceled"),
        "running" => ("running", "Running", "status_running"),
        "manual" => ("manual", "Manual", "status_manual"),
        "scheduled" => ("scheduled", "Scheduled", "status_scheduled"),
        "created" => ("created", "Created", "status_created"),
        "skipped" => ("skipped", "Skipped", "status_skipped"),
        _ => ("pending", "Pending", "status_pending"),
    };
    json!({"group":status,"label":label,"text":text,"icon":icon,"tooltip":label,
           "has_details":true,"details_path":path,"favicon":crate::web::pipeline_favicon_path(icon)})
}

pub(crate) async fn read(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    id: i64,
    action: Read<'_>,
    uri: &Uri,
) -> WebResult<Response> {
    let job = match action {
        Read::Artifact(action) => {
            return artifact::read(app, headers, project, id, action, uri).await;
        }
        _ => Job::load(app, headers, project, id).await?,
    };
    let no_store = [(header::CACHE_CONTROL, "no-store")];
    match action {
        Read::Page => job.page(app, headers).await,
        Read::Details => {
            let mut details = job.details().await?;
            if let Some(artifact) = artifact::sidebar(app, headers, &job).await? {
                details["artifact"] = artifact;
            }
            let mut response = (no_store, Json(details)).into_response();
            response.headers_mut().insert(
                header::HeaderName::from_static("poll-interval"),
                header::HeaderValue::from_static("10000"),
            );
            Ok(response)
        }
        Read::Trace | Read::Raw => {
            let tail = matches!(action, Read::Trace).then_some(trace_format::DISPLAY_BYTES as i32);
            let (bytes, total) = trace::visible_trace(app, headers, project, id, tail).await?;
            if matches!(action, Read::Raw) {
                return Ok((
                    [
                        (header::CACHE_CONTROL, "no-store"),
                        (header::CONTENT_TYPE, "text/plain; charset=utf-8"),
                        (header::CONTENT_DISPOSITION, "inline; filename=job.log"),
                        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                    ],
                    bytes,
                )
                    .into_response());
            }
            trace::mark_watched(&app.db, job.project.id, id).await?;
            if bytes.is_empty() {
                return Ok((StatusCode::NO_CONTENT, no_store).into_response());
            }
            Ok((
                no_store,
                Json(trace_format::snapshot(
                    &bytes,
                    total,
                    id,
                    job.status(),
                    job.complete(),
                )),
            )
                .into_response())
        }
        Read::Artifact(_) => unreachable!(),
    }
}

async fn index(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let path = format!("{owner}/{name}");
    let ctx = issues::Context::load(&app, &headers, &path).await?;
    ci_visibility::existing_reader(&app.db, &ctx.project).await?;
    if ctx.project.direct_level.max(ctx.project.group_level) < Some(20) {
        return Err(missing());
    }
    let body = format!(
        include_str!("../../../web/jobs.html"),
        path = escape(&path),
        project_id = ctx.project.api_id,
    );
    let assets = format!(
        r#"<link rel="stylesheet" href="/assets/page_bundles/ci_status-a006c60710290cfcd08d0078175fd4a707bd5222916575db6bd236cbd8a8bbe8.css">{}"#,
        stock_shell::scripts(&["pages.projects.jobs.index"])
    );
    stock_shell::render(
        &app,
        &ctx.project,
        &ctx.actor,
        stock_shell::Page {
            lang: sessions::page_locale(&headers),
            active: "build/jobs",
            body: &body,
            assets: &assets,
            id: "projects:jobs:index",
            type_id: "",
            title: "Jobs",
            reference: None,
            globals: None,
        },
    )
    .await
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/{owner}/{project}/-/jobs", get(index))
        .route("/{owner}/{project}/-/jobs/{id}/cancel", post(cancel))
        .route("/{owner}/{project}/-/jobs/{id}/retry", post(retry))
        .route(
            "/{owner}/{project}/-/jobs/{id}/artifacts/keep",
            post(artifact::keep),
        )
}

async fn session(app: &App, headers: &HeaderMap) -> WebResult<()> {
    if !enabled(app) {
        return Err(missing());
    }
    if !sessions::same_origin(app, headers) {
        return Err(issues::forbidden());
    }
    sessions::authenticate_browser(&app.db, headers).await?;
    Ok(())
}

#[derive(Deserialize)]
struct CancelOptions {
    #[serde(default)]
    force: bool,
    #[serde(rename = "continue[to]")]
    continuation: Option<String>,
}

fn redirect(path: &str) -> WebResult<Response> {
    Ok((
        StatusCode::FOUND,
        [(
            header::LOCATION,
            header::HeaderValue::from_str(path).map_err(internal)?,
        )],
    )
        .into_response())
}

async fn cancel(
    State(app): State<App>,
    Path((owner, project, id)): Path<(String, String, i64)>,
    headers: HeaderMap,
    Query(options): Query<CancelOptions>,
) -> WebResult<Response> {
    session(&app, &headers).await?;
    let path = format!("{owner}/{project}");
    let job = Job::load(&app, &headers, &path, id).await?;
    if !job.manageable().await? {
        return Err(issues::forbidden());
    }
    if !job.cancelable(options.force) {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Job is not cancelable",
        ));
    }
    pipeline_cancel::cancel(
        &app,
        &path,
        &headers,
        pipeline_cancel::Target::Job(id),
        options.force,
    )
    .await?;
    let next = if options.continuation.as_deref() == Some(job.path.as_str()) {
        &job.path
    } else {
        &job.pipeline_path
    };
    redirect(next)
}

async fn retry(
    State(app): State<App>,
    Path((owner, project, id)): Path<(String, String, i64)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    session(&app, &headers).await?;
    let path = format!("{owner}/{project}");
    let job = Job::load(&app, &headers, &path, id).await?;
    let next = pipeline_retry::retry_job(&app, &path, id, &headers, Vec::new(), Default::default())
        .await?;
    let project = stock_shell::with_path(&app.origin, job.project_path.split('/'))?;
    redirect(&format!("{}/-/jobs/{next}", project.path()))
}
