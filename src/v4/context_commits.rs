use super::{
    Pagination, bad_request, input::NestedInput, issues, merge_requests, readable_repository, refs,
    repository_for,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, missing},
    repository::Repo,
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashSet;

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<Pagination>,
) -> WebResult<Response> {
    let (project, _) = readable_repository(&app, &headers, &id).await?;
    let page = query.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let review: uuid::Uuid =
        sqlx::query_scalar("SELECT id FROM reviews WHERE project_id=$1 AND iid=$2")
            .bind(project.id)
            .bind(iid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    let total: i64 =
        sqlx::query_scalar("SELECT count(*) FROM review_context_commits WHERE review_id=$1")
            .bind(review)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let mut rows:Vec<Value>=sqlx::query_scalar("SELECT details FROM review_context_commits WHERE review_id=$1 ORDER BY id LIMIT $2 OFFSET $3")
        .bind(review).bind(i64::from(page.size)).bind(page.offset() as i64)
        .fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    for item in &mut rows {
        let sha = item["id"].as_str().ok_or_else(missing)?;
        let path = format!("{}/{}/-/commit/{sha}", project.owner, project.name);
        let url = format!("{}{path}", app.origin);
        item["web_url"] = json!(url);
        item["commit_url"] = json!(url);
        item["commit_path"] = json!(format!("/{path}"));
        item["parent_ids"] = Value::Null;
        item["extended_trailers"] = Value::Null;
    }
    page.response(&app.origin, &uri, rows, total as u64)
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Commits {
    List(Vec<String>),
    Text(String),
}

#[derive(Deserialize)]
pub(super) struct Input {
    commits: Commits,
}

fn invalid() -> WebError {
    bad_request("One or more context commits' sha is not valid.")
}

async fn resolve(repo: &Repo, input: Input, add: bool) -> WebResult<Vec<String>> {
    let commits = match input.commits {
        Commits::List(items) => items,
        Commits::Text(text) => text.split(',').map(|s| s.trim().to_owned()).collect(),
    };
    if commits.is_empty() || (add && commits.len() > 20) {
        return Err(bad_request("Supply one to 20 context commits"));
    }
    let mut ids = Vec::new();
    let mut seen = HashSet::new();
    for oid in commits {
        if !(4..=40).contains(&oid.len()) || !oid.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(invalid());
        }
        let raw = repo
            .output(
                &[
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    &format!("{oid}^{{commit}}"),
                ],
                128,
            )
            .await?
            .ok_or_else(invalid)?;
        let id = super::files::edit::oid(&raw)?;
        if !id.starts_with(&oid.to_ascii_lowercase()) || !seen.insert(id.to_owned()) {
            return Err(invalid());
        }
        ids.push(id.to_owned());
    }
    Ok(ids)
}

pub(super) async fn write(
    State(app): State<App>,
    headers: HeaderMap,
    method: Method,
    Path((id, iid)): Path<(String, i64)>,
    NestedInput(input): NestedInput<Input>,
) -> WebResult<Response> {
    let (actor, token) = authenticated_v4(&app.db, &headers).await?;
    let (project, repo) = repository_for(&app, actor, &id).await?;
    let review = merge_requests::find_row(&app, project.id, iid).await?;
    if repo.permission < Permission::Write && repo.actor != review.author {
        return Err(issues::forbidden());
    }
    let add = method == Method::POST;
    let ids = resolve(&repo, input, add).await?;
    let mut details = if add {
        refs::commits(&repo, &ids).await?
    } else {
        Default::default()
    };
    let (mut tx, locked) = merge_requests::locked_review(&app, &repo, &review, &token).await?;
    if repo.permission < Permission::Write && repo.actor != locked.author {
        return Err(issues::forbidden());
    }
    if !add {
        sqlx::query("DELETE FROM review_context_commits WHERE review_id=$1 AND sha=ANY($2)")
            .bind(review.id)
            .bind(ids)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
        tx.commit().await.map_err(internal)?;
        return Ok(StatusCode::NO_CONTENT.into_response());
    }
    let mut created = Vec::new();
    for id in ids {
        let commit = details.remove(&id).ok_or_else(invalid)?;
        let inserted=sqlx::query("INSERT INTO review_context_commits(review_id,sha,details) VALUES($1,$2,$3) ON CONFLICT DO NOTHING")
            .bind(review.id).bind(id).bind(&commit).execute(&mut *tx).await.map_err(internal)?.rows_affected();
        if inserted == 0 {
            return Err(bad_request("Context commit already added"));
        }
        created.push(commit);
    }
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(created)).into_response())
}
