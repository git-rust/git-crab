use super::{Pagination, readable_repository_for_content};
use crate::{
    App,
    access::{WebResult, missing},
    repository::{Repo, tree_entries},
};
use axum::{
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
};
use serde::Deserialize;
use serde_json::json;

#[derive(Deserialize)]
pub(super) struct TreeQuery {
    #[serde(flatten)]
    pagination: Pagination,
    #[serde(rename = "ref")]
    reference: Option<String>,
    #[serde(default)]
    path: String,
    #[serde(default, deserialize_with = "super::boolean")]
    recursive: bool,
}

pub(super) async fn resolve(repo: &Repo, reference: Option<&str>) -> WebResult<String> {
    let Some(name) = reference else {
        return repo.commit(None).await?.ok_or_else(missing);
    };
    if name.len() > 1024 || name.is_empty() || name.contains('\0') {
        return Err(missing());
    }
    if name == "HEAD" {
        return repo.commit(None).await?.ok_or_else(missing);
    }
    let names = if name.starts_with("refs/") {
        vec![name.to_string()]
    } else {
        vec![format!("refs/heads/{name}"), format!("refs/tags/{name}")]
    };
    for reference in names {
        if !(reference.starts_with("refs/heads/") || reference.starts_with("refs/tags/")) {
            continue;
        }
        match repo.commit(Some(&reference)).await {
            Ok(Some(sha)) => return Ok(sha),
            Err(crate::access::WebError(axum::http::StatusCode::NOT_FOUND, _)) | Ok(None) => {}
            Err(other) => return Err(other),
        }
    }
    if name.len() == 40 && name.bytes().all(|b| b.is_ascii_hexdigit()) {
        let output = repo
            .read(
                &[
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    &format!("{name}^{{commit}}"),
                ],
                128,
            )
            .await?;
        return Ok(String::from_utf8_lossy(&output).trim().to_owned());
    }
    Err(missing())
}

pub(super) async fn resolve_commit(repo: &Repo, reference: &str) -> WebResult<String> {
    resolve(repo, Some(reference))
        .await
        .map_err(|error| super::not_found_as(error, "404 Commit Not Found"))
}

pub(super) async fn tree(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<TreeQuery>,
) -> WebResult<Response> {
    let (_, repo) = readable_repository_for_content(&app, &headers, &id).await?;
    let page = q.pagination.validate()?;
    let commit = resolve(&repo, q.reference.as_deref()).await?;
    let entries = tree_entries(&repo, &commit, &q.path, q.recursive).await?;
    let total = entries.len() as u64;
    let items = page
        .slice(entries)
        .into_iter()
        .map(|entry| {
            let name = entry.name.rsplit('/').next().unwrap_or(&entry.name);
            let path = if q.path.is_empty() {
                entry.name.clone()
            } else {
                format!("{}/{}", q.path, entry.name)
            };
            json!({"id":entry.id,"name":name,"path":path,"type":entry.kind,"mode":entry.mode})
        })
        .collect();
    page.response(&app.origin, &uri, items, total)
}
