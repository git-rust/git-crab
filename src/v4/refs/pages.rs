use super::{branch_sort, branch_values, dated_references};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    v4::{bad_request, readable_repository, web_repository},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
    routing::get,
};
use chrono::{Months, Utc};
use futures_util::{StreamExt, TryStreamExt, stream};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap};

mod stock;

#[derive(Clone, Copy)]
enum Kind {
    Branches,
    Tags,
}

pub(crate) fn routes(stock_compare: bool) -> Router<App> {
    let routes = Router::new()
        .route(
            "/{owner}/{project}/-/branches",
            get(page)
                .post(stock::create)
                .layer(Extension(Kind::Branches)),
        )
        .route(
            "/{owner}/{project}/-/branches/{action}",
            get(page)
                .post(stock::delete)
                .layer(Extension(Kind::Branches)),
        )
        .route(
            "/{owner}/{project}/-/merged_branches",
            axum::routing::post(stock::delete_merged),
        )
        .route(
            "/{owner}/{project}/-/branches/diverging_commit_counts",
            get(branch_divergence),
        )
        .route(
            "/{owner}/{project}/-/tags",
            get(page).post(stock::create).layer(Extension(Kind::Tags)),
        )
        .route(
            "/{owner}/{project}/-/tags/{*action}",
            get(page).post(stock::delete).layer(Extension(Kind::Tags)),
        )
        .route(
            "/api/projects/{owner}/{project}/repository/branch-list",
            get(branch_list),
        )
        .route(
            "/api/projects/{owner}/{project}/repository/branch-divergence",
            get(branch_divergence),
        );
    if stock_compare {
        routes
    } else {
        routes.route(
            "/{owner}/{project}/-/compare",
            get(stock::compare).post(stock::compare),
        )
    }
}

#[derive(Serialize)]
struct Counts {
    behind: u64,
    ahead: u64,
}

async fn branch_divergence(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let (_, repo) = readable_repository(&app, &headers, &format!("{owner}/{name}")).await?;
    let names = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .filter(|(key, _)| key == "names[]" || key == "names")
        .map(|(_, value)| value.into_owned())
        .collect::<BTreeSet<_>>();
    if names.len() > 20
        || names
            .iter()
            .any(|name| name.is_empty() || name.len() > 1013)
    {
        return Err(bad_request("Expected up to 20 branch names"));
    }
    let mut counts = BTreeMap::new();
    if !names.is_empty()
        && let Some(head) = repo.commit(None).await?
    {
        let repo_ref = &repo;
        let base = &head;
        let rows = stream::iter(names.into_iter().map(|branch| async move {
            let name = format!("refs/heads/{branch}");
            let sha = match repo_ref.commit(Some(&name)).await {
                Ok(Some(sha)) => sha,
                Ok(None) => return Ok(None),
                Err(error) if error.0 == StatusCode::NOT_FOUND => return Ok(None),
                Err(error) => return Err(error),
            };
            let range = format!("{base}...{sha}");
            let output = repo_ref
                .read(&["rev-list", "--left-right", "--count", &range, "--"], 128)
                .await?;
            let line = std::str::from_utf8(&output).map_err(internal)?;
            let (behind, ahead) = line
                .trim()
                .split_once('\t')
                .ok_or_else(|| internal("invalid Git count"))?;
            let counts = Counts {
                behind: behind.parse().map_err(internal)?,
                ahead: ahead.parse().map_err(internal)?,
            };
            Ok(Some((branch, counts)))
        }))
        .buffer_unordered(4)
        .try_collect::<Vec<_>>()
        .await?;
        counts.extend(rows.into_iter().flatten());
    }
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(counts)).into_response())
}

async fn page(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    Path(fields): Path<HashMap<String, String>>,
) -> WebResult<Response> {
    let owner = fields.get("owner").ok_or_else(missing)?;
    let name = fields.get("project").ok_or_else(missing)?;
    let action = fields.get("action").map(String::as_str).unwrap_or_default();
    let canonical = match web_repository::owner(&app, &headers, owner, name).await {
        Ok(canonical) => canonical,
        Err(error) => {
            return crate::web::repository_route_login(
                &app,
                &headers,
                &axum::http::Method::GET,
                &uri,
                &format!("{owner}/{name}"),
                error,
            )
            .await;
        }
    };
    if &canonical != owner {
        let mut target = app.origin.clone();
        {
            let mut segments = target
                .path_segments_mut()
                .map_err(|_| internal("Invalid project base URL"))?;
            segments.clear().extend(canonical.split('/')).extend([
                name.as_str(),
                "-",
                match kind {
                    Kind::Branches => "branches",
                    Kind::Tags => "tags",
                },
            ]);
            if !action.is_empty() {
                segments.extend(action.split('/'));
            }
        }
        target.set_query(uri.query());
        return Ok(Redirect::temporary(target.as_str()).into_response());
    }
    if action == "new" {
        if web_repository::open(&app, &headers, owner, name)
            .await?
            .permission
            < Permission::Write
        {
            return Err(missing());
        }
    } else if matches!(kind, Kind::Branches)
        && !matches!(action, "" | "overview" | "active" | "stale" | "all")
    {
        return Err(missing());
    }
    stock::page(&app, &headers, owner, name, kind, action, &uri).await
}

#[derive(Default, Deserialize)]
struct BranchQuery {
    state: Option<String>,
    sort: Option<String>,
    search: Option<String>,
    page: Option<u32>,
}

async fn branch_list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name)): Path<(String, String)>,
    Query(query): Query<BranchQuery>,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(&app, &headers, &format!("{owner}/{name}")).await?;
    let data = branch_page(&project, &repo, &query).await?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(data)).into_response())
}

#[derive(Serialize)]
struct BranchGroup<'a> {
    state: &'a str,
    total: usize,
    branches: Vec<super::Branch>,
}

#[derive(Serialize)]
struct BranchPage<'a> {
    groups: Vec<BranchGroup<'a>>,
    pages: usize,
    page: u32,
}

async fn branch_page<'a>(
    project: &crate::v4::Project,
    repo: &crate::repository::Repo,
    query: &'a BranchQuery,
) -> WebResult<BranchPage<'a>> {
    let state = query.state.as_deref().unwrap_or("overview");
    if !matches!(state, "overview" | "active" | "stale" | "all") {
        return Err(bad_request("Unknown branch state"));
    }
    let default_sort = if state == "stale" {
        "updated_asc"
    } else {
        "updated_desc"
    };
    let sort = branch_sort(query.sort.as_deref().unwrap_or(default_sort))?;
    let page = query.page.unwrap_or(1);
    if page == 0 {
        return Err(bad_request("Page must be positive"));
    }
    let mut refs = dated_references(repo, "refs/heads/", sort, query.search.as_deref()).await?;
    let threshold = Utc::now()
        .checked_sub_months(Months::new(3))
        .ok_or_else(|| internal("Invalid date"))?
        .timestamp();
    let mut groups = Vec::new();
    let mut pages = 1;
    if state == "overview" {
        let (active, mut stale): (Vec<_>, Vec<_>) =
            refs.into_iter().partition(|(_, stamp)| *stamp >= threshold);
        stale.sort_by(|(a, at), (b, bt)| at.cmp(bt).then_with(|| a.name.cmp(&b.name)));
        for (name, items) in [("active", active), ("stale", stale)] {
            let total = items.len();
            if total > 0 {
                let first = items.into_iter().take(5).map(|(r, _)| r).collect();
                groups.push(BranchGroup {
                    state: name,
                    total,
                    branches: branch_values(repo, project, first).await?,
                });
            }
        }
    } else {
        refs.retain(|(_, stamp)| match state {
            "active" => *stamp >= threshold,
            "stale" => *stamp < threshold,
            _ => true,
        });
        let total = refs.len();
        pages = total.div_ceil(20).max(1);
        let rows = refs
            .into_iter()
            .skip((page as usize - 1).saturating_mul(20))
            .take(20)
            .map(|(r, _)| r)
            .collect();
        groups.push(BranchGroup {
            state,
            total,
            branches: branch_values(repo, project, rows).await?,
        });
    }
    Ok(BranchPage {
        groups,
        pages,
        page,
    })
}
