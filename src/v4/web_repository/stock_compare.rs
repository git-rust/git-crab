use super::{stock_merge_request::changes, stock_shell};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    repository::{Repo, reference_names},
    reviews::{Revisions, versions::Snapshot},
    v4::{self, Page, Project, commit_signature, compare, forks, refs, review_changes},
    web::escape,
};
use axum::{
    Form, Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode, Uri, header},
    response::{IntoResponse, Redirect, Response},
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{fmt::Write as _, path::PathBuf};
use url::{Position, Url};

const INDEX: &str = "/assets/webpack/pages.projects.compare.index.d569c3e9.chunk.js";
const SHOW: &str = "/assets/webpack/pages.projects.compare.show.f51e8cdc.chunk.js";
const SELECTOR: &str = "/assets/webpack/97915.ea09c4b5.chunk.js";
const SHOW_DEPS: [&str; 3] = [
    "/assets/webpack/17762.ebc2ba23.chunk.js",
    "/assets/webpack/6652.d6505e35.chunk.js",
    "/assets/webpack/85340.e10ecfdc.chunk.js",
];
const STYLE: &str = "/assets/page_bundles/compare_rapid_diffs-d5471407f2da9333bc33e8097c349b1d2e9474ea6c55b39a9b66e865858772a7.css";
const RAPID_STYLE: &str = "/assets/page_bundles/rapid_diffs-08dae6fc2ee22ac05fb15c507f46a6e521bbd56c99ab64487b0ecd72271014da.css";
const MERGE_STYLE: &str = "/assets/page_bundles/merge_requests-ece81a74836a4653ed448e6791eba24225da26d46b9fc5b71a9f115e8df0c853.css";
const FILE_LIMIT: u32 = 100;
const SIGNATURE_LIMIT: usize = 100;

#[derive(Default, Deserialize)]
pub(super) struct Params {
    #[serde(skip)]
    pub(super) options: changes::DiffOptions,
    from: Option<String>,
    to: Option<String>,
    from_project_id: Option<i64>,
    straight: Option<String>,
    search: Option<String>,
    only_branches: Option<bool>,
    old_path: Option<String>,
    new_path: Option<String>,
    offset: Option<usize>,
}

impl Params {
    fn straight(&self) -> bool {
        self.straight.as_deref() == Some("true")
    }
    fn query(&self) -> String {
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        if let Some(from) = &self.from {
            query.append_pair("from", from);
        }
        if let Some(to) = &self.to {
            query.append_pair("to", to);
        }
        if let Some(project) = self.from_project_id {
            query.append_pair("from_project_id", &project.to_string());
        }
        if self.straight() {
            query.append_pair("straight", "true");
        }
        query.finish()
    }
    fn range(&self) -> WebResult<(&str, &str)> {
        let valid = |reference: &str| {
            !reference.is_empty()
                && reference.len() <= 1024
                && !reference.contains(['\0', '\n', '\r'])
        };
        match (self.from.as_deref(), self.to.as_deref()) {
            (Some(from), Some(to)) if valid(from) && valid(to) => Ok((from, to)),
            _ => Err(v4::bad_request("Choose a source and target revision")),
        }
    }
}

pub(crate) fn routes(app: &App) -> Option<Router<App>> {
    (enabled(app, false) && enabled(app, true)).then(|| {
        Router::new()
            .route("/{owner}/{project}/-/compare", get(index).post(select))
            .route("/{owner}/{project}/-/refs", get(project_refs))
    })
}

fn enabled(app: &App, show: bool) -> bool {
    app.stock_ce_assets.as_ref().is_some_and(|assets| {
        assets.repository_pages
            && assets.contains(SELECTOR)
            && (if show {
                [SHOW, STYLE, RAPID_STYLE, MERGE_STYLE]
                    .into_iter()
                    .chain(SHOW_DEPS)
                    .all(|asset| assets.contains(asset))
            } else {
                assets.contains(INDEX)
            })
    })
}

async fn project_context(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
) -> WebResult<(Project, Repo)> {
    v4::readable_repository_for_route(app, headers, &format!("{owner}/{name}"), false).await
}

fn path(project: &Project) -> String {
    format!("/{}/{}", project.owner, project.name)
}

fn response_link(url: &Url) -> &str {
    &url[Position::BeforePath..]
}

async fn index(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    axum::extract::OriginalUri(uri): axum::extract::OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    match dispatch(&app, &headers, &owner, &name, "", &uri).await {
        Err(error) => {
            crate::web::repository_route_login(
                &app,
                &headers,
                &axum::http::Method::GET,
                &uri,
                &format!("{owner}/{name}"),
                error,
            )
            .await
        }
        result => result,
    }
}

async fn select(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Form(input): Form<Params>,
) -> WebResult<Response> {
    if crate::sessions::has_session_cookie(&headers)
        && !crate::sessions::same_origin(&app, &headers)
    {
        return Err(crate::access::WebError(
            axum::http::StatusCode::FORBIDDEN,
            "A same-origin comparison is required",
        ));
    }
    let (project, repo) = project_context(&app, &headers, &owner, &name).await?;
    let mut url = stock_shell::with_path(
        &app.origin,
        path(&project)
            .trim_start_matches('/')
            .split('/')
            .chain(["-", "compare"]),
    )?;
    if let Ok((from, to)) = input.range() {
        let _ = target(&app, &project, &repo, input.from_project_id).await?;
        let dots = if input.straight() { ".." } else { "..." };
        let range = format!("{from}{dots}{to}");
        url.path_segments_mut()
            .map_err(|_| internal("Invalid comparison URL"))?
            .extend(range.split('/'));
        if let Some(id) = input.from_project_id.filter(|id| *id != project.api_id) {
            url.query_pairs_mut()
                .append_pair("from_project_id", &id.to_string());
        }
    }
    Ok(Redirect::to(response_link(&url)).into_response())
}

async fn project_refs(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Query(input): Query<Params>,
) -> WebResult<Json<Value>> {
    let (_, repo) = project_context(&app, &headers, &owner, &name).await?;
    let search = input.search.unwrap_or_default().to_lowercase();
    let found = reference_names(&repo).await?;
    let select = |prefix| {
        found
            .iter()
            .filter_map(|value| value.strip_prefix(prefix))
            .filter(|value| value.to_lowercase().contains(&search))
            .take(100)
            .collect::<Vec<_>>()
    };
    if input.only_branches == Some(true) {
        return Ok(Json(json!(select("refs/heads/"))));
    }
    Ok(Json(
        json!({"Branches":select("refs/heads/"),"Tags":select("refs/tags/")}),
    ))
}

async fn target(
    app: &App,
    project: &Project,
    repo: &Repo,
    id: Option<i64>,
) -> WebResult<Option<Project>> {
    let Some(id) = id.filter(|id| *id != project.api_id) else {
        return Ok(None);
    };
    forks::comparison_member(app, project.id, &repo.actor, id).await?;
    super::find_from(app, &repo.actor, &id.to_string(), super::READABLE_PROJECTS)
        .await
        .map(Some)
}

async fn targets(app: &App, project: &Project, repo: &Repo, input: &Params) -> WebResult<Response> {
    let search = input.search.as_deref().unwrap_or_default();
    let rows = sqlx::query_as::<_, Project>(&format!(
        "SELECT {} {} WHERE (p.id=$2 OR forge_same_fork_network(p.id,$2))
         AND position(lower($3) in lower(p.owner || '/' || p.name))>0 ORDER BY p.id<>$2,p.owner,p.name LIMIT 100",
        v4::PROJECT_FIELDS, v4::READABLE_PROJECTS))
        .bind(&repo.actor).bind(project.id).bind(search).fetch_all(&app.db).await.map_err(internal)?;
    Ok(Json(
        rows.into_iter()
            .map(|row| {
                json!({"id":row.api_id,
        "full_name":format!("{} / {}", row.namespace_full_name,row.display_name),
        "full_path":format!("{}/{}",row.owner,row.name),
        "refs_url":format!("/{}/{}/-/refs",row.owner,row.name)})
            })
            .collect::<Vec<_>>(),
    )
    .into_response())
}

struct Comparison {
    repo: Repo,
    tips: Snapshot,
    _scratch: Option<tempfile::TempDir>,
}

impl Comparison {
    async fn load(
        app: &App,
        mut repo: Repo,
        other: Option<&Project>,
        input: &Params,
    ) -> WebResult<Self> {
        let (from, to) = input.range()?;
        let head = compare::resolve_revision(&repo, to).await?;
        let mut stage = None;
        let start = if let Some(other) = other {
            let other = Repo::authorized(app, repo.actor.clone(), other.id, Permission::Read)?;
            let from = compare::resolve_revision(&other, from).await?;
            let (scratch, path): (_, PathBuf) = compare::comparison_view(&repo, &other).await?;
            stage = Some(scratch);
            repo.path = path;
            from
        } else {
            compare::resolve_revision(&repo, from).await?
        };
        let base = if input.straight() {
            start.clone()
        } else {
            review_changes::common_ancestor(
                &repo,
                &Revisions {
                    base: start.clone(),
                    head: head.clone(),
                },
            )
            .await?
            .unwrap_or_else(|| start.clone())
        };
        Ok(Self {
            repo,
            tips: Snapshot {
                base_sha: base,
                start_sha: start,
                head_sha: head,
            },
            _scratch: stage,
        })
    }

    async fn commits(&self) -> WebResult<Vec<Value>> {
        refs::range_commits(&self.repo, &self.tips.start_sha, &self.tips.head_sha).await
    }

    async fn has_signature(&self, sha: &str) -> WebResult<bool> {
        let boundary = |bytes: &[u8]| bytes.windows(2).position(|pair| pair == b"\n\n");
        let prefix = self
            .repo
            .git_prefix(&["cat-file", "commit", sha], 64 * 1024, |bytes| {
                boundary(bytes).is_some()
            })
            .await?;
        let headers = &prefix[..boundary(&prefix).unwrap_or(prefix.len())];
        Ok(headers
            .split(|byte| *byte == b'\n')
            .any(|line| line.starts_with(b"gpgsig ")))
    }

    async fn signatures(&self, app: &App) -> WebResult<Response> {
        let mut signatures = Vec::new();
        for commit in self.commits().await?.iter().rev().take(SIGNATURE_LIMIT) {
            let sha = commit["id"]
                .as_str()
                .ok_or_else(|| internal("missing comparison commit ID"))?;
            if !self.has_signature(sha).await? {
                continue;
            }
            let (status, fingerprint) = match commit_signature::verify(app, &self.repo, sha).await {
                Ok(Some(verification)) => (verification.status, verification.fingerprint),
                Ok(None) => continue,
                Err(WebError(StatusCode::NOT_IMPLEMENTED, _)) => ("unsupported", None),
                Err(error) => return Err(error),
            };
            let (title, label, variant) = match status {
                "verified" => ("Verified commit", "Verified", "success"),
                "other_user" => ("Different user's signature", "Unverified", "neutral"),
                "unsupported" => ("Unsupported signature", "Unverified", "neutral"),
                _ => ("Unverified signature", "Unverified", "neutral"),
            };
            let description = match fingerprint {
                Some(key) => format!("SSH key fingerprint: {key}"),
                None => title.to_owned(),
            };
            let html = format!(
                r##"<a href="#" role="button" class="gl-badge badge badge-pill badge-{variant} signature-badge gl-inline-flex gl-align-middle" data-toggle="popover" data-title="{}" data-content="{}">{label}</a>"##,
                escape(title),
                escape(&description)
            );
            signatures.push(json!({"commit_sha":sha,"html":html}));
        }
        Ok((
            [(header::CACHE_CONTROL, "private, no-store")],
            Json(json!({"signatures":signatures})),
        )
            .into_response())
    }

    async fn diff(
        self,
        project: &Project,
        operation: &str,
        params: &Params,
    ) -> WebResult<Response> {
        let patch = review_changes::file_patch_for_view(
            &self.repo,
            Some(&self.tips.base_sha),
            &self.tips.head_sha,
            true,
            params.options.ignore_space,
        )
        .await?;
        diff_response(&self.repo, project, &self.tips, operation, params, &patch)
    }
}

pub(super) fn diff_response(
    repo: &Repo,
    project: &Project,
    tips: &Snapshot,
    operation: &str,
    params: &Params,
    patch: &[u8],
) -> WebResult<Response> {
    let (files, total) = review_changes::diff_page(
        patch,
        &Page {
            number: 1,
            size: FILE_LIMIT,
        },
        false,
    )?;
    match operation {
        "diff_files_metadata" => Ok(Json(
            json!({"diff_files":files.iter().map(changes::file_metadata).collect::<Vec<_>>() }),
        )
        .into_response()),
        "diffs_stats" => {
            let (added, removed) = files
                .iter()
                .map(changes::counts)
                .fold((0, 0), |(a, b), (x, y)| (a + x, b + y));
            Ok(Json(json!({"diffs_stats":{"added_lines":added,"removed_lines":removed,"diffs_count":files.len(),"real_size":total.to_string()},"has_encoded_file_paths":false})).into_response())
        }
        "diffs_stream" | "diff_file" => {
            let selected = operation == "diff_file";
            let project_path = path(project);
            let mut html = String::new();
            let mut lines = 6_000;
            let mut bytes = 1024 * 1024;
            for file in files
                .iter()
                .skip(params.offset.unwrap_or_default())
                .filter(|file| {
                    !selected
                        || (params.old_path.as_deref() == Some(file.old_path.as_ref())
                            && params.new_path.as_deref() == Some(file.new_path.as_ref()))
                })
            {
                let (sha, name) = if file.deleted_file {
                    (&tips.base_sha, &file.old_path)
                } else {
                    (&tips.head_sha, &file.new_path)
                };
                let project_url = repo
                    .project_url
                    .as_ref()
                    .ok_or_else(|| internal("missing comparison URL"))?;
                let link = stock_shell::with_path(
                    project_url,
                    project_path
                        .trim_start_matches('/')
                        .split('/')
                        .chain(["-", "blob", sha])
                        .chain(name.split('/')),
                )?;
                let used = file.diff.lines().take(lines + 1).count();
                let render = used <= lines && file.diff.len() <= bytes;
                if render {
                    lines -= used;
                    bytes -= file.diff.len();
                }
                changes::write_file(
                    &mut html,
                    file,
                    Some(response_link(&link)),
                    Some(tips),
                    render,
                    // Commit comments are anchored to a line or the timeline.
                    // File-level discussions are specific to merge requests.
                    false,
                    params.options.parallel,
                )?;
            }
            if selected && html.is_empty() {
                return Err(missing());
            }
            Ok((
                [
                    (header::CONTENT_TYPE, "text/html; charset=utf-8"),
                    (header::CACHE_CONTROL, "private, no-store"),
                    (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                    (
                        header::CONTENT_SECURITY_POLICY,
                        "default-src 'none'; frame-ancestors 'none'",
                    ),
                ],
                html,
            )
                .into_response())
        }
        _ => Err(missing()),
    }
}

// Use the same fork isolation, commit range and diff limits as Compare.
pub(super) async fn creation_preview(
    app: &App,
    repo: Repo,
    other: Option<&Project>,
    from: &str,
    to: &str,
) -> WebResult<(Vec<Value>, usize, String)> {
    let params = Params {
        from: Some(from.to_owned()),
        to: Some(to.to_owned()),
        ..Default::default()
    };
    let comparison = Comparison::load(app, repo, other, &params).await?;
    let commits = comparison.commits().await?;
    let patch = review_changes::file_patch(
        &comparison.repo,
        Some(&comparison.tips.base_sha),
        &comparison.tips.head_sha,
        true,
    )
    .await?;
    let (_, count) = review_changes::diff_page(&patch, &Page { number: 1, size: 0 }, false)?;
    Ok((commits, count as usize, comparison.tips.head_sha))
}

pub(crate) async fn dispatch(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    suffix: &str,
    uri: &Uri,
) -> WebResult<Response> {
    let Query(mut input) = Query::<Params>::try_from_uri(uri)
        .map_err(|_| v4::bad_request("Invalid comparison selection"))?;
    input.options = changes::DiffOptions::from_uri(uri);
    let (project, repo) = project_context(app, headers, owner, name).await?;
    if suffix == "target_projects" {
        return targets(app, &project, &repo, &input).await;
    }
    let other = target(app, &project, &repo, input.from_project_id).await?;
    if suffix == "signatures" {
        return Comparison::load(app, repo, other.as_ref(), &input)
            .await?
            .signatures(app)
            .await;
    }
    if matches!(
        suffix,
        "diff_files_metadata" | "diffs_stats" | "diffs_stream" | "diff_file"
    ) {
        return Comparison::load(app, repo, other.as_ref(), &input)
            .await?
            .diff(&project, suffix, &input)
            .await;
    }
    let show = !suffix.is_empty();
    if show {
        let (from, to, straight) = if let Some((from, to)) = suffix.split_once("...") {
            (from, to, false)
        } else if let Some((from, to)) = suffix.split_once("..") {
            (from, to, true)
        } else {
            return Err(missing());
        };
        input.from = Some(from.to_owned());
        input.to = Some(to.to_owned());
        input.straight = Some(straight.to_string());
    }
    let project_path = path(&project);
    let target_project = other.as_ref().unwrap_or(&project);
    let other_path = path(target_project);
    let identity = |item: &Project| {
        escape(&json!({"value":item.api_id,"text":format!("{} / {}",item.namespace_full_name,item.display_name)}).to_string())
    };
    let actor = repo.actor.clone();
    let root = escape(&format!("{project_path}/-/compare"));
    let source = identity(&project);
    let target = identity(target_project);
    let from = escape(input.from.as_deref().unwrap_or_default());
    let to = escape(input.to.as_deref().unwrap_or_default());
    let source_path = escape(&project_path);
    let other_path = escape(&other_path);
    let mut body = format!(
        r#"<div id="js-compare-selector" data-create-mr-path="" data-params-from="{from}" data-params-to="{to}"
 data-straight="{}" data-project-compare-index-path="{root}" data-project-merge-request-path=""
 data-source-project="{source}" data-source-project-refs-path="{source_path}/-/refs"
 data-target-project="{target}" data-target-project-refs-path="{other_path}/-/refs" data-target-projects-path="{root}/target_projects"></div>"#,
        input.straight()
    );
    let query = input.query();
    let endpoint = |action| format!("{project_path}/-/compare/{action}?{query}");
    if show {
        body = format!(
            r#"<div class="js-signature-container" data-signatures-path="{}">{body}</div>"#,
            escape(&endpoint("signatures"))
        );
    }
    let mut assets = format!(r#"<script defer src="{SELECTOR}"></script>"#);
    let (page_id, title) = if show {
        let comparison = Comparison::load(app, repo, other.as_ref(), &input).await?;
        let tips = &comparison.tips;
        if tips.start_sha == tips.head_sha {
            body.push_str(
                r#"<div class="gl-empty-state"><h2>There isn't anything to compare</h2></div>"#,
            );
        } else {
            let commits = comparison.commits().await?;
            body.push_str(r#"<ul class="content-list commit-list" data-testid="commit-list">"#);
            for (position, commit) in commits.iter().rev().enumerate() {
                let sha = commit["id"]
                    .as_str()
                    .ok_or_else(|| internal("missing comparison commit ID"))?;
                let id = escape(sha);
                let title = escape(commit["title"].as_str().unwrap_or_default());
                write!(body,r#"<li class="commit"><a class="commit-row-message" href="{source_path}/-/commit/{id}">{title}</a>"#).map_err(internal)?;
                if position < SIGNATURE_LIMIT && comparison.has_signature(sha).await? {
                    write!(
                        body,
                        r#"<span class="js-loading-signature-badge" data-commit-sha="{id}"></span>"#
                    )
                    .map_err(internal)?;
                }
                body.push_str("</li>");
            }
            body.push_str("</ul>");
            let data = escape(&json!({"diffs_stream_url":input.options.stream(&endpoint("diffs_stream")),"reload_stream_url":input.options.stream(&endpoint("diffs_stream")),
                "diffs_stats_endpoint":endpoint("diffs_stats"),"diff_files_endpoint":endpoint("diff_files_metadata"),
                "diff_file_endpoint":endpoint("diff_file"),"should_sort_metadata_files":false,"show_whitespace":!input.options.ignore_space,
                "diff_view_type":input.options.view(),"lazy":true,"file_by_file_mode":false}).to_string());
            write!(body,r#"<article aria-label="Changes view" class="rd-app" data-rapid-diffs="true" data-app-data="{data}">
 <header class="rd-app-header"><div class="rd-app-file-browser-toggle"><div data-file-browser-toggle></div></div><div data-after-browser-toggle></div><div class="rd-app-settings"><div data-view-settings></div></div></header>
 <div class="rd-app-body"><div class="rd-app-sidebar" data-file-browser></div><section class="rd-app-content" aria-label="Diff files"><div class="rd-app-diffs-list"><div data-commit-widget></div>
 <div data-hidden-files-warning></div><div data-diffs-overlay></div><div data-diffs-list-alert></div><div data-diffs-list></div><div data-file-by-file-navigation></div>
 <div class="rd-app-diffs-loading" data-list-loading hidden><div class="gl-spinner" role="status" aria-label="Loading"></div></div></div></section></div></article>"#).map_err(internal)?;
        }
        for style in [MERGE_STYLE, STYLE, RAPID_STYLE] {
            write!(assets, r#"<link rel="stylesheet" href="{style}">"#).map_err(internal)?;
        }
        for chunk in SHOW_DEPS.into_iter().chain([SHOW]) {
            write!(assets, r#"<script defer src="{chunk}"></script>"#).map_err(internal)?;
        }
        (
            "projects:compare:show",
            format!(
                "{} to {}",
                input.from.as_deref().unwrap_or_default(),
                input.to.as_deref().unwrap_or_default()
            ),
        )
    } else {
        write!(assets, r#"<script defer src="{INDEX}"></script>"#).map_err(internal)?;
        ("projects:compare:index", "Compare revisions".to_owned())
    };
    stock_shell::render(
        app,
        &project,
        &actor,
        stock_shell::Page {
            lang: crate::sessions::page_locale(headers),
            active: "compare",
            body: &body,
            assets: &assets,
            id: page_id,
            type_id: suffix,
            title: &title,
            reference: None,
            globals: None,
        },
    )
    .await
}
