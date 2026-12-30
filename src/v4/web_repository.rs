use super::{
    READABLE_PROJECTS, VISIBLE_PROJECTS,
    files::{lookup_blob, raw_from_repo},
    find_from, open_repository, readable_repository, readable_repository_for_route, refs,
    review_changes, tree, viewer,
};
use crate::{
    App,
    access::{WebResult, identify, internal, missing},
    repository::{LIST_LIMIT, Repo, clean_path, reference_names, tree_entries},
    reviews::Revisions,
};
use axum::{
    Json,
    http::{HeaderMap, StatusCode, Uri, header},
    response::{IntoResponse, Redirect, Response},
};
use serde_json::json;

pub(crate) use super::commit_comments::post as post_commit_comment;
pub(super) mod markdown;
pub(crate) mod stock_artifacts;
mod stock_blob;
mod stock_commit;
pub(crate) use stock_commit::change::routes as commit_action_routes;
pub(crate) mod stock_compare;
mod stock_contributors;
pub(crate) mod stock_editor;
pub(crate) mod stock_environment;
pub(crate) mod stock_job;
pub(crate) mod stock_lists;
pub(crate) mod stock_merge_request;
mod stock_network;
mod stock_overview;
pub(crate) mod stock_pipeline;
pub(crate) mod stock_shell;

fn human_bytes(bytes: u64) -> String {
    if bytes < 1024 {
        format!("{bytes} B")
    } else if bytes < 1024 * 1024 {
        format!("{:.1} KiB", bytes as f64 / 1024.0)
    } else {
        format!("{:.1} MiB", bytes as f64 / (1024.0 * 1024.0))
    }
}

pub(crate) fn guest(headers: &HeaderMap) -> &'static str {
    if headers.contains_key(header::AUTHORIZATION) || headers.contains_key("private-token") {
        ""
    } else {
        "guest=true"
    }
}

pub(crate) async fn public_metadata(app: &App, path: &str) -> WebResult<bool> {
    match find_from(app, "", path, VISIBLE_PROJECTS).await {
        Ok(_) => Ok(true),
        Err(error) if error.0 == StatusCode::NOT_FOUND => Ok(false),
        Err(error) => Err(error),
    }
}

pub(crate) async fn owner(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
) -> WebResult<String> {
    Ok(home_owner(app, headers, owner, name, false).await?.0)
}

pub(crate) async fn home_owner(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    allow_metadata: bool,
) -> WebResult<(String, bool)> {
    let user = viewer(app, headers).await?;
    let path = format!("{owner}/{name}");
    let scope = if allow_metadata {
        VISIBLE_PROJECTS
    } else {
        READABLE_PROJECTS
    };
    match find_from(app, &user, &path, scope).await {
        Ok(project) if allow_metadata || project.code_visible() => {
            let metadata_only = !project.code_visible();
            Ok((project.owner, metadata_only))
        }
        Ok(_) => Err(missing()),
        Err(err) if user.is_empty() && err.0 == StatusCode::NOT_FOUND => {
            // Existing private HTTP Basic clients negotiate their credentials
            // from a challenge on the project URL.
            identify(&app.db, headers).await?;
            Err(err)
        }
        Err(err) => Err(err),
    }
}

pub(crate) async fn open(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
) -> WebResult<Repo> {
    Ok(
        readable_repository(app, headers, &format!("{owner}/{name}"))
            .await?
            .1,
    )
}

pub(crate) async fn stock_project_overview(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    project: &str,
) -> WebResult<Response> {
    let actor = viewer(app, headers).await?;
    let project = find_from(app, &actor, &format!("{owner}/{project}"), VISIBLE_PROJECTS).await?;
    if !project.code_visible() {
        return stock_blob::overview(
            app,
            &project,
            &actor,
            crate::sessions::page_locale(headers),
            stock_overview::View::Activity(headers),
        )
        .await;
    }
    let (project, repo) = open_repository(app, actor, project)?;
    stock_blob::project(app, &project, &repo, crate::sessions::page_locale(headers)).await
}

pub(crate) async fn legacy_blob(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    uri: &Uri,
) -> WebResult<Option<Response>> {
    let params = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes());
    let param = |name: &str| params.clone().find_map(|(k, v)| (k == name).then_some(v));
    let kind = match param("view").as_deref() {
        Some("commit") => {
            let sha = param("sha").ok_or_else(missing)?;
            let (_, repo) = readable_repository(app, headers, &format!("{owner}/{name}")).await?;
            let sha = resolve_sha(&repo, &sha).await?;
            let url = stock_shell::with_path(
                &app.origin,
                owner.split('/').chain([name, "-", "commit", &sha]),
            )?;
            return Ok(Some(Redirect::temporary(url.path()).into_response()));
        }
        Some("history") => "commits",
        Some("file") => "blob",
        None if param("file").is_some() => "blob",
        None if param("ref").is_some() || param("path").is_some() => "tree",
        Some("tree") => "tree",
        Some("new-file") => "new",
        Some("edit-file") => "edit",
        _ => return Ok(None),
    };
    let (project, _) = readable_repository(app, headers, &format!("{owner}/{name}")).await?;
    let raw = param("ref");
    let (reference, namespace) = match raw.as_deref() {
        None | Some("HEAD") | Some("") => (project.default_branch.as_str(), Some("heads")),
        Some(r) if r.starts_with("refs/heads/") => (&r[11..], Some("heads")),
        Some(r) if r.starts_with("refs/tags/") => (&r[10..], Some("tags")),
        Some(r) => (r, None),
    };
    let path = param("path").or_else(|| param("file")).unwrap_or_default();
    clean_path(&path)?;
    let mut url = stock_shell::with_path(
        &app.origin,
        owner
            .split('/')
            .chain([name, "-", kind])
            .chain(reference.split('/'))
            .chain(path.split('/').filter(|s| !s.is_empty())),
    )?;
    if let Some(namespace) = namespace {
        url.query_pairs_mut().append_pair("ref_type", namespace);
    }
    for (key, value) in params.filter(|(k, _)| {
        matches!(
            k.as_ref(),
            "blame" | "ignore_revs" | "plain" | "line" | "file_name" | "template"
        )
    }) {
        url.query_pairs_mut().append_pair(&key, &value);
    }
    Ok(Some(
        Redirect::temporary(&url[url::Position::BeforePath..]).into_response(),
    ))
}

pub(crate) async fn history_root(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    project: &str,
) -> WebResult<Response> {
    let (info, _) = readable_repository(app, headers, &format!("{owner}/{project}")).await?;
    let mut url = app.origin.clone();
    url.path_segments_mut()
        .map_err(|_| internal("Invalid project URL"))?
        .clear()
        .extend(info.owner.split('/'))
        .push(project)
        .push("-")
        .push("commits")
        .extend(info.default_branch.split('/'));
    Ok((
        StatusCode::FOUND,
        [
            (header::LOCATION, url.path()),
            (header::CACHE_CONTROL, "no-store"),
        ],
    )
        .into_response())
}

pub(super) fn extract<'a>(
    tail: &'a str,
    refs: &'a [String],
    ref_type: Option<&str>,
) -> Option<(&'a str, &'a str)> {
    let (first, rest) = tail.split_once('/').unwrap_or((tail, ""));
    if (first.len() == 40 && first.bytes().all(|b| b.is_ascii_hexdigit())) || first == "HEAD" {
        return Some((first, rest));
    }
    refs.iter()
        .filter_map(|qualified| {
            let (kind, name) = qualified.strip_prefix("refs/")?.split_once('/')?;
            if ref_type.is_some_and(|t| kind != t) {
                return None;
            }
            let suffix = tail.strip_prefix(name)?;
            let path = if suffix.is_empty() {
                ""
            } else {
                suffix.strip_prefix('/')?
            };
            Some((name.len(), kind == "heads", qualified.as_str(), path))
        })
        .max_by_key(|(length, branch, _, _)| (*length, *branch))
        .map(|(_, _, reference, path)| (reference, path))
}

/// The `ref_type` that names the namespace of a qualified reference. A SHA or HEAD has none.
fn reference_type(reference: &str) -> Option<&'static str> {
    if reference.starts_with("refs/heads/") {
        Some("heads")
    } else if reference.starts_with("refs/tags/") {
        Some("tags")
    } else {
        None
    }
}

fn logs_reference<'a>(
    tail: &'a str,
    refs: &'a [String],
    ref_type: Option<&str>,
) -> Option<(&'a str, &'a str)> {
    tail.rmatch_indices("/logs_tree/")
        .find_map(|(end, separator)| {
            let (reference, remainder) = extract(&tail[..end], refs, ref_type)?;
            remainder
                .is_empty()
                .then_some((reference, &tail[end + separator.len()..]))
        })
}

pub(crate) async fn logs_tree(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    project: &str,
    tail: &str,
    uri: &Uri,
) -> WebResult<Response> {
    const PAGE_SIZE: usize = 25;
    let mut format = None;
    let mut ref_type = None;
    let mut offset = 0;
    for (name, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        match name.as_ref() {
            "format" => format = Some(value),
            "ref_type" => {
                ref_type = match value.as_ref() {
                    "heads" | "HEADS" => Some("heads"),
                    "tags" | "TAGS" => Some("tags"),
                    _ => None,
                }
            }
            "offset" => offset = value.parse::<i64>().unwrap_or_default(),
            _ => {}
        }
    }
    if format.as_deref() != Some("json") {
        return Err(missing());
    }
    clean_path(tail.trim_end_matches('/'))?;
    let (_, repo) =
        readable_repository_for_route(app, headers, &format!("{owner}/{project}"), false).await?;
    let names = reference_names(&repo).await?;
    let (reference, path) = logs_reference(tail, &names, ref_type).ok_or_else(missing)?;
    let path = path.trim_end_matches('/');
    let tip = tree::resolve(&repo, Some(reference)).await?;
    let mut entries = tree_entries(&repo, &tip, path, false).await?;
    entries.sort_by_key(|entry| entry.kind == "commit");
    let Ok(offset) = usize::try_from(offset) else {
        return Ok(([(header::CACHE_CONTROL, "no-store")], Json(json!([]))).into_response());
    };
    let has_more = entries.len().saturating_sub(offset) > PAGE_SIZE;
    let mut hits = Vec::new();
    for entry in entries.into_iter().skip(offset).take(PAGE_SIZE) {
        let full_path = if path.is_empty() {
            entry.name.clone()
        } else {
            format!("{path}/{}", entry.name)
        };
        if let Some(id) = refs::last_path_commit(&repo, &tip, &full_path).await? {
            hits.push((entry.name, id));
        }
    }
    let mut ids: Vec<_> = hits.iter().map(|(_, id)| id.clone()).collect();
    ids.sort_unstable();
    ids.dedup();
    let metadata = refs::commits(&repo, &ids).await?;
    let project_path = repo
        .project_url
        .as_ref()
        .ok_or_else(|| internal("Missing project URL"))?
        .path();
    let rows: Vec<_> = hits.into_iter().filter_map(|(name, id)| {
        let commit = metadata.get(&id)?;
        Some(json!({
            "file_name": name,
            "commit": commit,
            "commit_path": format!("{project_path}/-/commit/{id}"),
            "commit_title_html": crate::web::escape(commit["title"].as_str().unwrap_or_default()),
        }))
    }).collect();
    let mut response = ([(header::CACHE_CONTROL, "no-store")], Json(rows)).into_response();
    if has_more {
        response
            .headers_mut()
            .insert("more-logs-offset", (offset + PAGE_SIZE).into());
    }
    Ok(response)
}

// The commit web route accepts a hexadecimal object ID, including an unambiguous
// abbreviation. A branch with a hexadecimal name is not an object-ID alias.
pub(super) async fn resolve_sha(repo: &Repo, id: &str) -> WebResult<String> {
    if id.len() < 7 {
        return Err(missing());
    }
    resolve_commit_prefix(repo, id).await
}

pub(super) async fn resolve_commit_prefix(repo: &Repo, id: &str) -> WebResult<String> {
    if !(4..=40).contains(&id.len()) || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(missing());
    }
    let ids = repo
        .read(&["rev-parse", &format!("--disambiguate={id}")], 4096)
        .await?;
    let mut candidates = ids.split(|b| *b == b'\n').filter(|id| !id.is_empty());
    let first = candidates.next().ok_or_else(missing)?;
    if candidates.next().is_some() {
        return Err(missing());
    }
    let object = std::str::from_utf8(first).map_err(crate::access::internal)?;
    if repo.read(&["cat-file", "-t", object], 16).await? != b"commit\n" {
        return Err(missing());
    }
    Ok(object.to_owned())
}

async fn commit_page(
    app: &App,
    project: &super::Project,
    repo: &Repo,
    headers: &HeaderMap,
    tail: &str,
    uri: &Uri,
) -> WebResult<Response> {
    if let Some((reference, operation)) = tail.split_once('/') {
        let sha = resolve_sha(repo, reference).await?;
        return stock_commit::endpoint(app, project, repo, &sha, operation, uri).await;
    }
    let (reference, extension) = match tail.rsplit_once('.') {
        Some((reference, format @ ("diff" | "patch" | "html"))) => (reference, Some(format)),
        _ => (tail, None),
    };
    let sha = resolve_sha(repo, reference).await?;
    let query_format = url::form_urlencoded::parse(uri.query().unwrap_or("").as_bytes())
        .find(|(key, _)| key == "format")
        .map(|(_, format)| format);
    let format = extension.or(query_format.as_deref()).unwrap_or("html");
    if format == "html" {
        return stock_commit::page(app, headers, project, repo, sha, uri).await;
    }
    let parent = review_changes::first_parent(repo, &sha).await?;
    let bytes = match format {
        "diff" => review_changes::file_patch(repo, parent.as_deref(), &sha, false).await?,
        "patch" => {
            let range;
            let mut args = vec![
                "format-patch",
                "--stdout",
                "--no-color",
                "--signature=GitLab",
            ];
            if let Some(base) = parent {
                range = format!("{base}..{sha}");
                args.push(&range);
            } else {
                args.extend(["--root", "-1", &sha]);
            }
            args.push("--");
            repo.read(&args, LIST_LIMIT).await?
        }
        _ => return Err(missing()),
    };
    Ok((
        [
            (header::CONTENT_TYPE, "text/plain; charset=utf-8"),
            (header::CONTENT_DISPOSITION, "inline"),
            (header::CACHE_CONTROL, "no-cache"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        bytes,
    )
        .into_response())
}

pub(crate) async fn compare_export(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    project: &str,
    range: &str,
    uri: &Uri,
) -> WebResult<Response> {
    let query = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes());
    let mut formats = query;
    let query_format = formats
        .find(|(key, _)| key == "format")
        .map(|(_, value)| value);
    let (range, extension) = match range.rsplit_once('.') {
        Some((range, extension @ ("diff" | "patch"))) => (range, Some(extension)),
        _ => (range, None),
    };
    let email = match extension.or(query_format.as_deref()) {
        Some("diff") => false,
        Some("patch") => true,
        _ => return Err(missing()),
    };
    let (from, to, straight) = match range.split_once("...") {
        Some((from, to)) => (from, to, false),
        None => {
            let (from, to) = range.split_once("..").ok_or_else(missing)?;
            (from, to, true)
        }
    };
    let actor = viewer(app, headers).await?;
    let path = format!("{owner}/{project}");
    let project = match find_from(app, &actor, &path, READABLE_PROJECTS).await {
        Ok(project) => project,
        Err(error) if actor.is_empty() && error.0 == StatusCode::NOT_FOUND => {
            return Ok(crate::sessions::redirect_to_login(app, uri));
        }
        Err(error) => return Err(error),
    };
    if query
        .filter(|(key, _)| key == "from_project_id")
        .any(|(_, value)| value.parse::<i64>().ok() != Some(project.api_id))
    {
        return Err(missing());
    }
    let (_, repo) = open_repository(app, actor, project)?;
    let tips = Revisions {
        base: super::compare::resolve_revision(&repo, from).await?,
        head: super::compare::resolve_revision(&repo, to).await?,
    };
    let ancestor;
    let base = if straight {
        &tips.base
    } else {
        ancestor = review_changes::common_ancestor(&repo, &tips)
            .await?
            .ok_or_else(missing)?;
        &ancestor
    };
    let bytes = if email {
        let range = format!("{base}..{}", tips.head);
        repo.read(
            &[
                "format-patch",
                "--stdout",
                "--signature=GitLab",
                "--no-color",
                "--no-ext-diff",
                "--binary",
                &range,
                "--",
            ],
            LIST_LIMIT,
        )
        .await?
    } else {
        review_changes::file_patch(&repo, Some(base), &tips.head, false).await?
    };
    Ok((
        [
            (header::CONTENT_TYPE, "text/plain; charset=utf-8"),
            (header::CONTENT_DISPOSITION, "inline"),
            (header::CACHE_CONTROL, "no-cache"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        bytes,
    )
        .into_response())
}

pub(crate) async fn browse(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    project: &str,
    kind: &str,
    tail: &str,
    uri: &Uri,
) -> WebResult<Response> {
    clean_path(tail.trim_end_matches('/'))?;
    let (info, repo) =
        readable_repository_for_route(app, headers, &format!("{owner}/{project}"), false).await?;
    if owner != info.owner {
        let mut url = app.origin.clone();
        url.path_segments_mut()
            .map_err(|_| internal("Invalid project URL"))?
            .clear()
            .extend(info.owner.split('/'))
            .push(project)
            .push("-")
            .push(kind)
            .extend(tail.split('/'));
        url.set_query(uri.query());
        return Ok((
            [(header::CACHE_CONTROL, "no-store")],
            Redirect::temporary(url.as_str()),
        )
            .into_response());
    }
    if kind == "commit" {
        return commit_page(app, &info, &repo, headers, tail, uri).await;
    }
    let mut query = url::form_urlencoded::parse(uri.query().unwrap_or("").as_bytes());
    let mut formats = query;
    let format = formats
        .find(|(key, _)| key == "format")
        .map(|(_, value)| value);
    let viewer = query
        .filter(|_| kind == "blob" && format.as_deref() == Some("json"))
        .find(|(key, _)| key == "viewer")
        .map(|(_, value)| value);
    let ref_type = query
        .filter(|(k, _)| k == "ref_type")
        .map(|(_, v)| v)
        .find(|v| matches!(v.as_ref(), "heads" | "tags"));
    let mut refs = reference_names(&repo).await?;
    let unborn = refs.is_empty();
    if unborn && kind == "new" {
        refs.push(format!("refs/heads/{}", info.default_branch));
    }
    let graph = matches!(kind, "graphs" | "network");
    let (tail, format) = if graph
        && format.is_none()
        && let Some(name) = tail.strip_suffix(".json")
        && !matches!(extract(tail, &refs, ref_type.as_deref()), Some((_, "")))
    {
        (name, Some(std::borrow::Cow::Borrowed("json")))
    } else {
        (tail, format)
    };
    let (reference, path) =
        extract(tail.trim_end_matches('/'), &refs, ref_type.as_deref()).ok_or_else(missing)?;
    if graph {
        if !path.is_empty() {
            return Err(missing());
        }
        let lang = crate::sessions::page_locale(headers);
        if kind == "network" {
            return stock_network::show(app, &info, &repo, reference, lang, format.as_deref(), uri)
                .await;
        }
        return stock_contributors::show(app, &info, &repo, reference, lang, format.as_deref())
            .await;
    }
    if kind == "raw" {
        return raw_from_repo(app, repo, headers, path, reference, true).await;
    }
    if kind == "blame" {
        let sha = tree::resolve(&repo, Some(reference)).await?;
        let blob = lookup_blob(&repo, &sha, path).await?;
        let prefix = repo.blob_prefix(&blob.id, 8_000).await?;
        let mut url = app.origin.clone();
        url.path_segments_mut()
            .map_err(|_| internal("Invalid project URL"))?
            .clear()
            .extend(info.owner.split('/'))
            .extend([project, "-", "blob"])
            .extend(tail.trim_end_matches('/').split('/'));
        if let Some(ref_type) = ref_type.as_deref() {
            url.query_pairs_mut().append_pair("ref_type", ref_type);
        }
        if !prefix.contains(&0) {
            url.query_pairs_mut().append_pair("blame", "1");
            if let Some(value) =
                query.find_map(|(key, value)| (key == "ignore_revs").then_some(value))
            {
                url.query_pairs_mut().append_pair("ignore_revs", &value);
            }
        }
        return Ok((
            [(header::CACHE_CONTROL, "no-store")],
            Redirect::temporary(&url[url::Position::BeforePath..]),
        )
            .into_response());
    }
    if kind != "new" || !unborn {
        let sha = tree::resolve(&repo, Some(reference)).await?;
        let object_type = repo
            .read(&["cat-file", "-t", &format!("{sha}:{path}")], 16)
            .await?;
        if kind == "blob" && object_type == b"tree\n" {
            let mut url = app.origin.clone();
            url.path_segments_mut()
                .map_err(|_| internal("Invalid project URL"))?
                .clear()
                .extend(info.owner.split('/'))
                .push(project)
                .push("-")
                .push("tree")
                .extend(tail.split('/'));
            url.set_query(uri.query());
            return Ok((
                StatusCode::FOUND,
                [
                    (header::LOCATION, &url[url::Position::BeforePath..]),
                    (header::CACHE_CONTROL, "no-store"),
                ],
            )
                .into_response());
        }
        if !matches!(
            (kind, object_type.as_slice()),
            ("tree" | "new", b"tree\n")
                | ("blob" | "edit", b"blob\n")
                | ("commits", b"tree\n" | b"blob\n")
        ) {
            return Err(missing());
        }
        match viewer.as_deref() {
            Some("auxiliary") => {
                let html = stock_blob::auxiliary(
                    app,
                    &info,
                    &repo,
                    &sha,
                    path,
                    crate::sessions::page_locale(headers),
                )
                .await?
                .ok_or_else(missing)?;
                return Ok((
                    [(header::CACHE_CONTROL, "no-store")],
                    Json(json!({"html":html, "binary":false})),
                )
                    .into_response());
            }
            Some("rich") => {
                let links =
                    markdown::RepositoryLinks::new(&repo, reference, ref_type.as_deref(), path)?;
                return markdown::page(&repo, &sha, path, info.api_id, &links).await;
            }
            Some("simple") => {
                let source = markdown::read_text(&repo, &sha, path, LIST_LIMIT)
                    .await?
                    .ok_or_else(missing)?;
                let lines = crate::web::plain_lines(&source, LIST_LIMIT as usize).ok_or(
                    crate::access::WebError(
                        StatusCode::PAYLOAD_TOO_LARGE,
                        "File is too large to display",
                    ),
                )?;
                let html = format!(
                    r#"<div id="blob-content" class="file-content code js-syntax-highlight"><div class="blob-content"><pre class="code highlight"><code>{lines}</code></pre></div></div>"#
                );
                return Ok((
                    [
                        (header::CACHE_CONTROL, "no-store"),
                        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                    ],
                    Json(json!({"html": html, "binary": false})),
                )
                    .into_response());
            }
            _ => {}
        }
        if let Some(assets) = &app.stock_ce_assets
            && format.is_none()
        {
            if kind == "tree" && assets.repository_pages {
                return stock_blob::page(
                    app,
                    &info,
                    &repo,
                    reference,
                    path,
                    ref_type.as_deref(),
                    stock_blob::View::Tree(crate::sessions::page_locale(headers)),
                )
                .await;
            }
            if kind == "blob" && (assets.repository_pages || markdown::supports_path(path)) {
                return stock_blob::page(
                    app,
                    &info,
                    &repo,
                    reference,
                    path,
                    ref_type.as_deref(),
                    stock_blob::View::Blob(crate::sessions::page_locale(headers), &sha),
                )
                .await;
            }
        }
        if kind == "commits" {
            if format.as_deref() == Some("atom") {
                return super::web_history::feed(&info, &repo, &sha, path).await;
            }
            let ambiguous = ref_type.is_none()
                && reference.strip_prefix("refs/heads/").is_some_and(|branch| {
                    refs.iter()
                        .any(|name| name.strip_prefix("refs/tags/") == Some(branch))
                });
            let revision = super::web_history::Revision {
                reference,
                path,
                is_file: object_type == b"blob\n",
                ambiguous,
            };
            return super::web_history::page(app, headers, &info, &repo, revision).await;
        }
    }
    if matches!(kind, "new" | "edit") && stock_shell::enabled(app) {
        let new_file = (kind == "new")
            .then(|| axum::extract::Query::try_from_uri(uri))
            .transpose()
            .map_err(|_| super::bad_request("Invalid new file parameters"))?
            .map(|params| params.0);
        return stock_editor::page(app, headers, &info, &repo, reference, path, new_file).await;
    }
    Err(missing())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn log_paths_retain_nested_refs_and_directories_named_logs_tree() {
        let refs = ["refs/heads/topic/logs_tree/example", "refs/tags/topic"].map(String::from);
        assert_eq!(
            logs_reference(
                "topic/logs_tree/example/logs_tree/docs/logs_tree/chapter",
                &refs,
                None
            ),
            Some((refs[0].as_str(), "docs/logs_tree/chapter")),
        );
        assert_eq!(
            logs_reference(
                "topic/logs_tree/example/logs_tree/docs",
                &refs,
                Some("tags")
            ),
            Some((refs[1].as_str(), "example/logs_tree/docs")),
        );
    }

    #[test]
    fn nested_names_must_match_a_whole_ref_and_explicit_kind() {
        let refs = [
            "refs/heads/feature/docs",
            "refs/tags/feature",
            "refs/tags/feature/docs",
        ]
        .map(String::from);
        assert_eq!(
            extract("feature/docs/one two", &refs, None),
            Some(("refs/heads/feature/docs", "one two"))
        );
        assert_eq!(
            extract("feature/docs", &refs, Some("tags")),
            Some(("refs/tags/feature/docs", ""))
        );
        assert_eq!(extract("feature/docs2/file", &refs, Some("heads")), None);
    }
}
