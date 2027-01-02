use crate::{
    App,
    access::{WebError, WebResult, identify, internal, missing},
};
use axum::{
    extract::{OriginalUri, Path, State},
    http::{HeaderMap, Method, StatusCode, Uri, header},
    response::{IntoResponse, Redirect, Response},
};

pub(crate) mod brand;
mod errors;
pub(crate) mod pagination;
mod pipeline_favicons;
pub(crate) use pipeline_favicons::{asset as pipeline_favicon, path as pipeline_favicon_path};
pub(crate) mod stock_settings;

pub(crate) fn dashboard(headers: &HeaderMap) -> Response {
    auxiliary_page(headers, "", "", false, "")
}

pub(crate) fn is_unsubscribe(path: &str) -> bool {
    path.strip_prefix("/-/sent_notifications/")
        .and_then(|rest| rest.strip_suffix("/unsubscribe"))
        .is_some_and(|token| !token.is_empty() && !token.contains('/'))
}

// Hand page content to the common CE layout after the route has authorized it.
// Keep the original status, cookies and other response headers.
#[derive(Clone)]
pub(crate) struct Content {
    pub title: String,
    pub body: String,
    pub assets: String,
    pub guest: bool,
    pub lang: &'static str,
}

pub(crate) fn auxiliary_page(
    headers: &HeaderMap,
    title: &str,
    content: &str,
    guest: bool,
    assets: &str,
) -> Response {
    axum::Extension(Content {
        title: title.into(),
        body: content.into(),
        guest,
        assets: assets.to_owned(),
        lang: crate::sessions::page_locale(headers),
    })
    .into_response()
}

/// A route has already rendered its own 404 after checking read access.
#[derive(Clone, Copy)]
pub(crate) struct RenderedNotFound;

pub(crate) async fn layout(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
    mut response: Response,
) -> Response {
    if response.status() == StatusCode::NOT_FOUND
        && method == Method::GET
        && response.extensions().get::<RenderedNotFound>().is_none()
    {
        errors::render_not_found(&headers, uri.path(), &mut response);
        return response;
    }
    let Some(content) = response.extensions_mut().remove::<Content>() else {
        return response;
    };
    match crate::v4::web_repository::stock_shell::application(&app, &headers, &uri, content).await {
        Ok(mut page) => {
            if !page.status().is_redirection() {
                *page.status_mut() = response.status();
            }
            response.headers_mut().remove(header::CONTENT_LENGTH);
            page.headers_mut()
                .extend(std::mem::take(response.headers_mut()));
            page
        }
        Err(error) => error.into_response(),
    }
}

pub(crate) fn accepts_html(headers: &HeaderMap) -> bool {
    headers
        .get(header::ACCEPT)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| {
            value
                .split(',')
                .any(|mime| mime.split(';').next().unwrap_or_default().trim() == "text/html")
        })
}

pub(crate) fn escape(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}

pub(crate) fn plain_lines(source: &str, limit: usize) -> Option<String> {
    use std::fmt::Write as _;

    // Plain-text line markup from the GitLab FOSS Rouge formatter (MIT).
    let mut html = String::new();
    for (index, line) in source.lines().enumerate() {
        if index != 0 {
            html.push('\n');
        }
        write!(
            html,
            r#"<span id="LC{}" class="line" data-lang="plaintext">{}</span>"#,
            index + 1,
            escape(line)
        )
        .expect("formatting into String cannot fail");
        if html.len() > limit {
            return None;
        }
    }
    Some(html)
}

pub(crate) fn repository_login(
    app: &App,
    headers: &HeaderMap,
    method: &Method,
    uri: &Uri,
    error: WebError,
) -> WebResult<Response> {
    let needs_session = match headers.get(header::AUTHORIZATION) {
        Some(auth) => {
            error.0 == StatusCode::UNAUTHORIZED && auth.as_bytes().starts_with(b"ForgeSession ")
        }
        None => matches!(error.0, StatusCode::UNAUTHORIZED | StatusCode::NOT_FOUND),
    };
    if needs_session
        && *method == Method::GET
        && accepts_html(headers)
        && !headers.contains_key("private-token")
    {
        return Ok(crate::sessions::redirect_to_login(app, uri));
    }
    Err(error)
}

pub(crate) async fn repository_route_login(
    app: &App,
    headers: &HeaderMap,
    method: &Method,
    uri: &Uri,
    project: &str,
    error: WebError,
) -> WebResult<Response> {
    if error.0 == StatusCode::NOT_FOUND
        && accepts_html(headers)
        && !crate::v4::web_repository::guest(headers).is_empty()
        && crate::v4::web_repository::public_metadata(app, project).await?
    {
        return Err(error);
    }
    repository_login(app, headers, method, uri, error)
}

pub async fn home(State(app): State<App>, headers: HeaderMap) -> WebResult<Response> {
    // Retain the HTTP Basic challenge for clients that negotiate credentials at /.
    // After an expired browser session a fresh form is the appropriate entry point.
    if let Err(err) = identify(&app.db, &headers).await {
        if err.0 == StatusCode::UNAUTHORIZED
            && (headers
                .get(header::AUTHORIZATION)
                .is_some_and(|v| v.as_bytes().starts_with(b"ForgeSession "))
                || (!headers.contains_key(header::AUTHORIZATION) && accepts_html(&headers)))
        {
            return Ok(Redirect::to("/users/sign_in").into_response());
        }
        return Err(err);
    }
    Ok(dashboard(&headers))
}
pub async fn project(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let plain_home =
        !url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()).any(|(key, _)| {
            matches!(
                key.as_ref(),
                "view"
                    | "path"
                    | "ref"
                    | "file"
                    | "issue"
                    | "review"
                    | "wiki"
                    | "pipeline"
                    | "job"
                    | "package"
                    | "milestone"
                    | "release"
                    | "sha"
            )
        });
    let (current, metadata) = match crate::v4::web_repository::home_owner(
        &app, &headers, &owner, &name, plain_home,
    )
    .await
    {
        Ok(project) => project,
        Err(error) => {
            // CE uses /P/pages and /P/pages/new without the /-/ separator.
            // A real project named pages or new takes precedence above.
            if error.0 == StatusCode::NOT_FOUND
                && app.pages.is_some()
                && plain_home
                && let Some((namespace, slug)) = match name.as_str() {
                    "pages" => Some(owner.as_str()),
                    "new" => owner.strip_suffix("/pages"),
                    _ => None,
                }
                .and_then(|path| path.rsplit_once('/'))
            {
                return crate::v4::pages::show(
                    State(app),
                    Path((namespace.to_owned(), slug.to_owned())),
                    OriginalUri(uri),
                    headers,
                )
                .await;
            }
            return repository_login(&app, &headers, &method, &uri, error);
        }
    };
    if current != owner {
        let mut url = format!("/{current}/{name}");
        if let Some(q) = uri.query() {
            url.push('?');
            url.push_str(q);
        }
        let mut response = Redirect::temporary(&url).into_response();
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
        return Ok(response);
    }
    if let Some((key, value)) =
        url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()).find(|(k, v)| {
            k == "wiki" || (k == "view" && matches!(v.as_ref(), "wiki" | "wiki-pages" | "wiki-new"))
        })
    {
        use crate::v4::wiki::web::{article_path, path};
        let url = match (key.as_ref(), value.as_ref()) {
            ("wiki", slug) => article_path(&app, &owner, &name, slug),
            (_, "wiki-pages") => path(&app, &owner, &name, Some("pages")),
            (_, "wiki-new") => path(&app, &owner, &name, Some("new")),
            _ => path(&app, &owner, &name, None),
        }?;
        return Ok(Redirect::temporary(&url).into_response());
    }
    // Older GitCrab bookmarks should use the same CE router as repository links.
    let filters = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes());
    if let Some((key, value)) = filters
        .clone()
        .find(|(k, _)| matches!(k.as_ref(), "job" | "pipeline" | "review" | "package"))
    {
        let section = match key.as_ref() {
            "job" => "jobs",
            "pipeline" => "pipelines",
            "review" => "merge_requests",
            _ => "packages",
        };
        let id = match (section, value.as_ref()) {
            ("pipelines" | "merge_requests", "new") => String::from("new"),
            _ => value
                .parse::<i64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or_else(missing)?
                .to_string(),
        };
        let mut destination = app
            .origin
            .join(&format!("{current}/{name}/-/{section}/{id}"))
            .map_err(internal)?;
        destination
            .query_pairs_mut()
            .extend_pairs(filters.filter(|(k, _)| k != "view" && k != &key));
        return Ok(Redirect::temporary(destination.as_str().trim_end_matches('?')).into_response());
    }
    if let Some(section) = filters
        .clone()
        .find_map(|(k, v)| match (k.as_ref(), v.as_ref()) {
            ("view", "pipelines") => Some("pipelines"),
            ("view", "reviews") => Some("merge_requests"),
            ("view", "compare") => Some("compare"),
            ("view", "packages") => Some("packages"),
            _ => None,
        })
    {
        let mut destination = app
            .origin
            .join(&format!("{current}/{name}/-/{section}"))
            .map_err(internal)?;
        destination
            .query_pairs_mut()
            .extend_pairs(filters.filter(|(k, _)| k != "view"));
        return Ok(Redirect::temporary(destination.as_str().trim_end_matches('?')).into_response());
    }
    if filters.clone().any(|(k, v)| k == "view" && v == "settings") {
        if metadata {
            return Err(missing());
        }
        return Ok(Redirect::temporary(&format!("/{current}/{name}/edit")).into_response());
    }
    if let Some((key, value)) = filters.clone().find(|(k, v)| {
        k == "milestone" || (k == "view" && matches!(v.as_ref(), "forks" | "labels" | "milestones"))
    }) {
        if key == "milestone" || value == "milestones" {
            let id = if key == "milestone" {
                Some(value.parse().map_err(|_| missing())?)
            } else {
                None
            };
            return crate::v4::planning_pages::legacy(&app, &headers, &current, &name, id).await;
        }
        return Ok(Redirect::temporary(&format!("/{current}/{name}/-/{value}")).into_response());
    }
    if let Some((key, value)) = filters
        .clone()
        .find(|(k, v)| k == "release" || (k == "view" && v == "releases"))
    {
        let path = crate::v4::web_repository::stock_shell::with_path(
            &app.origin,
            current
                .split('/')
                .chain([name.as_str(), "-", "releases"])
                .chain((key == "release").then_some(value.as_ref())),
        )?;
        return Ok(Redirect::temporary(path.path()).into_response());
    }
    if let Some((key, value)) = filters.clone().find(|(k, v)| {
        k == "issue" || (k == "view" && matches!(v.as_ref(), "issues" | "issue-new"))
    }) {
        let suffix = if key == "issue" {
            let iid = value
                .parse::<i64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or_else(missing)?;
            format!("/{iid}")
        } else if value == "issue-new" {
            "/new".to_owned()
        } else {
            String::new()
        };
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        for (k, v) in filters {
            if !matches!(k.as_ref(), "view" | "issue") {
                query.append_pair(if k == "labels" { "label_name[]" } else { &k }, &v);
            }
        }
        return Ok(work_item_redirect(
            &current,
            &name,
            &suffix,
            Some(&query.finish()),
        ));
    }
    if !plain_home
        && let Some(response) =
            crate::v4::web_repository::legacy_blob(&app, &headers, &owner, &name, &uri).await?
    {
        return Ok(response);
    }
    crate::v4::web_repository::stock_project_overview(&app, &headers, &owner, &name).await
}
async fn project_owner_for(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    require_merge_requests: bool,
) -> WebResult<(String, String)> {
    let user = match identify(&app.db, headers).await {
        Err(error)
            if require_merge_requests
                && error.0 == StatusCode::UNAUTHORIZED
                && !crate::v4::web_repository::guest(headers).is_empty() =>
        {
            let restricted: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM forge_projects WHERE id=forge_project_for_route($1,$2)
                  AND ready AND visibility='public' AND NOT forge_merge_requests_available(id,''))",
            )
            .bind(owner)
            .bind(name)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
            return Err(if restricted { missing() } else { error });
        }
        result => result?,
    };
    let current = sqlx::query_scalar(
        "SELECT owner FROM project_access WHERE actor=$1 AND id=forge_project_for_route($2,$3)
         AND (NOT $4 OR forge_merge_requests_available(id,actor))",
    )
    .bind(&user)
    .bind(owner)
    .bind(name)
    .bind(require_merge_requests)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok((current, user))
}

// The public REST links retain /-/issues/:iid. The browser uses /-/work_items.
fn work_item_redirect(owner: &str, name: &str, suffix: &str, query: Option<&str>) -> Response {
    let path = format!("/{owner}/{name}/-/work_items{suffix}");
    let location = match query.filter(|q| !q.is_empty()) {
        Some(q) => format!("{path}?{q}"),
        None => path,
    };
    (
        StatusCode::FOUND,
        [
            (header::CACHE_CONTROL, "no-store"),
            (header::LOCATION, location.as_str()),
        ],
    )
        .into_response()
}
async fn require_issue_access(app: &App, owner: &str, name: &str, actor: &str) -> WebResult<()> {
    let allowed: bool =
        sqlx::query_scalar("SELECT forge_issues_available(forge_project_for_route($1,$2),$3)")
            .bind(owner)
            .bind(name)
            .bind(actor)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
    if !allowed {
        return Err(missing());
    }
    Ok(())
}

pub async fn issue_index(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (current, actor, _) =
        match crate::v4::browser_project_access(&app, &headers, &owner, &name, false).await {
            Ok(result) => result,
            Err(error) => {
                return repository_route_login(
                    &app,
                    &headers,
                    &Method::GET,
                    &uri,
                    &format!("{owner}/{name}"),
                    error,
                )
                .await;
            }
        };
    let incidents = uri.path().ends_with("/incidents");
    if incidents || uri.path().ends_with("/issues") {
        require_issue_access(&app, &current, &name, &actor).await?;
        if incidents && !crate::v4::web_repository::stock_lists::incidents_available(&app) {
            return Err(missing());
        }
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        query.extend_pairs(
            url::form_urlencoded::parse(uri.query().unwrap_or("").as_bytes())
                .filter(|(key, _)| key != "type" && key != "type[]"),
        );
        if incidents {
            query.append_pair("type[]", "2");
        }
        return Ok(work_item_redirect(
            &current,
            &name,
            "",
            Some(&query.finish()),
        ));
    }
    if current != owner {
        return Ok(work_item_redirect(&current, &name, "", uri.query()));
    }
    crate::v4::web_repository::stock_lists::work_items(
        &app,
        &headers,
        &actor,
        &owner,
        &name,
        crate::v4::web_repository::stock_lists::WorkItemPage::Index,
        uri.query(),
    )
    .await?
    .ok_or_else(missing)
}

pub async fn board_index(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    crate::v4::boards::page(
        &app,
        &headers,
        &format!("{owner}/{name}"),
        crate::v4::boards::Parent::Project,
        None,
    )
    .await
}

pub async fn review_index(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (current, actor, _) =
        match crate::v4::browser_project_access(&app, &headers, &owner, &name, true).await {
            Ok(result) => result,
            Err(error) => {
                return repository_route_login(
                    &app,
                    &headers,
                    &Method::GET,
                    &uri,
                    &format!("{owner}/{name}"),
                    error,
                )
                .await;
            }
        };
    if current != owner {
        return Ok(review_redirect(&current, &name, "", &uri));
    }
    crate::v4::web_repository::stock_lists::merge_requests(
        &app, &headers, &actor, &owner, &name, &uri,
    )
    .await?
    .ok_or_else(missing)
}

fn review_redirect(current: &str, name: &str, suffix: &str, uri: &Uri) -> Response {
    let mut url = format!("/{current}/{name}/-/merge_requests{suffix}");
    if let Some(query) = uri.query() {
        url.push('?');
        url.push_str(query);
    }
    (
        [(header::CACHE_CONTROL, "no-store")],
        Redirect::temporary(&url),
    )
        .into_response()
}

async fn review_revision(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    reference: &str,
    uri: &Uri,
    method: &Method,
) -> WebResult<Response> {
    use crate::v4::web_repository::stock_merge_request as stock;

    let project_path = format!("{owner}/{name}");
    let guest = !crate::v4::web_repository::guest(headers).is_empty();
    let stock_read = stock::read_action(reference);
    let (page, download) = reference
        .split_once('.')
        .map_or((reference, None), |(page, ext)| {
            if matches!(ext, "diff" | "patch") {
                (page, Some(ext == "patch"))
            } else {
                (reference, None)
            }
        });
    if matches!(
        page,
        "new" | "new/diffs" | "new/branch_from" | "new/branch_to"
    ) && download.is_none()
    {
        return match project_owner_for(app, headers, owner, name, true).await {
            Ok((current, _)) if current != owner => {
                Ok(review_redirect(&current, name, &format!("/{page}"), uri))
            }
            Ok(_) => stock::form::new_page(app, headers, &project_path, page, uri).await,
            Err(error) => {
                repository_route_login(app, headers, method, uri, &project_path, error).await
            }
        };
    }
    let (number, tab) = page.split_once('/').unwrap_or((page, ""));
    let iid = stock_read
        .map(|(iid, _)| iid)
        .or_else(|| number.parse::<i64>().ok().filter(|id| *id > 0))
        .ok_or_else(missing)?;
    if stock_read.is_none()
        && !matches!((download, tab), (Some(_), "") | (None, "reports" | "edit"))
    {
        return Err(missing());
    }
    let (current, actor, member) =
        match crate::v4::browser_project_access(app, headers, owner, name, true).await {
            Ok(result) => result,
            Err(error) => {
                return repository_route_login(app, headers, method, uri, &project_path, error)
                    .await;
            }
        };
    let suffix = format!("/{reference}");
    if current != owner {
        return Ok(review_redirect(&current, name, &suffix, uri));
    }
    if let Some(patch) = download {
        return if guest {
            crate::v4::anonymous_web_download(app, headers, owner, name, iid, patch).await
        } else {
            crate::v4::web_download(app, headers, &project_path, iid, patch).await
        };
    }
    if !stock::enabled(app) {
        return Err(missing());
    }
    if let Some((_, action)) = stock_read {
        if action.available(app, uri) {
            // View::load also enforces public access for signed-out readers.
            return stock::route(app, headers, &project_path, iid, action, uri).await;
        }
        // Older bookmarks may specify a diff mode unsupported by Rapid Diffs.
        if matches!(action, stock::Read::Changes) && uri.query().is_some() {
            return Ok(Redirect::temporary(&format!(
                "/{project_path}/-/merge_requests/{iid}/diffs"
            ))
            .into_response());
        }
        return Err(missing());
    }
    if tab == "reports" {
        return stock::route(app, headers, &project_path, iid, stock::Read::Overview, uri).await;
    }
    if !member {
        if guest {
            identify(&app.db, headers).await?;
        }
        return Err(missing());
    }
    let editable: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM reviews r JOIN project_access a ON a.id=r.project_id
          WHERE r.project_id=forge_project_for_route($1,$2) AND r.iid=$3 AND a.actor=$4
            AND forge_merge_requests_available(a.id,a.actor) AND greatest(a.direct_level,a.group_level) >=
                CASE WHEN r.author=a.actor THEN 20 ELSE 30 END)",
    ).bind(&current).bind(name).bind(iid).bind(actor)
        .fetch_one(&app.db).await.map_err(internal)?;
    if !editable {
        return Err(missing());
    }
    stock::form::edit_page(app, headers, &project_path, iid).await
}

pub async fn package_index(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    package_page(
        &app,
        &headers,
        &method,
        &uri,
        &format!("{owner}/{name}"),
        None,
    )
    .await
}

async fn package_page(
    app: &App,
    headers: &HeaderMap,
    method: &Method,
    uri: &Uri,
    project: &str,
    package_id: Option<i64>,
) -> WebResult<Response> {
    match crate::v4::package_web_page(app, headers, project, package_id).await {
        Err(WebError(StatusCode::FORBIDDEN, _)) => Err(missing()),
        Err(error) => repository_route_login(app, headers, method, uri, project, error).await,
        page => page,
    }
}

pub(crate) async fn revision_post(
    State(app): State<App>,
    Path((_, _, kind, reference)): Path<(String, String, String, String)>,
    request: axum::extract::Request,
) -> Response {
    use axum::handler::Handler;
    match kind.as_str() {
        "wikis" => crate::v4::wiki::web::update.call(request, app).await,
        "commit" => {
            crate::v4::web_repository::post_commit_comment
                .call(request, app)
                .await
        }
        "blob" => {
            crate::v4::web_repository::stock_editor::remove
                .call(request, app)
                .await
        }
        "create" => {
            crate::v4::web_repository::stock_editor::create
                .call(request, app)
                .await
        }
        "preview" => {
            crate::v4::web_repository::stock_editor::preview
                .call(request, app)
                .await
        }
        "merge_requests" if reference == "bulk_update" => {
            crate::v4::web_repository::stock_merge_request::form::bulk::update
                .call(request, app)
                .await
        }
        "merge_requests" => {
            crate::v4::web_repository::stock_merge_request::form::update
                .call(request, app)
                .await
        }
        _ => missing().into_response(),
    }
}

pub async fn revision(
    State(app): State<App>,
    Path((owner, name, kind, reference)): Path<(String, String, String, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    if kind == "boards" {
        return crate::v4::boards::page(
            &app,
            &headers,
            &format!("{owner}/{name}"),
            crate::v4::boards::Parent::Project,
            Some(&reference),
        )
        .await;
    }
    if kind == "compare" {
        let download = reference.ends_with(".diff")
            || reference.ends_with(".patch")
            || url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
                .any(|(key, value)| key == "format" && matches!(value.as_ref(), "diff" | "patch"));
        if download {
            return crate::v4::web_repository::compare_export(
                &app, &headers, &owner, &name, &reference, &uri,
            )
            .await;
        }
        return match crate::v4::web_repository::stock_compare::dispatch(
            &app, &headers, &owner, &name, &reference, &uri,
        )
        .await
        {
            Err(error) => {
                repository_route_login(
                    &app,
                    &headers,
                    &method,
                    &uri,
                    &format!("{owner}/{name}"),
                    error,
                )
                .await
            }
            result => result,
        };
    }
    if kind == "refs" && reference.contains("/logs_tree/") {
        return crate::v4::web_repository::logs_tree(
            &app, &headers, &owner, &name, &reference, &uri,
        )
        .await;
    }
    if matches!(
        kind.as_str(),
        "tree"
            | "blob"
            | "blame"
            | "raw"
            | "graphs"
            | "network"
            | "commits"
            | "commit"
            | "new"
            | "edit"
    ) {
        let result = crate::v4::web_repository::browse(
            &app, &headers, &owner, &name, &kind, &reference, &uri,
        )
        .await;
        return match result {
            Err(error)
                if matches!(
                    kind.as_str(),
                    "tree"
                        | "blob"
                        | "blame"
                        | "raw"
                        | "graphs"
                        | "network"
                        | "commits"
                        | "new"
                        | "edit"
                ) =>
            {
                repository_route_login(
                    &app,
                    &headers,
                    &method,
                    &uri,
                    &format!("{owner}/{name}"),
                    error,
                )
                .await
            }
            result => result,
        };
    }
    if kind == "wikis" && crate::v4::wiki::attachments::is_path(&reference) {
        return crate::v4::wiki::attachments::download(
            &app,
            &headers,
            &format!("{owner}/{name}"),
            &reference,
        )
        .await;
    }
    if kind == "jobs" {
        use crate::v4::web_repository::stock_job;
        if stock_job::enabled(&app)
            && let Some((id, action)) = stock_job::read_action(&reference)
        {
            let path = format!("{owner}/{name}");
            return match stock_job::read(&app, &headers, &path, id, action, &uri).await {
                Err(error) if matches!(action, stock_job::Read::Page) => {
                    repository_route_login(&app, &headers, &method, &uri, &path, error).await
                }
                result => result,
            };
        }
    }
    if kind == "ci" && reference == "editor" {
        let path = format!("{owner}/{name}");
        return match crate::v4::web_repository::stock_pipeline::editor(&app, &headers, &path, &uri)
            .await
        {
            Err(error) => repository_route_login(&app, &headers, &method, &uri, &path, error).await,
            page => page,
        };
    }
    if kind == "pipelines" {
        use crate::v4::web_repository::stock_pipeline;
        if let Some((id, action)) = stock_pipeline::read_action(&app, &reference) {
            let path = format!("{owner}/{name}");
            return match stock_pipeline::read(&app, &headers, &path, id, action, &uri).await {
                Err(error) if matches!(action, stock_pipeline::Read::Page) => {
                    repository_route_login(&app, &headers, &method, &uri, &path, error).await
                }
                result => result,
            };
        }
    }
    if matches!(kind.as_str(), "pipelines" | "jobs") {
        if kind == "pipelines" && reference == "new" {
            return crate::v4::pipelines::web_page(
                &app,
                &headers,
                &owner,
                &name,
                "new-pipeline",
                None,
                &uri,
            )
            .await;
        }
        let number = reference
            .parse()
            .ok()
            .filter(|id| *id > 0)
            .ok_or_else(missing)?;
        return crate::v4::pipelines::web_page(
            &app,
            &headers,
            &owner,
            &name,
            &kind,
            Some(number),
            &uri,
        )
        .await;
    }
    if kind == "wikis" && reference == "-/confluence" {
        return crate::v4::integrations::wiki::confluence(
            &app,
            &headers,
            &format!("{owner}/{name}"),
        )
        .await;
    }
    if kind == "autocomplete_sources" && reference == "wikis" {
        return crate::v4::wiki::web::autocomplete(&app, &headers, &owner, &name).await;
    }
    if kind == "wikis" {
        return wiki_page(&app, &headers, &owner, &name, Some(&reference), &uri).await;
    }
    if kind == "issues"
        && let Some(number) = reference.strip_suffix("/can_create_branch")
    {
        let iid = number
            .parse::<i64>()
            .ok()
            .filter(|iid| *iid > 0)
            .ok_or_else(missing)?;
        let project_path = format!("{owner}/{name}");
        let result = crate::v4::web_repository::stock_lists::branch_proposal(
            &app,
            &headers,
            &project_path,
            iid,
        )
        .await;
        return match result {
            Err(error) => {
                repository_route_login(&app, &headers, &method, &uri, &project_path, error).await
            }
            result => result,
        };
    }
    if matches!(kind.as_str(), "issues" | "work_items") && reference != "new" {
        let actor = crate::v4::viewer(&app, &headers).await?;
        // A refresh in CE's design viewer requests the nested Vue route
        // directly. Keep issue aliases and other subpaths unchanged.
        let (number, design, version) = match (kind.as_str(), reference.split_once("/designs/")) {
            ("work_items", Some((number, file))) => {
                if file.is_empty()
                    || file.contains(['/', '\\'])
                    || file.chars().any(char::is_control)
                {
                    return Err(missing());
                }
                #[derive(serde::Deserialize)]
                struct DesignQuery {
                    version: Option<i64>,
                }
                let axum::extract::Query(query) =
                    axum::extract::Query::<DesignQuery>::try_from_uri(&uri)
                        .map_err(|_| missing())?;
                (number, Some(file), query.version)
            }
            _ => (reference.as_str(), None, None),
        };
        let iid = number
            .parse::<i64>()
            .ok()
            .filter(|id| *id > 0)
            .ok_or_else(missing)?;
        let row: Option<(String, String)> = sqlx::query_as(
            "SELECT p.owner, i.title
             FROM forge_visible_projects($1) p
             JOIN LATERAL forge_readable_issues($1,p.id) i ON i.iid=$4
             WHERE p.id=forge_project_for_route($2,$3)
               AND (p.direct_level IS NOT NULL OR p.group_level IS NOT NULL
                    OR (p.visibility='public' AND NOT i.confidential))
               AND ($5::text IS NULL OR EXISTS(
                    SELECT FROM forge_issue_designs($1,p.id,i.id,$6) d WHERE d.filename=$5))",
        )
        .bind(&actor)
        .bind(&owner)
        .bind(&name)
        .bind(iid)
        .bind(design)
        .bind(version)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?;
        let Some((current, title)) = row else {
            return repository_route_login(
                &app,
                &headers,
                &method,
                &uri,
                &format!("{owner}/{name}"),
                missing(),
            )
            .await;
        };
        if kind == "issues" || current != owner {
            let suffix = match design {
                Some(file) => crate::v4::web_repository::stock_shell::with_path(
                    &app.origin,
                    [iid.to_string().as_str(), "designs", file],
                )?
                .path()
                .to_owned(),
                None => format!("/{iid}"),
            };
            return Ok(work_item_redirect(&current, &name, &suffix, uri.query()));
        }
        return crate::v4::web_repository::stock_lists::work_items(
            &app,
            &headers,
            &actor,
            &owner,
            &name,
            crate::v4::web_repository::stock_lists::WorkItemPage::Show(iid, &title),
            None,
        )
        .await?
        .ok_or_else(missing);
    }
    if kind == "merge_requests" {
        return review_revision(&app, &headers, &owner, &name, &reference, &uri, &method).await;
    }
    if kind == "packages" {
        let id = reference
            .parse::<i64>()
            .ok()
            .filter(|id| *id > 0)
            .ok_or_else(missing)?;
        return package_page(
            &app,
            &headers,
            &method,
            &uri,
            &format!("{owner}/{name}"),
            Some(id),
        )
        .await;
    }
    let (current, actor, _) =
        match crate::v4::browser_project_access(&app, &headers, &owner, &name, false).await {
            Ok(result) if !result.1.is_empty() => result,
            Ok(_) => {
                return repository_route_login(
                    &app,
                    &headers,
                    &method,
                    &uri,
                    &format!("{owner}/{name}"),
                    crate::access::WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized"),
                )
                .await;
            }
            Err(error) if matches!(kind.as_str(), "issues" | "work_items") => {
                return repository_route_login(
                    &app,
                    &headers,
                    &method,
                    &uri,
                    &format!("{owner}/{name}"),
                    error,
                )
                .await;
            }
            Err(error) => return Err(error),
        };
    if matches!(kind.as_str(), "issues" | "work_items") {
        require_issue_access(&app, &current, &name, &actor).await?;
        if kind == "issues" || current != owner {
            return Ok(work_item_redirect(&current, &name, "/new", uri.query()));
        }
        use crate::v4::web_repository::stock_lists::{self, WorkItemPage};
        return stock_lists::work_items(
            &app,
            &headers,
            &actor,
            &owner,
            &name,
            WorkItemPage::New,
            uri.query(),
        )
        .await?
        .ok_or_else(missing);
    }
    Err(missing())
}

pub async fn history_root(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    match crate::v4::web_repository::history_root(&app, &headers, &owner, &project).await {
        Err(error) => repository_login(&app, &headers, &Method::GET, &uri, error),
        result => result,
    }
}

pub async fn wiki_index(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    wiki_page(&app, &headers, &owner, &name, None, &uri).await
}

async fn wiki_page(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    slug: Option<&str>,
    uri: &axum::http::Uri,
) -> WebResult<Response> {
    crate::v4::wiki::web::show(app, headers, owner, name, slug, uri).await
}

pub async fn shell_asset(Path(asset): Path<String>) -> Response {
    let (kind, body): (&str, &'static [u8]) = match asset.as_str() {
        "blob_history.js" => (
            "text/javascript; charset=utf-8",
            include_bytes!("../web/shell/blob_history.js"),
        ),
        "brand.js" => (
            "text/javascript; charset=utf-8",
            include_bytes!("../web/shell/brand.js"),
        ),
        "gitcrab.svg" => ("image/svg+xml", include_bytes!("../web/shell/gitcrab.svg")),
        _ => return StatusCode::NOT_FOUND.into_response(),
    };
    (
        [
            (header::CONTENT_TYPE, kind),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        body,
    )
        .into_response()
}
