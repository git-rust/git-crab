use super::{Page, bad_request, json, readable_repository_for_content, refs, review_changes, tree};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    repository::Repo,
    reviews::Revisions,
};
use axum::{
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Deserialize)]
pub(super) struct Compare {
    from: String,
    to: String,
    from_project_id: Option<i64>,
    #[serde(default, deserialize_with = "super::boolean")]
    straight: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    unidiff: bool,
}

#[derive(Serialize)]
struct Comparison<'a> {
    commit: Option<&'a Value>,
    commits: &'a [Value],
    diffs: Vec<review_changes::Diff<'a>>,
    compare_timeout: bool,
    compare_same_ref: bool,
    web_url: String,
}

impl Comparison<'_> {
    fn response(&self) -> WebResult<Response> {
        json::response(self).map_err(|error| {
            if error.0 == StatusCode::PAYLOAD_TOO_LARGE {
                WebError(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "Comparison exceeds 8 MiB; choose a smaller commit range",
                )
            } else {
                error
            }
        })
    }
}

/// Prefer refs (including hex-named branches) over unambiguous commit prefixes.
pub(super) async fn resolve_revision(repo: &Repo, name: &str) -> WebResult<String> {
    match tree::resolve(repo, Some(name)).await {
        Err(WebError(StatusCode::NOT_FOUND, _)) if name.len() < 40 => {
            super::web_repository::resolve_sha(repo, name).await
        }
        result => result,
    }
}

pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Compare>,
) -> WebResult<Response> {
    let (project, mut repo) = readable_repository_for_content(&app, &headers, &id).await?;
    let to = resolve_revision(&repo, &q.to).await?;
    let other = q.from_project_id.filter(|n| *n != project.api_id);
    let url = app
        .origin
        .join(&format!("{}/{}", project.owner, project.name))
        .map_err(internal)?;
    let from;
    let _scratch;
    if let Some(number) = other {
        let base_id = super::forks::comparison_member(&app, repo.id, &repo.actor, number).await?;
        let base = Repo::authorized(&app, repo.actor.clone(), base_id, Permission::Read)?;
        from = resolve_revision(&base, &q.from).await?;
        // Resolve each name in its own repository before combining object stores.
        let (stage, path) = comparison_view(&repo, &base).await?;
        repo.path = path;
        _scratch = stage;
    } else {
        from = resolve_revision(&repo, &q.from).await?;
    }
    let response = render(&repo, from, to, url, other, &q).await?;
    if let Some(n) = other {
        super::forks::comparison_member(&app, repo.id, &repo.actor, n).await?;
    }
    Ok(response)
}

/// A private, short-lived bare repository reads the two object stores without
/// fetching, creating refs, or installing alternates in either live project.
pub(crate) async fn comparison_view(
    repo: &Repo,
    base: &Repo,
) -> WebResult<(tempfile::TempDir, std::path::PathBuf)> {
    object_view(repo, Some(base)).await
}

pub(in crate::v4) async fn object_view(
    repo: &Repo,
    base: Option<&Repo>,
) -> WebResult<(tempfile::TempDir, std::path::PathBuf)> {
    let stage = tempfile::Builder::new()
        .prefix("compare-")
        .tempdir_in(repo.staging()?)
        .map_err(internal)?;
    let view = stage.path().join("view.git");
    let initialized = crate::projects::git()
        .args(["init", "--bare", "--template="])
        .arg(&view)
        .output()
        .await
        .map_err(internal)?;
    if !initialized.status.success() {
        return Err(internal("initialize comparison repository"));
    }
    // Constant relative alternate names also support storage roots containing a colon or newline.
    let mut alternates = String::from("../../head\n");
    if let Some(base) = base {
        std::os::unix::fs::symlink(
            base.path.join("objects").canonicalize().map_err(internal)?,
            stage.path().join("base"),
        )
        .map_err(internal)?;
        alternates.push_str("../../base\n");
    }
    std::os::unix::fs::symlink(
        repo.path.join("objects").canonicalize().map_err(internal)?,
        stage.path().join("head"),
    )
    .map_err(internal)?;
    std::fs::write(view.join("objects/info/alternates"), alternates).map_err(internal)?;
    Ok((stage, view))
}

async fn render(
    repo: &Repo,
    from: String,
    to: String,
    mut url: url::Url,
    other: Option<i64>,
    q: &Compare,
) -> WebResult<Response> {
    let same = from == to;
    let tips = Revisions {
        base: from,
        head: to,
    };
    let ancestor = if !same && !q.straight {
        review_changes::common_ancestor(repo, &tips).await?
    } else {
        None
    };
    let base = ancestor.as_deref().unwrap_or(&tips.base);
    // The returned link must reopen the same comparison, including the first
    // revision selected by a three-dot comparison.
    let dots = if q.straight { ".." } else { "..." };
    let range = format!("{base}{dots}{}", tips.head);
    url.path_segments_mut()
        .map_err(|_| internal("Invalid comparison URL"))?
        .extend(["-", "compare", &range]);
    if let Some(n) = other {
        url.query_pairs_mut()
            .append_pair("from_project_id", &n.to_string());
    }
    let commits = refs::range_commits(repo, &tips.base, &tips.head).await?;
    let mut response = Comparison {
        commit: commits.last(),
        commits: &commits,
        diffs: Vec::new(),
        compare_timeout: false,
        compare_same_ref: same,
        web_url: url.into(),
    };
    if !same {
        let bytes = match review_changes::file_patch(repo, Some(base), &tips.head, true).await {
            Ok(bytes) => bytes,
            Err(WebError(StatusCode::PAYLOAD_TOO_LARGE | StatusCode::GATEWAY_TIMEOUT, _)) => {
                response.compare_timeout = true;
                return response.response();
            }
            Err(error) => return Err(error),
        };
        let page = Page {
            number: 1,
            size: 1000,
        };
        let (files, total) = review_changes::repository_diff_page(&bytes, &page, q.unidiff)?;
        response.compare_timeout = total > u64::from(page.size);
        response.diffs = files;
        match response.response() {
            Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => {
                response.diffs.clear();
                response.compare_timeout = true;
                response.response()
            }
            other => other,
        }
    } else {
        response.response()
    }
}

pub(super) async fn merge_base(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    axum::extract::OriginalUri(uri): axum::extract::OriginalUri,
) -> WebResult<Response> {
    let (_, repo) = readable_repository_for_content(&app, &headers, &id).await?;
    let mut names = Vec::new();
    for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or("").as_bytes()) {
        match key.as_ref() {
            "refs[]" => names.push(value.into_owned()),
            "refs" => names.extend(value.split(',').map(str::to_owned)),
            _ => {}
        }
    }
    if names.len() == 1 {
        return Err(bad_request("Provide at least 2 refs"));
    }
    if names.is_empty() || names.len() > 32 {
        return Err(bad_request("Supply between two and 32 refs"));
    }
    let mut shas = Vec::with_capacity(names.len());
    let mut unknown = Vec::new();
    for name in names {
        match tree::resolve(&repo, Some(&name)).await {
            Ok(sha) => shas.push(sha),
            Err(WebError(StatusCode::NOT_FOUND, _)) => unknown.push(name),
            Err(error) => return Err(error),
        }
    }
    if !unknown.is_empty() {
        let noun = if unknown.len() == 1 { "ref" } else { "refs" };
        let message = format!("Could not find {noun}: {}", unknown.join(", "));
        let mut response = json::response(&serde_json::json!({"message": message}))?;
        *response.status_mut() = StatusCode::BAD_REQUEST;
        return Ok(response);
    }
    let mut args = vec!["merge-base", "--octopus"];
    args.extend(shas.iter().map(String::as_str));
    let (status, out) = repo.run(crate::projects::git(), &args, 128).await?;
    if status.code() == Some(1) {
        return Err(crate::access::missing());
    }
    if !status.success() {
        return Err(crate::access::internal("git merge-base failed"));
    }
    let sha = std::str::from_utf8(&out)
        .map_err(crate::access::internal)?
        .trim()
        .to_owned();
    let mut commits = refs::commits(&repo, std::slice::from_ref(&sha)).await?;
    json::response(&commits.remove(&sha).ok_or_else(crate::access::missing)?)
}
