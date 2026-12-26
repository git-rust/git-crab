//! CE's cherry-pick and revert dialogs post ordinary forms. Keep the
//! preparatory merge in the same disposable object database as REST previews.
use super::super::{resolve_sha, stock_merge_request};
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::{
        Project, bad_request,
        commit_preview::{self, Direction, Outcome},
        files::edit::{TreeUpdate, publish_tree},
        lifecycle, merge_request_access,
        refs::{self, write},
    },
    web::escape,
};
use axum::{
    Extension, Form, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Redirect, Response},
    routing::post,
};
use serde::Deserialize;
use serde_json::json;

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/{owner}/{project}/-/commit/{sha}/cherry_pick",
            post(submit).layer(Extension(Direction::Pick)),
        )
        .route(
            "/{owner}/{project}/-/commit/{sha}/revert",
            post(submit).layer(Extension(Direction::Revert)),
        )
}

pub(in crate::v4::web_repository) fn modals(project: &Project, sha: &str, merged: bool) -> String {
    let path = format!("{}/{}", project.owner, project.name);
    let branches = format!("/{path}/-/refs?only_branches=true");
    let projects = json!([{"id":project.api_id.to_string(),"name":path,"refs_url":branches}]);
    let path = escape(&path);
    let common = format!(
        r#"data-branch="{}" data-push-code="true" data-branch-collaboration="false" data-existing-branch="" data-branches-endpoint="{}""#,
        escape(&project.default_branch),
        escape(&branches)
    );
    let subject = if merged { "merge request" } else { "commit" };
    let pick = format!(
        r#"<div class="js-cherry-pick-commit-modal" data-title="Cherry-pick this {subject}" data-endpoint="/{path}/-/commit/{sha}/cherry_pick" data-target-project-id="{}" data-target-project-name="{path}" data-projects="{}" {common}></div>"#,
        project.api_id,
        escape(&projects.to_string())
    );
    if merged {
        return pick;
    }
    format!(
        r#"{pick}<div class="js-revert-commit-modal" data-title="Revert this commit" data-endpoint="/{path}/-/commit/{sha}/revert" {common}></div>"#
    )
}

#[derive(Deserialize)]
struct ChangeForm {
    target_project_id: Option<i64>,
    start_branch: String,
    create_merge_request: Option<String>,
}

async fn submit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, reference)): Path<(String, String, String)>,
    Extension(direction): Extension<Direction>,
    Form(input): Form<ChangeForm>,
) -> WebResult<Response> {
    stock_merge_request::form::check_origin(&app, &headers)?;
    let (project, repo, token) =
        write::writable(&app, &headers, &format!("{owner}/{project}")).await?;
    if input
        .target_project_id
        .is_some_and(|id| id != project.api_id)
    {
        return Err(missing());
    }
    // A checked CE checkbox serializes as a non-empty string. Only an
    // unchecked box (omitted field) requests a direct branch update.
    let review = input.create_merge_request.is_some();
    let _guard = lifecycle::lock(&app, repo.id, false).await?;
    {
        let mut db = app.db.acquire().await.map_err(internal)?;
        lifecycle::writable(&mut db, repo.id).await?;
        if review && !merge_request_access::existing_access(&mut db, repo.id, &repo.actor).await? {
            return Err(missing());
        }
    }
    let sha = resolve_sha(&repo, &reference).await?;
    let commit = refs::commits(&repo, std::slice::from_ref(&sha))
        .await?
        .remove(&sha)
        .ok_or_else(missing)?;
    if commit["parent_ids"].as_array().is_none_or(Vec::is_empty) {
        return Err(bad_request("Expected a commit with a parent"));
    }
    let (prefix, message, author_name, author_email) = match direction {
        Direction::Pick => (
            "cherry-pick",
            format!(
                "{}\n\n(cherry picked from commit {sha})\n",
                commit["message"].as_str().ok_or_else(missing)?.trim_end()
            ),
            commit["author_name"].as_str(),
            commit["author_email"].as_str(),
        ),
        Direction::Revert => (
            "revert",
            format!(
                "Revert \"{}\"\n\nThis reverts commit {sha}.\n",
                commit["title"].as_str().ok_or_else(missing)?
            ),
            None,
            None,
        ),
    };
    let branch = &input.start_branch;
    let destination = if review {
        format!("{prefix}-{}", &sha[..8])
    } else {
        branch.to_owned()
    };
    let full = write::new_name(&repo, "refs/heads/", &destination).await?;
    if review
        && repo
            .output(&["show-ref", "--verify", "--hash", "--", &full], 128)
            .await?
            .is_some()
    {
        return Err(bad_request("Review branch already exists"));
    }
    let change = match commit_preview::prepare(&repo, &sha, branch, direction, review).await? {
        Outcome::Applied(change) => change,
        Outcome::Rejected { message, .. } => {
            return Ok((StatusCode::BAD_REQUEST, message).into_response());
        }
    };
    let new = publish_tree(
        &app,
        &repo,
        token,
        &change.stage,
        TreeUpdate {
            tree: &change.tree,
            parent: Some(&change.head),
            full: &full,
            old: (!review).then_some(change.head.as_str()),
            message: &message,
            author_name,
            author_email,
        },
    )
    .await?;
    let path = format!("/{}/{}/-", project.owner, project.name);
    let target = if review {
        let query = url::form_urlencoded::Serializer::new(String::new())
            .append_pair("merge_request[source_branch]", &destination)
            .append_pair("merge_request[target_branch]", branch)
            .finish();
        format!("{path}/merge_requests/new?{query}")
    } else {
        format!("{path}/commit/{new}")
    };
    Ok(Redirect::to(&target).into_response())
}
