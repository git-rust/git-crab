use super::{
    Project, bad_request, ci_visibility, input::Input, pipeline_create, readable_repository, tree,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    ci::lint,
    repository::Repo,
};
use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    routing::get,
};
use serde::Deserialize;
use serde_json::Value;

pub(super) fn routes() -> Router<App> {
    Router::new().route("/projects/{id}/ci/lint", get(existing).post(submitted))
}

#[derive(Default, Deserialize)]
struct Options {
    #[serde(default, deserialize_with = "super::boolean")]
    dry_run: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    include_jobs: bool,
    #[serde(rename = "ref")]
    reference: Option<String>,
    dry_run_ref: Option<String>,
    sha: Option<String>,
    content_ref: Option<String>,
    content: Option<String>,
}

async fn existing(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Options>,
) -> Result<Json<Value>, super::input::WriteError> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    if q.sha.is_some() && q.content_ref.is_some() {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({"error":"sha, content_ref are mutually exclusive"})),
        )
            .into());
    }
    if q.reference.is_some() && q.dry_run_ref.is_some() {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({"error":"ref, dry_run_ref are mutually exclusive"})),
        )
            .into());
    }
    let sha = tree::resolve(&repo, q.content_ref.as_deref().or(q.sha.as_deref())).await?;
    validate(&app, &repo, &project, &q, Some(&sha), None)
        .await
        .map_err(Into::into)
}

async fn submitted(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(q): Input<Options>,
) -> WebResult<Json<Value>> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    if repo.permission < Permission::Write {
        return Err(WebError(StatusCode::FORBIDDEN, "Write access required"));
    }
    validate_content(&app, &repo, &project, &q).await
}

pub(super) async fn editor_repository(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo)> {
    let (project, repo) = readable_repository(app, headers, id).await?;
    ci_visibility::existing_reader(&app.db, &project).await?;
    pipeline_create::creation_policy(&app.db, project.id, repo.permission).await?;
    Ok((project, repo))
}

pub(super) async fn editor_config(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    content: String,
    reference: Option<String>,
    dry_run: bool,
) -> WebResult<Value> {
    let (project, repo) = editor_repository(app, headers, id).await?;
    let q = Options {
        content: Some(content),
        reference,
        dry_run,
        include_jobs: true,
        ..Options::default()
    };
    Ok(validate_content(app, &repo, &project, &q).await?.0)
}

async fn validate_content(
    app: &App,
    repo: &Repo,
    project: &Project,
    q: &Options,
) -> WebResult<Json<Value>> {
    let content = q
        .content
        .as_deref()
        .ok_or_else(|| bad_request("content is missing"))?;
    let head = match repo.commit(None).await {
        Ok(head) => head,
        Err(WebError(StatusCode::NOT_FOUND, _)) => None,
        Err(e) => return Err(e),
    };
    validate(app, repo, project, q, head.as_deref(), Some(content)).await
}

async fn validate(
    app: &App,
    repo: &Repo,
    project: &Project,
    q: &Options,
    root: Option<&str>,
    content: Option<&str>,
) -> WebResult<Json<Value>> {
    let simulation;
    let mut simulated = None;
    let context = if q.dry_run {
        if repo.permission < Permission::Write {
            return Ok(Json(lint::invalid(
                "Insufficient permissions to create a new pipeline",
                q.include_jobs,
            )));
        }
        let reference = q
            .dry_run_ref
            .as_deref()
            .or(q.reference.as_deref())
            .unwrap_or(&project.default_branch);
        let (name, branch, tag) = if let Some(name) = reference.strip_prefix("refs/heads/") {
            (name, true, false)
        } else if let Some(name) = reference.strip_prefix("refs/tags/") {
            (name, false, true)
        } else {
            (reference, true, true)
        };
        let tip = async |prefix: &str| -> WebResult<Option<String>> {
            match repo.commit(Some(&format!("refs/{prefix}/{name}"))).await {
                Ok(tip) => Ok(tip),
                Err(WebError(StatusCode::NOT_FOUND, _)) => Ok(None),
                Err(e) => Err(e),
            }
        };
        let branch = if branch { tip("heads").await? } else { None };
        let tag = if tag { tip("tags").await? } else { None };
        let is_tag = tag.is_some();
        simulation = match (branch, tag) {
            (Some(sha), None) | (None, Some(sha)) => sha,
            (None, None) => return Ok(Json(lint::invalid("Reference not found", q.include_jobs))),
            _ => return Ok(Json(lint::invalid("Ref is ambiguous", q.include_jobs))),
        };
        if !pipeline_create::ref_allowed(repo, name, is_tag, repo.permission).await? {
            return Ok(Json(lint::invalid(
                "Insufficient permissions to run a pipeline on this ref",
                q.include_jobs,
            )));
        }
        let protected = if is_tag {
            crate::protection::tags::Policy::load(&repo.path)
                .map_err(internal)?
                .matches(name.as_bytes())
        } else {
            crate::protection::branches::Policy::load(&repo.path)
                .map_err(internal)?
                .matches(name.as_bytes())
        };
        simulated = Some(crate::ci::Revision {
            name,
            before: None,
            sha: &simulation,
            actor: &repo.actor,
            tag: is_tag,
            protected,
            push_receipt: None,
            merge_request: None,
            open_merge_requests: None,
        });
        Some(simulation.as_str())
    } else {
        root
    };
    let path = format!("{}/{}", project.owner, project.name);
    let url = app.origin.join(&path).map_err(internal)?;
    let result = lint::validate(
        app,
        repo,
        lint::Request {
            root_sha: root,
            include_sha: context,
            content,
            project_path: &path,
            project_url: url,
            dry: q.dry_run,
            jobs: q.include_jobs,
            simulated,
        },
    )
    .await?;
    Ok(Json(result))
}
