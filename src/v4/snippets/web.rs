mod list;
use super::{
    Access, LookupScope, ProjectScope, Route, Scope, Snippet, authorize_change, lookup, viewer,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
    sessions::page_locale,
    v4::{
        VISIBLE_PROJECTS, find_from,
        web_repository::{markdown, stock_shell},
    },
    web::{Content, escape},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, Uri},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::Deserialize;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/dashboard/snippets", get(personal))
        .route("/explore/snippets", get(public))
        .route("/-/snippets/new", get(new_personal))
        .route("/-/snippets/{id}", get(show))
        .route("/-/snippets/{id}/edit", get(edit))
        .route("/{owner}/{project}/-/snippets", get(project))
        .route("/{owner}/{project}/-/snippets/new", get(new_project))
        .route("/{owner}/{project}/-/snippets/{id}", get(show))
        .route("/{owner}/{project}/-/snippets/{id}/edit", get(edit))
        .route("/-/snippets/preview_markdown", post(preview))
        .route(
            "/-/snippets",
            get(|| async { axum::response::Redirect::temporary("/dashboard/snippets") }),
        )
}

fn login(app: &App, uri: &Uri) -> WebResult<Response> {
    Ok(crate::sessions::redirect_to_login(
        app,
        &uri.path().parse().map_err(internal)?,
    ))
}

#[derive(Deserialize)]
struct Preview {
    text: String,
}

async fn preview(
    State(app): State<App>,
    headers: HeaderMap,
    Json(input): Json<Preview>,
) -> WebResult<Json<serde_json::Value>> {
    crate::access::authenticated_v4(&app.db, &headers).await?;
    markdown::preview(&input.text, None)
}

async fn personal(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<list::Query>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    if actor.is_empty() {
        return login(&app, &uri);
    }
    let body = list::index(&app, &actor, &uri, query, None, true).await?;
    Page::list("Snippets", body)
        .render(&app, &headers, &actor, None)
        .await
}

async fn public(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<list::Query>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let body = list::index(&app, &actor, &uri, query, None, !actor.is_empty()).await?;
    Page::list("Explore snippets", body)
        .render(&app, &headers, &actor, None)
        .await
}

async fn new_personal(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    if actor.is_empty() {
        return login(&app, &uri);
    }
    Page::item(None, None, false)
        .render(&app, &headers, &actor, None)
        .await
}

async fn project(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((owner, project)): Path<(String, String)>,
    Query(query): Query<list::Query>,
) -> WebResult<Response> {
    project_page(
        &app,
        &headers,
        &uri,
        &format!("{owner}/{project}"),
        Some(query),
    )
    .await
}

async fn new_project(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((owner, project)): Path<(String, String)>,
) -> WebResult<Response> {
    project_page(&app, &headers, &uri, &format!("{owner}/{project}"), None).await
}

async fn project_page(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    route: &str,
    query: Option<list::Query>,
) -> WebResult<Response> {
    let actor = viewer(app, headers).await?;
    if query.is_none() && actor.is_empty() {
        return login(app, uri);
    }
    let mut db = app.db.acquire().await.map_err(internal)?;
    let result = ProjectScope::load(&mut db, &actor, Some(route)).await;
    let project = match result {
        Err(error)
            if actor.is_empty()
                && matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) =>
        {
            return login(app, uri);
        }
        value => value?.ok_or_else(missing)?,
    };
    let can_create =
        project.level >= 20 && crate::v4::lifecycle::is_writable(&mut db, project.id).await?;
    drop(db);
    let page = if let Some(query) = query {
        let body = list::index(app, &actor, uri, query, Some(&project), can_create).await?;
        Page::list("Snippets", body)
    } else if can_create {
        Page::item(Some(&project), None, false)
    } else {
        return Err(missing());
    };
    page.render(app, headers, &actor, Some(&project)).await
}

async fn show(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(route): Path<Route>,
) -> WebResult<Response> {
    item_page(&app, &headers, &uri, route, false).await
}

async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(route): Path<Route>,
) -> WebResult<Response> {
    item_page(&app, &headers, &uri, route, true).await
}

async fn item_page(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    route: Route,
    edit: bool,
) -> WebResult<Response> {
    let actor = viewer(app, headers).await?;
    let path = route.project_path();
    let scope = LookupScope::for_route(path.as_deref(), false);
    let access = if edit { Access::Edit } else { Access::Read };
    let (project, snippet) = match lookup(app, &actor, route.id, scope, access).await {
        Err(error)
            if actor.is_empty()
                && matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) =>
        {
            return login(app, uri);
        }
        result => result?,
    };

    if edit {
        authorize_change(&snippet, &actor, project.as_ref(), Access::Edit, false)
            .map_err(|_| missing())?;
        if let Some(project) = &project {
            let mut db = app.db.acquire().await.map_err(internal)?;
            if !crate::v4::lifecycle::is_writable(&mut db, project.id).await? {
                return Err(missing());
            }
        }
    }
    Page::item(project.as_ref(), Some(&snippet), edit)
        .render(app, headers, &actor, project.as_ref())
        .await
}

struct Page {
    title: String,
    action: &'static str,
    id: String,
    body: String,
}

impl Page {
    fn list(title: &str, body: String) -> Self {
        Self {
            title: title.into(),
            action: "index",
            id: String::new(),
            body,
        }
    }

    fn item(project: Option<&ProjectScope>, snippet: Option<&Snippet>, edit: bool) -> Self {
        let kind = if project.is_some() {
            "ProjectSnippet"
        } else {
            "PersonalSnippet"
        };
        let id = snippet.map(|s| s.id.to_string()).unwrap_or_default();
        let gid = snippet
            .map(|_| format!("gid://gitlab/{kind}/{id}"))
            .unwrap_or_default();
        let mut attrs = project
            .map(|p| format!(r#"data-project-id="gid://gitlab/Project/{}""#, p.api_id))
            .unwrap_or_default();
        if let Some(s) = snippet
            && !edit
        {
            let body = include_str!("../../../web/snippets/show.html")
                .replace("@GID@", &gid)
                .replace("@PROJECT@", &attrs);
            return Self {
                title: s.title.clone(),
                action: "show",
                id,
                body,
            };
        }
        let (action, title) = if edit {
            ("edit", "Edit snippet")
        } else {
            ("new", "New snippet")
        };
        let preview = if let Some(p) = project {
            let path = escape(&p.path);
            attrs.push_str(&format!(r#" data-project-path="{path}""#));
            format!("/{path}/-/preview_markdown")
        } else {
            "/-/snippets/preview_markdown".into()
        };
        let level = snippet
            .map(|s| list::visibility(&s.visibility).1)
            .unwrap_or_default();
        let mut body = if edit && project.is_none() {
            format!(r#"<h1 class="page-title gl-text-size-h-display">{title}</h1>"#)
        } else {
            include_str!("../../../web/snippets/header.html").replace("@TITLE@", title)
        };
        body.push_str(
            &include_str!("../../../web/snippets/form.html")
                .replace("@GID@", &gid)
                .replace("@PROJECT@", &attrs)
                .replace("@PREVIEW@", &preview)
                .replace("@LEVEL@", &level.to_string()),
        );
        Self {
            title: title.into(),
            action,
            id,
            body,
        }
    }

    async fn render(
        self,
        app: &App,
        headers: &HeaderMap,
        actor: &str,
        scope: Option<&ProjectScope>,
    ) -> WebResult<Response> {
        let lang = page_locale(headers);
        let mut assets = String::new();
        if self.action == "show" {
            assets.push_str(r#"<link rel="stylesheet" href="/assets/snippets-13247d8c0a41e38314674e3791b1009e861f3683b0f838ec79cbccf250cfd05c.css">"#);
        }
        if let Some(scope) = scope {
            let project = find_from(app, actor, &scope.path, VISIBLE_PROJECTS).await?;
            if self.action != "index" {
                assets.push_str(&stock_shell::scripts(&[&format!(
                    "pages.projects.snippets.{}",
                    self.action
                )]));
            }
            return stock_shell::render(
                app,
                &project,
                actor,
                stock_shell::Page {
                    lang,
                    active: "snippets",
                    body: &self.body,
                    assets: &assets,
                    id: &format!("projects:snippets:{}", self.action),
                    type_id: &self.id,
                    title: &self.title,
                    reference: None,
                    globals: None,
                },
            )
            .await;
        }
        Ok(Extension(Content {
            title: self.title,
            body: self.body,
            assets,
            guest: actor.is_empty(),
            lang,
        })
        .into_response())
    }
}
