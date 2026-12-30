use super::{App, HeaderMap, Project, WebResult, escape, page_locale};
use crate::{
    access::internal,
    v4::{forks, portable, project_summary},
};
use axum::extract::{Path, State};
use serde_json::{Value, json};

pub(super) const FEATURES: &[(&str, &str)] = &[
    ("issues_access_level", "issuesAccessLevel"),
    ("repository_access_level", "repositoryAccessLevel"),
    ("merge_requests_access_level", "mergeRequestsAccessLevel"),
    ("builds_access_level", "buildsAccessLevel"),
    ("wiki_access_level", "wikiAccessLevel"),
    ("snippets_access_level", "snippetsAccessLevel"),
    (
        "package_registry_access_level",
        "packageRegistryAccessLevel",
    ),
    ("pages_access_level", "pagesAccessLevel"),
    ("releases_access_level", "releasesAccessLevel"),
    (
        "container_registry_access_level",
        "containerRegistryAccessLevel",
    ),
];

async fn forms(app: &App, p: &Project, path: &str, info: &Value) -> WebResult<String> {
    let ceiling: String = sqlx::query_scalar("SELECT forge_project_visibility_for($1,'public')")
        .bind(&p.owner)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    let mut permissions: Value = serde_json::from_str(include_str!(
        "../../../web/project_settings/permissions.json"
    ))
    .map_err(internal)?;
    permissions["allowedVisibilityOptions"] = match ceiling.as_str() {
        "public" => json!([0, 10, 20]),
        "internal" => json!([0, 10]),
        _ => json!([0]),
    };
    permissions["pagesAvailable"] = json!(app.pages.is_some());
    permissions["pagesAccessControlEnabled"] = json!(app.pages.is_some());
    permissions["canChangeVisibilityLevel"] = json!(p.role == "owner");
    permissions["membersPagePath"] = json!(format!("/{path}/-/project_members"));
    permissions["registryAvailable"] = json!(!info["container_registry_access_level"].is_null());
    let mut current = json!({
        "visibilityLevel": match p.visibility.as_str() {"private"=>0,"internal"=>10,_=>20},
        "lfsEnabled":info["lfs_enabled"],
        "requestAccessEnabled":info["request_access_enabled"],
        "packagesEnabled":info["packages_enabled"],
        "packageRegistryAllowAnyoneToPullOption":true,
    });
    for &(key, prop) in FEATURES {
        current[prop] = json!(match info[key].as_str() {
            Some("disabled") => 0,
            Some("private") => 10,
            Some("public") => 30,
            _ => 20,
        });
    }
    permissions["currentSettings"] = current;
    Ok(format!(
        include_str!("../../../web/project_settings/forms.html"),
        avatar = p.avatar_path().unwrap_or_default(),
        removable = p.has_avatar,
        path = path,
        id = p.api_id,
        name = escape(&p.display_name),
        description = escape(&p.description),
        topics = escape(&info["topics"].to_string()),
        permissions = permissions.to_string().replace('<', "\\u003c")
    ))
}

pub(super) async fn body(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    p: &Project,
) -> WebResult<String> {
    let path = escape(&format!("{}/{}", p.owner, p.name));
    let info = project_summary::full(app, actor, p).await?;
    let marked = !info["marked_for_deletion_at"].is_null();
    let archived = info["archived"] == true;
    let mut forms_html = String::new();
    let mut export = String::new();
    let mut owner = String::new();
    if !marked && !archived {
        forms_html = forms(app, p, &path, &info).await?;
        let result = portable::status(
            State(app.clone()),
            headers.clone(),
            Path(p.api_id.to_string()),
        )
        .await?
        .0;
        let status = match result["export_status"].as_str() {
            Some("finished") => format!(
                r#"<a class="gl-button btn btn-md btn-default" download href="/{path}/download_export"><span class="gl-button-text">Download export</span></a>"#
            ),
            Some("queued" | "started") => {
                "<p>Export in progress. Refresh the page to check its status.</p>".to_owned()
            }
            Some("failed") => "<p>Export failed. Try again.</p>".to_owned(),
            _ => String::new(),
        };
        export = format!(
            include_str!("../../../web/project_settings/export.html"),
            status = status,
            path = path
        );
    }
    if p.role == "owner" {
        let (date,fork,reviews):(chrono::NaiveDate,bool,i64)=sqlx::query_as(
            "SELECT (coalesce(deletion_marked_at,now()) AT TIME ZONE 'UTC')::date + forge_deletion_days(),
                EXISTS(SELECT FROM project_forks WHERE project_id=$1),
                (SELECT count(*) FROM reviews WHERE project_id=$1 AND forge_merge_requests_available($1,$2))
                FROM projects WHERE id=$1"
        ).bind(p.id).bind(actor).fetch_one(&app.db).await.map_err(internal)?;
        if marked {
            owner.push_str(&format!(
                include_str!("../../../web/project_settings/restore.html"),
                date = date,
                path = path
            ));
        } else {
            owner.push_str(&format!(
                include_str!("../../../web/project_settings/archive.html"),
                path = path,
                id = p.api_id,
                action = if archived { "unarchive" } else { "archive" }
            ));
            if !archived {
                owner.push_str(&format!(
                    include_str!("../../../web/project_settings/owner.html"),
                    path = path,
                    id = p.api_id,
                    base = escape(&format!("{}{}/", app.origin, p.owner)),
                    slug = escape(&p.name)
                ));
                owner.push_str(&forks::settings(app, p, actor, page_locale(headers)).await?);
            }
        }
        let message = if marked {
            "This action will permanently delete this project, including all its resources."
                .to_owned()
        } else {
            format!(
                "This action will permanently delete this project, including all its resources, on <strong>{date}</strong>. Scheduled pipelines will not run during deletion."
            )
        };
        owner.push_str(&format!(
            include_str!("../../../web/project_settings/delete.html"),
            path = path,
            full = escape(&format!("{} / {}", p.namespace_full_name, p.display_name)),
            title = if marked {
                "Delete project permanently"
            } else {
                "Delete project"
            },
            message = message,
            action = if marked { "purge" } else { "delete" },
            date = date,
            marked = marked,
            forks = info["forks_count"],
            fork = fork,
            reviews = reviews,
            stars = info["star_count"],
            issues = info["open_issues_count"].as_i64().unwrap_or_default()
        ));
    }
    Ok(format!(
        include_str!("../../../web/project_settings/general.html"),
        forms = forms_html,
        export = export,
        owner = owner
    ))
}
