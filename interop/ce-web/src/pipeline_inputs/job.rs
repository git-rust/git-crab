use super::{
    Binding, Gateway, ce_uri, pilot_response,
    result::{
        canonical_query, ce_html, html_escape, html_response, rebase_ce_page, reset_page_bootstrap,
        rewrite_tag, wants_html,
    },
    send, submit, with_ce_headers,
};
use axum::{
    body::{Body, Bytes, to_bytes},
    extract::Request,
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};
use std::{sync::LazyLock, time::Duration};

mod actions;
#[path = "../../../../src/v4/web_repository/stock_job/trace_format/mod.rs"]
mod trace;

pub(super) use actions::JobAction;

const MAX_TRACE: usize = 8 * 1024 * 1024;
static JOB_QUERY: LazyLock<Value> = LazyLock::new(|| {
    canonical_query(concat!(
        include_str!("../../graphql/job_result/job.graphql"),
        "\n",
        include_str!("../../graphql/job_result/job_fragment.graphql"),
        "\n",
        include_str!("../../graphql/job_result/variable_fragment.graphql"),
        "\n",
        include_str!("../../graphql/job_result/icon_fragment.graphql"),
    ))
    .expect("valid pinned CE job query")
});

pub(super) fn link_graph_jobs(pipeline: &mut Value, path: &str, pending: bool) {
    let Some(stages) = pipeline["stages"]["nodes"].as_array_mut() else {
        return;
    };
    for stage in stages {
        let Some(groups) = stage["groups"]["nodes"].as_array_mut() else {
            continue;
        };
        for group in groups {
            let Some(jobs) = group["jobs"]["nodes"].as_array_mut() else {
                continue;
            };
            for job in jobs {
                let id = job["id"]
                    .as_str()
                    .and_then(|gid| gid.strip_prefix("gid://gitlab/Ci::Build/"))
                    .and_then(submit::positive_id);
                let group = job["status"]["group"].as_str();
                if let Some(id) = id
                    && (matches!(
                        group,
                        Some("success" | "failed" | "failed-with-warnings" | "canceled")
                    ) || pending && group == Some("pending"))
                {
                    job["status"]["detailsPath"] = format!("{path}/jobs/{id}").into();
                    job["status"]["hasDetails"] = true.into();
                }
            }
        }
    }
}

struct Job {
    id: i64,
    path: String,
    pipeline_path: String,
    data: Value,
    status: &'static str,
}

impl Job {
    fn name(&self) -> &str {
        self.data["name"].as_str().unwrap_or_default()
    }

    fn complete(&self) -> bool {
        matches!(self.status, "success" | "failed" | "canceled" | "skipped")
    }

    fn has_artifact(&self, file_type: &str) -> bool {
        self.data["artifacts"].as_array().is_some_and(|artifacts| {
            artifacts
                .iter()
                .any(|artifact| artifact["file_type"] == file_type)
        })
    }

    fn details(&self, project: &str, username: &str) -> Value {
        let job = &self.data;
        // The CE sidebar expects a structured ref and scoped status.
        let pipeline = &job["pipeline"];
        let status = pipeline["status"].as_str().unwrap_or_default();
        let branch = pipeline["ref"].as_str().unwrap_or_default();
        let encoded =
            percent_encoding::utf8_percent_encode(branch, percent_encoding::NON_ALPHANUMERIC);
        let user = &job["user"];
        let commit = &job["commit"];
        let commit = commit["id"]
            .as_str()
            .filter(|sha| sha.len() == 40 && sha.bytes().all(|byte| byte.is_ascii_hexdigit()))
            .map(|sha| {
                json!({"id":sha,"short_id":&sha[..8],"title":commit["title"],
                "commit_path":format!("/{project}/-/commit/{sha}")})
            });
        json!({
            "id":self.id,"name":self.name(),"stage":job["stage"],
            "status":detailed_status(self.status,&self.path),"source":pipeline["source"],
            "raw_path":format!("{}/raw", self.path),"build_path":self.path,
            "started":!job["started_at"].is_null(),"complete":self.complete(),"has_trace":self.has_artifact("trace"),
            "tags":job["tag_list"],"created_at":job["created_at"],"started_at":job["started_at"],
            "finished_at":job["finished_at"],"duration":job["duration"],"queued_duration":job["queued_duration"],
            "user":{"id":user["id"],"name":user["name"],"username":user["username"],
                "web_url":(user["username"]==username).then(||format!("/{username}"))},
            "annotations":[],
            "pipeline":{"id":pipeline["id"],"path":self.pipeline_path,"commit":commit,
                "details":{"stages":[],"status":detailed_status(status,&self.pipeline_path)},
                "ref":{"name":branch,"path":format!("/{project}/-/commits/{encoded}"), "branch":true,"tag":false}}
        })
    }
}

fn detailed_status(status: &str, path: &str) -> Value {
    let (label, text, icon) = match status {
        "success" => ("passed", "Passed", "status_success"),
        "warning" => ("warning", "Passed with warnings", "status_warning"),
        "failed" => ("failed", "Failed", "status_failed"),
        "canceled" => ("canceled", "Canceled", "status_canceled"),
        "canceling" => ("canceling", "Canceling", "status_canceled"),
        "running" => ("running", "Running", "status_running"),
        _ => ("pending", "Pending", "status_pending"),
    };
    json!({"group":status,"label":label,"text":text,"icon":icon,"tooltip":label,
        "has_details":true,"details_path":path})
}

fn endpoint(tail: &str) -> Option<(i64, &str)> {
    let split = tail.find(['.', '/']).unwrap_or(tail.len());
    let (id, suffix) = tail.split_at(split);
    Some((submit::positive_id(id)?, suffix))
}

impl Binding {
    async fn result_job(
        &self,
        gateway: &Gateway,
        headers: &HeaderMap,
        submit: &submit::Config,
        pipeline: i64,
        id: i64,
        csrf: bool,
    ) -> Result<Job, StatusCode> {
        let result = self
            .status_data(gateway, headers, submit, pipeline, csrf)
            .await?;
        let data = self
            .forge_get(
                gateway,
                &format!("/api/v4/projects/{}/jobs/{id}", self.forge_project_id),
            )
            .await?;
        if data["id"] != id
            || data["pipeline"]["id"] != pipeline
            || data["pipeline"]["project_id"] != self.forge_project_id
            || data["pipeline"]["sha"] != result["sha"]
            || data["pipeline"]["ref"] != result["ref"]
            || data["name"]
                .as_str()
                .filter(|name| !name.is_empty())
                .is_none()
        {
            return Err(StatusCode::NOT_FOUND);
        }
        let retry = self.result.as_ref().is_some_and(|result| result.retry_jobs);
        let cancel = self
            .result
            .as_ref()
            .is_some_and(|result| result.cancel_jobs);
        let status = match data["status"].as_str() {
            Some("success") => "success",
            Some("failed") => "failed",
            Some("canceled") => "canceled",
            Some("created") if retry => "created",
            Some("pending") if retry || cancel => "pending",
            Some("running") if retry || cancel => "running",
            Some("canceling") if cancel => "canceling",
            Some("skipped") if retry => "skipped",
            _ => return Err(StatusCode::NOT_FOUND),
        };
        let pipeline_path = self.result_path(pipeline);
        Ok(Job {
            id,
            path: format!("{pipeline_path}/jobs/{id}"),
            pipeline_path,
            data,
            status,
        })
    }

    pub(super) async fn job_result(
        &self,
        gateway: &Gateway,
        headers: &HeaderMap,
        submit: &submit::Config,
        pipeline: &str,
        tail: &str,
    ) -> Result<Response, StatusCode> {
        let config = self.result.as_ref().ok_or(StatusCode::NOT_FOUND)?;
        let ce_id = config.ce_job_id.ok_or(StatusCode::NOT_FOUND)?;
        let pipeline = submit::positive_id(pipeline).ok_or(StatusCode::NOT_FOUND)?;
        let (id, suffix) = endpoint(tail).ok_or(StatusCode::NOT_FOUND)?;
        if !matches!(
            suffix,
            "" | ".json" | "/trace.json" | "/raw" | "/artifacts/download"
        ) {
            return Err(StatusCode::NOT_FOUND);
        }
        let job = self
            .result_job(gateway, headers, submit, pipeline, id, false)
            .await?;
        match suffix {
            "" if wants_html(headers) => self.job_page(gateway, headers, ce_id, &job).await,
            "" | ".json" => {
                let mut data = job.details(&self.project, &self.username);
                if config.retry_jobs && matches!(job.status, "success" | "failed" | "canceled") {
                    data["status"]["action"] = json!({"confirmation_message":null});
                    data["retry_path"] = format!("{}/retry", job.path).into();
                }
                if config.cancel_jobs && job.status == "pending" {
                    data["cancel_path"] = actions::cancel_path(&job.path).into();
                }
                if job.has_artifact("archive") && self.job_can_download(gateway, id).await? {
                    data["artifact"] = json!({"download_path":format!("{}/artifacts/download",job.path),
                        "expire_at":job.data["artifacts_expire_at"]});
                }
                Ok(pilot_response(data, "forge-job-details"))
            }
            "/artifacts/download" => self.download_job_archive(gateway, id).await,
            "/trace.json" | "/raw" => {
                let trace = self.job_trace(gateway, id).await?;
                if suffix == "/raw" {
                    return Ok((
                        [
                            (header::CONTENT_TYPE, "text/plain; charset=utf-8"),
                            (header::CACHE_CONTROL, "no-store"),
                            (header::CONTENT_DISPOSITION, "inline; filename=job.log"),
                            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                            (
                                header::HeaderName::from_static("x-forge-web"),
                                "forge-job-raw",
                            ),
                        ],
                        trace,
                    )
                        .into_response());
                }
                if trace.is_empty() {
                    return Ok((
                        StatusCode::NO_CONTENT,
                        [(header::CACHE_CONTROL, "no-store")],
                    )
                        .into_response());
                }
                Ok(pilot_response(
                    trace::snapshot(&trace, trace.len(), job.id, job.status, job.complete()),
                    "forge-job-trace",
                ))
            }
            _ => unreachable!(),
        }
    }

    pub(super) async fn job_graphql(
        &self,
        gateway: &Gateway,
        headers: &HeaderMap,
        submit: &submit::Config,
        (pipeline, id): (i64, i64),
        payload: &Value,
    ) -> Result<Response, StatusCode> {
        if self
            .result
            .as_ref()
            .and_then(|config| config.ce_job_id)
            .is_none()
            || payload["operationName"] != "getJob"
        {
            return Err(StatusCode::FORBIDDEN);
        }
        let query = payload["query"].as_str().ok_or(StatusCode::BAD_REQUEST)?;
        if canonical_query(query).as_ref() != Some(&*JOB_QUERY)
            || payload["variables"]["fullPath"] != self.project
        {
            return Err(StatusCode::BAD_REQUEST);
        }
        let gid = format!("gid://gitlab/Ci::Build/{id}");
        let requested = &payload["variables"]["id"];
        if requested != &gid && requested != &format!("gid://gitlab/CommitStatus/{id}") {
            return Err(StatusCode::FORBIDDEN);
        }
        let job = self
            .result_job(gateway, headers, submit, pipeline, id, false)
            .await?;
        let status = detailed_status(job.status, &job.path);
        Ok(pilot_response(
            json!({"data":{"project":{"__typename":"Project",
                "id":format!("gid://gitlab/Project/{}",self.forge_project_id),
                "job":{"__typename":"CiJob","id":gid,"name":job.name(),
                    "manualJob":false,"inputsSpec":[],"manualVariables":null,
                    "source":job.data["pipeline"]["source"],"startedAt":job.data["started_at"],
                    "createdAt":job.data["created_at"],
                    "detailedStatus":{"__typename":"DetailedStatus", "id":format!("{id}-{id}"),
                        "icon":status["icon"],"text":status["text"],"detailsPath":job.path}
                }
            }}}),
            "forge-job-result-graphql",
        ))
    }

    async fn job_page(
        &self,
        gateway: &Gateway,
        headers: &HeaderMap,
        ce_id: i64,
        job: &Job,
    ) -> Result<Response, StatusCode> {
        let donor = format!("/{}/-/jobs/{ce_id}", self.project);
        let request = Request::get(ce_uri(gateway, &format!("{donor}.json"))?)
            .header(header::ACCEPT, "application/json")
            .body(Body::empty())
            .map_err(|_| StatusCode::BAD_GATEWAY)?;
        // The scoped job is already authorized. CE owns both independent template reads.
        let (donor_job, (response_headers, html)) = tokio::try_join!(
            send(gateway, with_ce_headers(request, headers)),
            ce_html(gateway, headers, &donor),
        )?;
        if donor_job["id"] != ce_id
            || donor_job["pipeline"]["id"]
                != self
                    .result
                    .as_ref()
                    .ok_or(StatusCode::NOT_FOUND)?
                    .ce_pipeline_id
            || donor_job["complete"] != true
        {
            return Err(StatusCode::BAD_GATEWAY);
        }
        let donor_name = donor_job["name"].as_str().ok_or(StatusCode::BAD_GATEWAY)?;
        let mut html = rebase_ce_page(html, &donor, &job.path, ce_id, job.id);
        reset_page_bootstrap(&mut html, &job.path)?;
        rewrite_tag(
            &mut html,
            "id=\"js-job-page\"",
            &[
                ("data-page-path", &job.path),
                ("data-job-endpoint", &format!("{}.json", job.path)),
                ("data-log-endpoint", &format!("{}/trace.json", job.path)),
                ("data-test-report-summary-url", ""),
                ("data-log-viewer-path", ""),
                ("data-pipeline-test-report-url", ""),
                ("data-can-set-pipeline-variables", "false"),
            ],
        )?;
        let title = format!("{} (#{ce_id})", html_escape(donor_name));
        if !html.contains(&title) {
            return Err(StatusCode::BAD_GATEWAY);
        }
        let html = html.replace(
            &title,
            &format!("{} (#{})", html_escape(job.name()), job.id),
        );
        Ok(html_response(&response_headers, html, "forge-job-result"))
    }

    async fn job_trace(&self, gateway: &Gateway, id: i64) -> Result<Bytes, StatusCode> {
        let path = format!("/api/v4/projects/{}/jobs/{id}/trace", self.forge_project_id);
        let request = self.forge_get_request(&path)?;
        tokio::time::timeout(Duration::from_secs(10), async {
            let response = gateway
                .client
                .request(request)
                .await
                .map_err(|_| StatusCode::BAD_GATEWAY)?;
            match response.status() {
                StatusCode::OK => to_bytes(Body::new(response.into_body()), MAX_TRACE)
                    .await
                    .map_err(|_| StatusCode::BAD_GATEWAY),
                StatusCode::NOT_FOUND | StatusCode::FORBIDDEN => Err(StatusCode::NOT_FOUND),
                _ => Err(StatusCode::BAD_GATEWAY),
            }
        })
        .await
        .map_err(|_| StatusCode::BAD_GATEWAY)?
    }

    async fn job_can_download(&self, gateway: &Gateway, id: i64) -> Result<bool, StatusCode> {
        let mut request = self.job_archive_request(id)?;
        request
            .headers_mut()
            .insert(header::IF_NONE_MATCH, HeaderValue::from_static("*"));
        let response = fetch_archive(gateway, request).await?;
        match response.status() {
            StatusCode::NOT_MODIFIED => Ok(true),
            StatusCode::FORBIDDEN | StatusCode::NOT_FOUND => Ok(false),
            _ => Err(StatusCode::BAD_GATEWAY),
        }
    }

    fn job_archive_request(&self, id: i64) -> Result<Request, StatusCode> {
        self.forge_get_request(&format!(
            "/api/v4/projects/{}/jobs/{id}/artifacts",
            self.forge_project_id
        ))
    }

    async fn download_job_archive(
        &self,
        gateway: &Gateway,
        id: i64,
    ) -> Result<Response, StatusCode> {
        let response = fetch_archive(gateway, self.job_archive_request(id)?).await?;
        match response.status() {
            StatusCode::OK => {}
            StatusCode::FORBIDDEN | StatusCode::NOT_FOUND => return Err(StatusCode::NOT_FOUND),
            _ => return Err(StatusCode::BAD_GATEWAY),
        }
        if response
            .headers()
            .get(header::CONTENT_TYPE)
            .is_none_or(|value| value != "application/zip")
        {
            return Err(StatusCode::BAD_GATEWAY);
        }
        Ok((
            [
                (header::CONTENT_TYPE, "application/zip"),
                (
                    header::CONTENT_DISPOSITION,
                    "attachment; filename=\"artifacts.zip\"",
                ),
                (header::CACHE_CONTROL, "no-store"),
                (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                (
                    header::HeaderName::from_static("x-forge-web"),
                    "forge-job-artifact",
                ),
            ],
            Body::new(response.into_body()),
        )
            .into_response())
    }
}

async fn fetch_archive(
    gateway: &Gateway,
    request: Request,
) -> Result<hyper::Response<hyper::body::Incoming>, StatusCode> {
    tokio::time::timeout(Duration::from_secs(10), gateway.client.request(request))
        .await
        .map_err(|_| StatusCode::BAD_GATEWAY)?
        .map_err(|_| StatusCode::BAD_GATEWAY)
}
