//! CE's cherry-pick and revert dialogs post ordinary forms. Keep the
//! preparatory merge in the same disposable object database as REST previews.
use super::super::{resolve_sha, stock_merge_request};
use crate::{
    App,
    access::{WebResult, internal, missing},
    repository::{LIST_LIMIT, Repo},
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
    copy_merge_request_description: Option<String>,
}

// Several fast-forward merges can share a SHA. Use the oldest matching
// review and pass just its numeric ID through the redirect, never its body.
async fn picked_review(app: &App, repo: &Repo, sha: &str) -> WebResult<Option<i64>> {
    let output = repo
        .read(
            &[
                "for-each-ref",
                "--points-at",
                sha,
                "--format=%(refname:strip=3)",
                "refs/forge/merged/*/commit",
                "refs/forge/merged/*/squash",
                "refs/forge/merged/*/head",
            ],
            LIST_LIMIT,
        )
        .await?;
    let ids = std::str::from_utf8(&output)
        .map_err(internal)?
        .lines()
        .filter_map(|line| line.split_once('/')?.0.parse::<uuid::Uuid>().ok())
        .collect::<Vec<_>>();
    sqlx::query_scalar(
        "SELECT api_id FROM reviews WHERE project_id=$1 AND id=ANY($2)
        AND forge_merge_requests_available(project_id,$3) ORDER BY created_at,iid LIMIT 1",
    )
    .bind(repo.id)
    .bind(ids)
    .bind(&repo.actor)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)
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
    let picked_id = if review
        && matches!(direction, Direction::Pick)
        && input.copy_merge_request_description.is_some()
    {
        picked_review(&app, &repo, &sha).await?
    } else {
        None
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
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        query
            .append_pair("merge_request[source_branch]", &destination)
            .append_pair("merge_request[target_branch]", branch);
        if let Some(id) = picked_id {
            query.append_pair("cherry_picked_merge_request_id", &id.to_string());
        }
        format!("{path}/merge_requests/new?{}", query.finish())
    } else {
        format!("{path}/commit/{new}")
    };
    Ok(Redirect::to(&target).into_response())
}
