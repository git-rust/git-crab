use super::{markdown, stock_shell};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    v4::{self, ci_visibility, environments, input::Input, issues, lifecycle},
    web::{escape, repository_login},
};
use axum::{
    Json, Router,
    extract::{FromRequest, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, Method, StatusCode, Uri, header},
    response::{IntoResponse, Redirect, Response},
    routing::{get, post},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::json;

mod list;

const HELP: &str = "/help/ci/environments/_index.md";
const ENTRY: &str = "/assets/webpack/pages.projects.environments.index.e786b125.chunk.js";
const DEPLOYMENT_ENTRY: &str = "/assets/webpack/pages.projects.deployments.show.f50e6077.chunk.js";
const STYLE: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/environments-063214d9c5c8d060e66c014354806624aff41466b57a4d2779891222306a052c.css">"#;
const COMMON: &[&str] = &["72760.909cf0f3", "49880.cb566f19"];
const LIST: &[&str] = &["61098.b7c29afb"];
const DETAIL: &[&str] = &["27730.aea9914e"];
const FORM: &[&str] = &["31486.317819a6"];
const EDITOR: &[&str] = &[
    "prosemirror.cd5107cd",
    "31639.7fb853a3",
    "43064.5f1df33e",
    "322.70bf6316",
    "48075.f80f1ee1",
    "17443.ff5a8fd7",
];

pub(super) fn enabled(app: &App) -> bool {
    stock_shell::enabled(app)
        && app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(ENTRY))
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/{owner}/{project}/-/environments", get(index))
        .route("/{owner}/{project}/-/environments.json", get(list::index))
        .route(
            "/{owner}/{project}/-/environments/folders/{*folder}",
            get(folder),
        )
        .route("/{owner}/{project}/-/environments/new", get(new))
        .route("/{owner}/{project}/-/environments/{id}", get(detail))
        .route("/{owner}/{project}/-/environments/{id}/edit", get(edit))
        .route(
            "/{owner}/{project}/-/environments/{id}/deployments/{iid}",
            get(deployment),
        )
        .route("/{owner}/{project}/-/environments/{id}/stop", post(stop))
        .route(
            "/{owner}/{project}/-/environments/{id}/cancel_auto_stop",
            post(cancel_auto_stop),
        )
}

async fn disabled(app: &App, project: &v4::Project) -> WebResult<bool> {
    Ok(ci_visibility::stored(&app.db, project)
        .await?
        .is_some_and(|settings| settings.builds_access_level == ci_visibility::Level::Disabled))
}

pub(super) async fn show_link(app: &App, project: &v4::Project) -> WebResult<bool> {
    Ok(enabled(app)
        && environments::permission(project, Permission::Read).is_ok()
        && !disabled(app, project).await?)
}

async fn context(app: &App, headers: &HeaderMap, requested: &str) -> WebResult<issues::Context> {
    if !enabled(app) {
        return Err(missing());
    }
    let actor = v4::viewer(app, headers).await?;
    let project = v4::find_from(app, &actor, requested, v4::READABLE_PROJECTS).await?;
    let permission = environments::permission(&project, Permission::Read)?;
    if disabled(app, &project).await? {
        return Err(missing());
    }
    Ok(issues::Context {
        project,
        actor,
        permission,
    })
}

fn project_path(ctx: &issues::Context) -> String {
    format!("{}/{}", ctx.project.owner, ctx.project.name)
}

fn path(ctx: &issues::Context) -> String {
    format!("/{}/-/environments", project_path(ctx))
}

fn writer(ctx: &issues::Context) -> bool {
    ctx.permission >= Permission::Write && !ctx.actor.is_empty()
}

async fn write_enabled(app: &App, ctx: &issues::Context) -> WebResult<bool> {
    if !writer(ctx) {
        return Ok(false);
    }
    let mut db = app.db.acquire().await.map_err(internal)?;
    lifecycle::is_writable(&mut db, ctx.project.id).await
}

async fn write_context(
    app: &App,
    headers: &HeaderMap,
    requested: &str,
) -> WebResult<issues::Context> {
    let ctx = context(app, headers, requested).await?;
    if !writer(&ctx) {
        return Err(issues::forbidden());
    }
    Ok(ctx)
}

fn timestamp(value: DateTime<Utc>) -> String {
    value.to_rfc3339_opts(SecondsFormat::Millis, true)
}

fn json_requested(headers: &HeaderMap) -> bool {
    headers
        .get(header::ACCEPT)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| value.contains("application/json"))
}

fn append_chunks(assets: &mut String, chunks: &[&str]) {
    for chunk in chunks {
        assets.push_str(&format!(
            r#"<script defer src="/assets/webpack/{chunk}.chunk.js"></script>"#
        ));
    }
}

async fn render(
    app: &App,
    headers: &HeaderMap,
    ctx: &issues::Context,
    action: &str,
    title: &str,
    body: &str,
) -> WebResult<Response> {
    let mut assets = String::new();
    if action == "show" {
        assets.push_str(r#"<link rel="stylesheet" href="/assets/page_bundles/xterm-6de1d57808351ee035c90066f0b5d625eb5945cd23149156f7ad44f1364b4222.css">"#);
    }
    assets.push_str(STYLE);
    if action == "show" {
        assets.push_str(r#"<link rel="stylesheet" href="/assets/page_bundles/ci_status-a006c60710290cfcd08d0078175fd4a707bd5222916575db6bd236cbd8a8bbe8.css">"#);
    }
    match action {
        "index" | "folder" => {
            append_chunks(&mut assets, COMMON);
            append_chunks(&mut assets, LIST);
        }
        "show" => {
            append_chunks(&mut assets, &["25175.a007eca4"]);
            append_chunks(&mut assets, COMMON);
            append_chunks(&mut assets, DETAIL);
        }
        "new" | "edit" => {
            append_chunks(&mut assets, EDITOR);
            append_chunks(&mut assets, COMMON);
            append_chunks(&mut assets, FORM);
        }
        _ => return Err(missing()),
    }
    let entry = match action {
        "index" => "e786b125",
        "folder" => "a1c3d0b2",
        "show" => "d3db7bff",
        "new" => "414ee1e6",
        "edit" => "6e72d5d4",
        _ => return Err(missing()),
    };
    append_chunks(
        &mut assets,
        &[&format!("pages.projects.environments.{action}.{entry}")],
    );
    stock_shell::render(
        app,
        &ctx.project,
        &ctx.actor,
        stock_shell::Page {
            lang: crate::sessions::page_locale(headers),
            active: "environments",
            id: &format!("projects:environments:{action}"),
            type_id: "projects:environments",
            title,
            body,
            assets: &assets,
            reference: None,
            globals: None,
        },
    )
    .await
}

async fn index(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let ctx = match context(&app, &headers, &format!("{owner}/{project}")).await {
        Ok(ctx) => ctx,
        Err(error) => return repository_login(&app, &headers, &Method::GET, &uri, error),
    };
    if json_requested(&headers) {
        let query = Query::<list::Filters>::try_from_uri(&uri)
            .map_err(|_| v4::bad_request("Invalid environment filters"))?;
        return list::response(&app, &ctx, &uri, query.0, None).await;
    }
    let path = escape(&path(&ctx));
    let project_path = escape(&project_path(&ctx));
    let can_create = write_enabled(&app, &ctx).await?;
    let project_id = ctx.project.api_id;
    let body = format!(
        r#"<h1 class="gl-sr-only">Environments</h1>
<div id="environments-table" data-endpoint="{path}.json" data-can-read-environment="true" data-can-create-environment="{can_create}" data-new-environment-path="{path}/new" data-help-page-path="{HELP}" data-project-path="{project_path}" data-project-id="{project_id}"></div>"#,
    );
    render(&app, &headers, &ctx, "index", "Environments", &body).await
}

async fn folder(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, folder)): Path<(String, String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let ctx = match context(&app, &headers, &format!("{owner}/{project}")).await {
        Ok(ctx) => ctx,
        Err(error) => return repository_login(&app, &headers, &Method::GET, &uri, error),
    };
    if let Some(name) = folder
        .strip_suffix(".json")
        .or_else(|| json_requested(&headers).then_some(folder.as_str()))
    {
        let query = Query::<list::Filters>::try_from_uri(&uri)
            .map_err(|_| v4::bad_request("Invalid environment filters"))?;
        return list::response(&app, &ctx, &uri, query.0, Some(name)).await;
    }
    let folder_path = format!("{}/folders/{}", path(&ctx), encode_segment(&folder));
    let body = format!(
        r#"<div id="environments-folder-list-view" data-endpoint="{}.json" data-folder-name="{}" data-project-path="{}" data-help-page-path="{HELP}" data-can-read-environment="true"></div>"#,
        escape(&folder_path),
        escape(&folder),
        escape(&project_path(&ctx)),
    );
    render(
        &app,
        &headers,
        &ctx,
        "folder",
        &format!("Environments in {folder}"),
        &body,
    )
    .await
}

fn encode_segment(segment: &str) -> String {
    // Let URL's path encoder preserve spaces and punctuation inside a single segment.
    let mut url = url::Url::parse("https://example.invalid/").expect("fixed URL");
    url.path_segments_mut()
        .expect("hierarchical URL")
        .push(segment);
    url.path()[1..].to_owned()
}

async fn load(app: &App, ctx: &issues::Context, id: i64) -> WebResult<environments::Environment> {
    sqlx::query_as("SELECT * FROM ci_environments WHERE project_id=$1 AND id=$2")
        .bind(ctx.project.id)
        .bind(id)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, id)): Path<(String, String, i64)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let ctx = match context(&app, &headers, &format!("{owner}/{project}")).await {
        Ok(ctx) => ctx,
        Err(error) => return repository_login(&app, &headers, &Method::GET, &uri, error),
    };
    let row = load(&app, &ctx, id).await?;
    let path = path(&ctx);
    let base = format!("{path}/{id}");
    let write = write_enabled(&app, &ctx).await?;
    let has_action = row.state == "available"
        && sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM ci_environment_stop_jobs WHERE environment_id=$1)",
        )
        .bind(id)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    let data = json!({
        "name": row.name, "id": id, "project_full_path": project_path(&ctx), "base_path": base,
        "external_url": row.external_url,
        "can_update_environment": write, "can_destroy_environment": write && row.state == "stopped",
        "can_stop_environment": write, "can_admin_environment": write,
        "environments_fetch_path": format!("{path}.json"),
        "environment_edit_path": format!("{base}/edit"),
        "environment_stop_path": format!("{base}/stop"),
        "environment_delete_path": delete_path(&ctx, id),
        "environment_cancel_auto_stop_path": format!("{base}/cancel_auto_stop"),
        "environment_terminal_path": format!("{base}/terminal"),
        "has_terminals": false, "is_environment_available": row.state == "available",
        "state": row.state, "has_stop_action": has_action,
        "description_html": row.description.as_deref().map(markdown::render).unwrap_or_default(),
        "auto_stop_at": row.auto_stop_at.map(timestamp),
        "graphql_etag_key": format!("{path}.json"),
    });
    let body = format!(
        r#"<div id="environments-detail-view" data-details="{}" data-kas-tunnel-url="">
<div id="environments-detail-view-header"></div><div id="environment_details_page"></div></div>"#,
        escape(&data.to_string()),
    );
    render(
        &app,
        &headers,
        &ctx,
        "show",
        &format!("Environment {}", row.name),
        &body,
    )
    .await
}

fn delete_path(ctx: &issues::Context, id: i64) -> String {
    format!("/api/v4/projects/{}/environments/{id}", ctx.project.api_id)
}

async fn deployment(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, id, iid)): Path<(String, String, i64, i64)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let ctx = match context(&app, &headers, &format!("{owner}/{project}")).await {
        Ok(ctx) => ctx,
        Err(error) => return repository_login(&app, &headers, &Method::GET, &uri, error),
    };
    let environment = load(&app, &ctx, id).await?;
    let environment_id: i64 = sqlx::query_scalar(
        "SELECT environment_id FROM ci_deployment_details WHERE project_id=$1 AND iid=$2",
    )
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if environment_id != id {
        return Ok(Redirect::temporary(&format!(
            "{}/{environment_id}/deployments/{iid}",
            path(&ctx)
        ))
        .into_response());
    }
    let body = format!(
        r#"<div id="js-deployment-details" data-project-path="{}" data-environment-name="{}" data-deployment-iid="{iid}" data-graphql-etag-key="{}.json"></div>"#,
        escape(&project_path(&ctx)),
        escape(&environment.name),
        escape(&path(&ctx)),
    );
    let assets = format!(r#"<script defer src="{DEPLOYMENT_ENTRY}"></script>"#);
    stock_shell::render(
        &app,
        &ctx.project,
        &ctx.actor,
        stock_shell::Page {
            lang: crate::sessions::page_locale(&headers),
            active: "environments",
            id: "projects:deployments:show",
            type_id: "projects:deployments",
            title: &format!("Deployment #{iid}"),
            body: &body,
            assets: &assets,
            reference: None,
            globals: None,
        },
    )
    .await
}

async fn new(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    form(&app, &headers, &format!("{owner}/{project}"), &uri, None).await
}

async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, id)): Path<(String, String, i64)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    form(
        &app,
        &headers,
        &format!("{owner}/{project}"),
        &uri,
        Some(id),
    )
    .await
}

async fn form(
    app: &App,
    headers: &HeaderMap,
    requested: &str,
    uri: &Uri,
    id: Option<i64>,
) -> WebResult<Response> {
    let ctx = match context(app, headers, requested).await {
        Ok(ctx) => ctx,
        Err(error) => return repository_login(app, headers, &Method::GET, uri, error),
    };
    if !write_enabled(app, &ctx).await? {
        return Err(issues::forbidden());
    }
    let (action, name_data, title) = if let Some(id) = id {
        let environment = load(app, &ctx, id).await?;
        (
            "edit",
            format!(r#" data-environment-name="{}""#, escape(&environment.name)),
            format!("Edit · {} · Environments", environment.name),
        )
    } else {
        ("new", String::new(), "New environment".to_owned())
    };
    let project = escape(&project_path(&ctx));
    let path = escape(&path(&ctx));
    let body = format!(
        r#"<div id="js-{action}-environment" data-project-environments-path="{path}" data-markdown-preview-path="/{project}/-/preview_markdown?target_type=Environment" data-project-path="{project}" data-kas-tunnel-url=""{name_data}></div>"#,
    );
    render(app, headers, &ctx, action, &title, &body).await
}

#[derive(Default, Deserialize)]
struct Stop {
    #[serde(default, deserialize_with = "v4::optional_boolean")]
    force: Option<bool>,
}

async fn stop(
    State(app): State<App>,
    Path((owner, project, id)): Path<(String, String, i64)>,
    Query(query): Query<Stop>,
    headers: HeaderMap,
    request: Request,
) -> Response {
    async fn execute(
        app: &App,
        ctx: &issues::Context,
        headers: &HeaderMap,
        id: i64,
        force: bool,
    ) -> WebResult<Response> {
        let row = load(app, ctx, id).await?;
        if !(row.state == "available" || (force && row.state == "stopping")) {
            return Err(missing());
        }
        let outcome = environments::stop_for_project(app, headers, ctx, id, force).await?;
        if outcome.error.is_some() {
            return Err(issues::forbidden());
        }
        let target = outcome.job.map_or_else(
            || format!("{}/{id}", path(ctx)),
            |job| format!("/{}/-/jobs/{job}", project_path(ctx)),
        );
        if json_requested(headers) {
            let redirect = app.origin.join(&target).map_err(internal)?;
            v4::json::response(&json!({"redirect_url": redirect.as_str()}))
        } else {
            Ok(Redirect::to(&target).into_response())
        }
    }
    let ctx = match write_context(&app, &headers, &format!("{owner}/{project}")).await {
        Ok(ctx) => ctx,
        Err(error) => return error.into_response(),
    };
    let body = if headers.contains_key(header::CONTENT_TYPE) {
        match Input::<Stop>::from_request(request, &app).await {
            Ok(Input(body)) => body,
            Err(rejection) => return rejection,
        }
    } else {
        Stop::default()
    };
    execute(
        &app,
        &ctx,
        &headers,
        id,
        body.force.or(query.force).unwrap_or_default(),
    )
    .await
    .into_response()
}

async fn cancel_auto_stop(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, id)): Path<(String, String, i64)>,
) -> WebResult<Response> {
    let ctx = write_context(&app, &headers, &format!("{owner}/{project}")).await?;
    let (_, token) = crate::access::authenticated_v4(&app.db, &headers).await?;
    let (mut tx, _) =
        crate::push_access::lease(&app.db, ctx.project.id, &ctx.actor, ctx.permission).await?;
    crate::access::lock_token(&mut tx, &ctx.actor, &token).await?;
    let changed: Option<i64> = sqlx::query_scalar(
        "UPDATE ci_environments SET auto_stop_at=NULL, updated_at=now() WHERE project_id=$1 AND id=$2
         AND auto_stop_at IS NOT NULL RETURNING id",
    )
    .bind(ctx.project.id).bind(id).fetch_optional(&mut *tx).await.map_err(internal)?;
    if changed.is_some() {
        tx.commit().await.map_err(internal)?;
    } else {
        let exists: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM ci_environments WHERE project_id=$1 AND id=$2)",
        )
        .bind(ctx.project.id)
        .bind(id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        if !exists {
            return Err(missing());
        }
        if json_requested(&headers) {
            return Ok((StatusCode::UNPROCESSABLE_ENTITY, Json(json!({
                "message":"Failed to cancel auto stop because the environment is not set as auto stop.",
            }))).into_response());
        }
    }
    if json_requested(&headers) {
        Ok(Json(json!({"message": "Auto stop successfully canceled."})).into_response())
    } else {
        Ok(Redirect::to(&format!("{}/{id}", path(&ctx))).into_response())
    }
}
