use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    sessions::page_locale,
    v4::{VISIBLE_PROJECTS, find_from},
    web::escape,
};
use axum::{http::HeaderMap, response::Response};
use serde_json::json;

use super::stock_shell::{Page, enabled, render, with_path};

const WORK_ITEMS_ENTRY: &str = "/assets/webpack/pages.projects.work_items.7f0e01fc.chunk.js";
const WORK_ITEM_EDITOR: &str = "/assets/webpack/content_editor.db81d012.chunk.js";
const WORK_ITEM_TYPE_FILTER: &str = "/assets/webpack/86719.05c9886f.chunk.js";
const MERGE_REQUESTS_ENTRY: &str =
    "/assets/webpack/pages.projects.merge_requests.index.ad9495c0.chunk.js";

fn available(app: &App, entry: &str) -> bool {
    enabled(app)
        && app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(entry))
}

pub(crate) fn incidents_available(app: &App) -> bool {
    available(app, WORK_ITEMS_ENTRY)
        && available(app, WORK_ITEM_TYPE_FILTER)
        && available(app, super::stock_shell::ILLUSTRATIONS)
}

pub(crate) async fn branch_proposal(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    iid: i64,
) -> WebResult<Response> {
    let actor = crate::v4::viewer(app, headers).await?;
    let project = find_from(app, &actor, path, VISIBLE_PROJECTS).await?;
    let info = crate::v4::work_items::detail(app, &actor, project.id, iid)
        .await?
        .ok_or_else(missing)?;
    let fork: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_forks WHERE project_id=$1)")
            .bind(project.id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
    let mut name = iid.to_string();
    if info.row.confidential {
        name.push_str("-confidential-issue");
    } else {
        for word in info
            .row
            .title
            .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
        {
            if word.is_empty() {
                continue;
            }
            if name.len() + word.len() >= 100 {
                break;
            }
            name.push('-');
            name.push_str(&word.to_ascii_lowercase());
        }
    }
    let can_create = project.code_visible()
        && !info.row.is_closed
        && info.writable
        && !fork
        && project
            .direct_level
            .max(project.group_level)
            .is_some_and(|level| level >= i32::from(Permission::Write.level()));
    if project.code_visible() {
        let (_, repo) = crate::v4::open_repository(app, actor, project)?;
        if repo
            .output(
                &[
                    "show-ref",
                    "--verify",
                    "--quiet",
                    &format!("refs/heads/{name}"),
                ],
                0,
            )
            .await?
            .is_some()
        {
            let mut suggested = None;
            for suffix in 2..=5 {
                let candidate = format!("{name}-{suffix}");
                if repo
                    .output(
                        &[
                            "show-ref",
                            "--verify",
                            "--quiet",
                            &format!("refs/heads/{candidate}"),
                        ],
                        0,
                    )
                    .await?
                    .is_none()
                {
                    suggested = Some(candidate);
                    break;
                }
            }
            name = suggested.unwrap_or_else(|| {
                format!(
                    "{name}-{}",
                    &uuid::Uuid::new_v4().simple().to_string()[..16]
                )
            });
        }
    }
    crate::v4::json::response(&json!({"can_create_branch":can_create,"suggested_branch_name":name}))
}

pub(crate) enum WorkItemPage<'a> {
    Index,
    New,
    Show(i64, &'a str),
}

pub(crate) async fn work_items(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    owner: &str,
    name: &str,
    view: WorkItemPage<'_>,
    query: Option<&str>,
) -> WebResult<Option<Response>> {
    if !available(app, WORK_ITEMS_ENTRY)
        || (!matches!(view, WorkItemPage::Index) && !available(app, WORK_ITEM_EDITOR))
    {
        return Ok(None);
    }
    let full_path = format!("{owner}/{name}");
    let project = find_from(app, actor, &full_path, VISIBLE_PROJECTS).await?;
    let incidents = query.is_some_and(|query| {
        let mut types =
            url::form_urlencoded::parse(query.as_bytes()).filter(|(key, _)| key == "type[]");
        types.next().is_some_and(|(_, id)| id == "2") && types.next().is_none()
    }) && incidents_available(app);
    let router_path = with_path(&app.origin, full_path.split('/').chain(["-", "work_items"]))?;
    let body = format!(
        r#"<div id="js-work-items" data-full-path="{}" data-default-branch="{}" data-router-path="{}"></div>"#,
        escape(&full_path),
        escape(&project.default_branch),
        escape(router_path.path())
    );
    let (page, type_id, title) = match view {
        WorkItemPage::New => (
            "projects:work_items:new",
            String::new(),
            "New issue".to_owned(),
        ),
        WorkItemPage::Show(iid, title) => (
            "projects:work_items:show",
            iid.to_string(),
            format!("{title} (#{iid})"),
        ),
        WorkItemPage::Index => (
            "projects:work_items:index",
            String::new(),
            "Work items".to_owned(),
        ),
    };
    render(
        app,
        &project,
        actor,
        Page {
            lang: page_locale(headers),
            active: if incidents {
                "incidents"
            } else {
                "project_issue_list"
            },
            body: &body,
            assets: include_str!("stock_workitems_assets.html"),
            id: page,
            type_id: &type_id,
            title: &format!("{title} · {}", project.display_name),
            reference: None,
            globals: None,
        },
    )
    .await
    .map(Some)
}

pub(crate) async fn merge_requests(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    owner: &str,
    name: &str,
    uri: &axum::http::Uri,
) -> WebResult<Option<Response>> {
    if !available(app, MERGE_REQUESTS_ENTRY) {
        return Ok(None);
    }
    let full_path = format!("{owner}/{name}");
    let project = find_from(app, actor, &full_path, VISIBLE_PROJECTS).await?;
    let (allowed, any, preference): (bool, bool, Option<String>) = sqlx::query_as(
        "SELECT forge_merge_requests_available($1,$2), EXISTS(SELECT FROM reviews WHERE project_id=$1),
        (SELECT profile_details->>'merge_requests_sort' FROM accounts WHERE username=$2)",
    )
    .bind(project.id)
    .bind(actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    if !allowed || !project.code_visible() {
        return Err(missing());
    }
    let can_create = project
        .direct_level
        .max(project.group_level)
        .is_some_and(|level| level >= 30);
    let path = with_path(&app.origin, full_path.split('/'))?;
    let releases_path = format!("/api/v4/projects/{}/releases", project.api_id);
    let new_path = if can_create {
        format!(
            " data-new-merge-request-path=\"{}/-/merge_requests/new\"",
            escape(path.path())
        )
    } else {
        String::new()
    };
    let can_bulk_update = if can_create {
        let mut connection = app.db.acquire().await.map_err(internal)?;
        crate::v4::lifecycle::is_writable(&mut connection, project.id).await?
    } else {
        false
    };
    let sidebar = if can_bulk_update {
        format!(
            include_str!("../../../web/merge_requests/bulk_update.html"),
            full_path = escape(&full_path),
            owner = escape(owner),
            project = escape(name),
            project_id = project.api_id,
            icons = super::stock_shell::SPRITE_ICONS,
        )
    } else {
        String::new()
    };
    // Explicit sort links take precedence over the viewer's saved default.
    let sort = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .find(|(key, _)| key == "sort")
        .map(|(_, value)| value.into_owned())
        .or(preference)
        .unwrap_or_default();
    let sort = escape(&sort);
    let body = format!(
        r#"<div class="js-merge-request-list-root" data-full-path="{}" data-namespace-id="{}"
 data-is-signed-in="{}" data-initial-sort="{sort}" data-has-any-merge-requests="{any}" data-issuable-type="merge_request"
 data-releases-endpoint="{}" data-can-bulk-update="{can_bulk_update}"{new_path}></div>{sidebar}"#,
        escape(&full_path),
        project.api_id,
        !actor.is_empty(),
        escape(&releases_path),
    );
    render(
        app,
        &project,
        actor,
        Page {
            lang: page_locale(headers),
            active: "project_merge_request_list",
            body: &body,
            assets: include_str!("stock_mr_list_assets.html"),
            id: "projects:merge_requests:index",
            type_id: "",
            title: &format!("Merge requests · {}", project.display_name),
            reference: None,
            globals: None,
        },
    )
    .await
    .map(Some)
}
