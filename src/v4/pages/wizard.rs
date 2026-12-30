//! The CE Pages wizard and pipeline editor each commit a single CI configuration.
use super::{authorize, internal};
use crate::v4::{
    ci_lint, ci_visibility,
    files::edit,
    graphql::{ApiRequest, graphql_error},
    project_settings,
};
use async_graphql::{Context, Enum, Error, ID, InputObject, Result, SimpleObject};
use serde_json::json;

#[derive(Clone, Copy, PartialEq, Eq, Enum)]
enum CommitActionMode {
    Create,
    Update,
}

#[derive(InputObject)]
struct CommitAction {
    action: CommitActionMode,
    file_path: String,
    content: String,
    last_commit_id: Option<String>,
}

#[derive(InputObject)]
pub(in crate::v4) struct CommitCreateInput {
    project_path: ID,
    branch: String,
    start_branch: Option<String>,
    message: String,
    actions: Vec<CommitAction>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct ConfigurationCommit {
    id: ID,
    sha: String,
}

#[derive(SimpleObject)]
pub(in crate::v4) struct CommitCreatePayload {
    commit: ConfigurationCommit,
    commit_pipeline_path: Option<String>,
    content: String,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4) async fn commit(
    ctx: &Context<'_>,
    input: CommitCreateInput,
) -> Result<CommitCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let [file] = input.actions.as_slice() else {
        return Err(Error::new("Expected one pipeline configuration"));
    };
    let filename = file.file_path.strip_prefix('/').unwrap_or(&file.file_path);
    if filename != ".gitlab-ci.yml" {
        return Err(Error::new("Expected the pipeline configuration file"));
    }
    let path = input.project_path.as_str();
    let editor = match (&input.start_branch, &file.last_commit_id) {
        (Some(_), Some(_)) => true,
        (None, None) => false,
        _ => return Err(Error::new("Expected a start branch and its commit ID")),
    };
    let project = if editor {
        ci_lint::editor_repository(&request.app, &request.headers, path)
            .await
            .map_err(graphql_error)?
            .0
    } else {
        let auth = authorize(&request.app, &request.headers, path)
            .await
            .map_err(graphql_error)?;
        auth.tx
            .commit()
            .await
            .map_err(|e| graphql_error(internal(e)))?;
        auth.project
    };
    let _guard = project_settings::writable(&request.app, &project)
        .await
        .map_err(graphql_error)?;
    if editor {
        ci_visibility::existing_reader(&request.app.db, &project)
            .await
            .map_err(graphql_error)?;
    }
    let operation = match file.action {
        CommitActionMode::Create => "create",
        CommitActionMode::Update => "update",
    };
    let batch = serde_json::from_value(json!({
        "branch": input.branch,
        "start_branch": input.start_branch,
        "commit_message": input.message,
        "actions": [{
            "action": operation,
            "file_path": filename,
            "content": file.content,
        }]
    }))
    .map_err(|e| graphql_error(internal(e)))?;
    let (_, sha) = edit::publish_batch(
        &request.app,
        &request.headers,
        &project.api_id.to_string(),
        batch,
        file.last_commit_id.as_deref(),
    )
    .await
    .map_err(graphql_error)?;
    Ok(CommitCreatePayload {
        commit: ConfigurationCommit {
            id: ID(sha.clone()),
            sha,
        },
        commit_pipeline_path: None,
        content: file.content.clone(),
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(InputObject)]
pub(in crate::v4) struct PagesMarkOnboardingCompleteInput {
    project_path: ID,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4) struct PagesMarkOnboardingCompletePayload {
    onboarding_complete: bool,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4) async fn onboarding(
    ctx: &Context<'_>,
    input: PagesMarkOnboardingCompleteInput,
) -> Result<PagesMarkOnboardingCompletePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let mut auth = authorize(&request.app, &request.headers, input.project_path.as_str())
        .await
        .map_err(graphql_error)?;
    // The local Pages workflow derives onboarding state from Pages jobs.
    // The wizard cannot mark an unconfigured project as deployed.
    let complete: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
            WHERE p.project_id=$1 AND j.pages_publish IS NOT NULL)",
    )
    .bind(auth.project.id)
    .fetch_one(&mut *auth.tx)
    .await
    .map_err(|e| graphql_error(internal(e)))?;
    auth.tx
        .commit()
        .await
        .map_err(|e| graphql_error(internal(e)))?;
    Ok(PagesMarkOnboardingCompletePayload {
        onboarding_complete: complete,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}
