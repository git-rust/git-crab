//! GitLab FOSS project settings. The CE forms and Vue components submit
//! their Rails field names to the same write services as our REST API.
mod ci;
mod general;
mod write;
pub(super) use write::{change, writable};

use super::{Project, web_repository::stock_shell};
use crate::{
    App,
    access::{Permission, WebResult, identify_v4, missing},
    merge_method::Method,
    sessions::page_locale,
    squash::Policy,
    web::escape,
};
use axum::{
    Router,
    extract::{Path, State},
    http::{HeaderMap, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};

const SETTINGS_STYLE: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/settings-0a85475764aef5d8a80b73119c49c8580f964282e87b0e6ba3802792c53f78e9.css">"#;

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/assets/project-settings.css",
            get(async || {
                (
                    [(axum::http::header::CONTENT_TYPE, "text/css; charset=utf-8")],
                    include_str!("../../web/project_settings/unavailable.css"),
                )
            }),
        )
        .route("/{owner}/{project}/edit", get(general))
        .route(
            "/{owner}/{project}/-/settings/ci_cd",
            get(ci::page).post(ci::save),
        )
        .route(
            "/{owner}/{project}/-/variables",
            axum::routing::patch(super::ci_variables::web::patch),
        )
        .route("/{owner}/{project}/-/settings/general", post(write::save))
        .route(
            "/{owner}/{project}/-/settings/general/{action}",
            post(write::action),
        )
        .route(
            "/{owner}/{project}/-/settings/merge_requests",
            get(merge).post(write::save),
        )
}

pub(super) async fn avatar(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let project = super::find_from(&app, &actor, &id, super::VISIBLE_PROJECTS).await?;
    let (mime, content): (String, Vec<u8>) = sqlx::query_as(
        "SELECT a.content_type,a.content FROM project_avatars a
         JOIN forge_visible_projects($1) p ON p.id=a.project_id WHERE a.project_id=$2",
    )
    .bind(actor)
    .bind(project.id)
    .fetch_optional(&app.db)
    .await
    .map_err(crate::access::internal)?
    .ok_or_else(missing)?;
    Ok((
        [
            (header::CONTENT_TYPE, mime.as_str()),
            (header::CACHE_CONTROL, "private, no-store"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            (header::CONTENT_SECURITY_POLICY, "default-src 'none'"),
        ],
        content,
    )
        .into_response())
}

async fn access(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    slug: &str,
) -> WebResult<(String, Project)> {
    let actor = identify_v4(&app.db, headers).await?;
    let project = super::find(app, &actor, &format!("{owner}/{slug}")).await?;
    if Permission::from_role(&project.role)? < Permission::Maintain {
        return Err(missing());
    }
    Ok((actor, project))
}

async fn general(
    State(app): State<App>,
    Path((owner, slug)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (actor, project) = access(&app, &headers, &owner, &slug).await?;
    let body = general::body(&app, &headers, &actor, &project).await?;
    let mut assets = stock_shell::scripts(&["pages.projects.edit"]);
    assets.push_str(SETTINGS_STYLE);
    assets.push_str(r#"<link rel="stylesheet" href="/assets/page_bundles/projects_edit-08fb81083268f8761e84ff0df43dbdf9de81636e9f371d6ace96533769c1ec5c.css"><link rel="stylesheet" href="/assets/project-settings.css">"#);
    stock_shell::render(
        &app,
        &project,
        &actor,
        stock_shell::Page {
            active: "general",
            lang: page_locale(&headers),
            title: "General",
            id: "projects:edit",
            body: &body,
            assets: &assets,
            reference: None,
            type_id: "",
            globals: None,
        },
    )
    .await
}

pub(in crate::v4) async fn remove_source_by_default(
    app: &App,
    project: &Project,
) -> WebResult<bool> {
    sqlx::query_scalar("SELECT remove_source_branch_after_merge FROM forge_projects WHERE id=$1")
        .bind(project.id)
        .fetch_one(&app.db)
        .await
        .map_err(crate::access::internal)
}

async fn merge(
    State(app): State<App>,
    Path((owner, slug)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (actor, p) = access(&app, &headers, &owner, &slug).await?;
    let checked = |selected| if selected { " checked=\"checked\"" } else { "" };
    // Older projects allow a per-request strategy until a method is selected.
    // Saving only the squash or discussion policy must preserve this choice.
    let body = format!(
        include_str!("../../web/project_settings/merge.html"),
        path = escape(&format!("{}/{}", p.owner, p.name)),
        id = p.api_id,
        remove_source = checked(remove_source_by_default(&app, &p).await?),
        merge = checked(p.merge_method == Some(Method::Merge)),
        rebase_merge = checked(p.merge_method == Some(Method::RebaseMerge)),
        ff = checked(p.merge_method == Some(Method::Ff)),
        always = checked(p.squash_option == Policy::Always),
        default_on = checked(p.squash_option == Policy::DefaultOn),
        default_off = checked(p.squash_option == Policy::DefaultOff),
        never = checked(p.squash_option == Policy::Never),
        resolved = checked(p.require_resolved_discussions)
    );
    stock_shell::render(
        &app,
        &p,
        &actor,
        stock_shell::Page {
            active: "merge_request_settings",
            lang: page_locale(&headers),
            title: "Merge requests",
            id: "projects:settings:merge_requests:show",
            body: &body,
            assets: &stock_shell::scripts(&["pages.projects.settings.merge_requests"]),
            reference: None,
            type_id: "",
            globals: None,
        },
    )
    .await
}
