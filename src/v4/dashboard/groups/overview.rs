//! CE's group home panel and local Apollo resolver for paginated children.
use crate::{
    App,
    access::{WebResult, internal, missing},
    projects::creation_permissions,
    sessions,
    v4::{
        Pagination, bad_request,
        groups::{self, Namespace},
        web_repository::markdown,
    },
    web::{Content, escape},
};
use axum::{
    Extension,
    extract::Query,
    http::{HeaderMap, Uri, header},
    response::{IntoResponse, Redirect, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};

const STYLE: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/group-c0c4b0fbd0e143177ea2c7085baff122b1bcc2d2c1d48a73af2606b0cee8cda3.css">"#;
const EMPTY: &str = "/assets/illustrations/empty-state/empty-projects-md-37ca8dc8abe738fc1b534aa4c8978d500e7f5ee43de607299027a6628aa05c8e.svg";

pub(in crate::v4) async fn legacy_group(app: &App, actor: &str, key: &str) -> WebResult<Response> {
    let path:String=sqlx::query_scalar(&format!("SELECT n.full_path {} AND n.kind='group' AND (n.id=$2 OR n.full_path=$3) ORDER BY n.full_path=$3 DESC LIMIT 1",groups::VISIBLE_GROUPS))
        .bind(actor).bind(key.parse::<i64>().ok()).bind(key).fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(missing)?;
    Ok(Redirect::temporary(&format!("/groups/{path}")).into_response())
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Filters {
    page: Option<String>,
    active: Option<bool>,
    sort: String,
    filter: String,
    parent_id: Option<i64>,
}

pub(super) async fn children(app: &App, actor: &str, path: &str, uri: &Uri) -> WebResult<Response> {
    let Query(q) =
        Query::<Filters>::try_from_uri(uri).map_err(|_| bad_request("Invalid group filters"))?;
    let group = groups::web_group(&app.db, actor, path).await?;
    let page = Pagination {
        page: q.page,
        per_page: None,
    }
    .validate()?;
    let order = match q.sort.as_str() {
        "" | "created_desc" => "created_at DESC NULLS LAST",
        "created_asc" => "created_at NULLS FIRST",
        "updated_desc" => "updated_at DESC NULLS LAST",
        "updated_asc" => "updated_at NULLS FIRST",
        "name_desc" => "lower(name) DESC",
        "name_asc" => "lower(name)",
        "stars_desc" => "star_count DESC",
        "stars_asc" => "star_count",
        _ => return Err(bad_request("Unsupported group order")),
    };
    let sql = include_str!("children.sql")
        .replace("/* VISIBLE GROUPS */", groups::VISIBLE_GROUPS)
        .replace("/* ORDER */", &format!("type,{order},id"));
    let (total, mut result): (i64, Value) = sqlx::query_as(&sql)
        .bind(actor)
        .bind(group.id)
        .bind(q.parent_id.unwrap_or(group.id))
        .bind(!q.active.unwrap_or(true))
        .bind(q.filter.trim())
        .bind(page.offset() as i64)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    for item in result.as_array_mut().ok_or_else(missing)? {
        let group = item["type"] == "group";
        let path = item["full_path"].as_str().ok_or_else(missing)?;
        let url = if group {
            format!("/groups/{path}")
        } else {
            format!("/{path}")
        };
        let edit = if group {
            format!("{url}/-/edit")
        } else {
            format!("{url}/edit")
        };
        item["web_url"] = json!(url);
        item["edit_path"] = json!(edit);
        item["can_edit"] = json!(
            item["permission_integer"].as_i64().unwrap_or_default() >= if group { 50 } else { 40 }
        );
        item["can_archive"] = json!(false);
        item["can_remove"] = json!(false);
        item["can_transfer"] = json!(false);
        item["can_leave"] = json!(false);
        item["is_self_deletion_in_progress"] = json!(false);
        item["is_linked_to_subscription"] = json!(false);
        item["children_count"] = json!(
            item["subgroup_count"].as_i64().unwrap_or_default()
                + item["project_count"].as_i64().unwrap_or_default()
        );
        let description = item["description"].take();
        item["markdown_description"] =
            json!(markdown::render(description.as_str().unwrap_or_default()));
    }
    let mut response = page.response_body(&app.origin, uri, &result, total as u64)?;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    Ok(response)
}

pub(super) async fn page(
    app: &App,
    actor: &str,
    path: &str,
    headers: &HeaderMap,
) -> WebResult<Response> {
    let g = groups::web_group(&app.db, actor, path).await?;
    let lang = sessions::page_locale(headers);
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let (icon, visibility) = match g.visibility.as_str() {
        "public" => (
            "earth",
            text(
                "Public - The group and any public projects can be viewed without any authentication.",
                "Публичная группа",
            ),
        ),
        "internal" => (
            "shield",
            text(
                "Internal - The group and any internal projects can be viewed by any logged in user except external users.",
                "Внутренняя группа",
            ),
        ),
        _ => (
            "lock",
            text(
                "Private - The group and its projects can only be viewed by members.",
                "Приватная группа",
            ),
        ),
    };
    let badges = if g.pending_deletion {
        format!(
            r#"<span class="gl-badge badge badge-pill badge-warning"><span class="gl-badge-content">{}</span></span>"#,
            text("Pending deletion", "Ожидает удаления")
        )
    } else if g.archived {
        format!(
            r#"<span class="gl-badge badge badge-pill badge-info"><span class="gl-badge-content">{}</span></span>"#,
            text("Archived", "В архиве")
        )
    } else {
        String::new()
    };
    let subgroup_path = format!("/groups/new?parent_id={}#create-group-pane", g.id);
    let project_path = format!("/projects/new?namespace_id={}#blank_project", g.id);
    let (create, subgroups, actions) = if actor.is_empty() {
        (false, false, String::new())
    } else {
        let mut conn = app.db.acquire().await.map_err(internal)?;
        let create = creation_permissions(&mut conn, actor, &[g.id])
            .await?
            .get(&g.id)
            == Some(&true);
        let subgroups = !g.archived
            && !g.pending_deletion
            && (g.access_level == 50
                || (g.access_level >= 40 && g.subgroup_creation_level == "maintainer"));
        let project = if create {
            format!(
                r#"<a data-testid="new-project-button" class="gl-button btn btn-md btn-confirm" href="{project_path}"><span class="gl-button-text">{}</span></a>"#,
                text("Create project", "Создать проект")
            )
        } else {
            String::new()
        };
        let subgroup = if subgroups {
            format!(
                r#"<a data-testid="new-subgroup-button" class="gl-button btn btn-md btn-default" href="{subgroup_path}"><span class="gl-button-text">{}</span></a>"#,
                text("Create subgroup", "Создать подгруппу")
            )
        } else {
            String::new()
        };
        let notification_level:Option<String>=sqlx::query_scalar(
            "SELECT level FROM account_scoped_notification_settings WHERE username=$1 AND namespace_id=$2 AND project_id IS NULL"
        ).bind(actor).bind(g.id).fetch_optional(&mut *conn).await.map_err(internal)?;
        let notifications = if g.access_level > 0 || g.visibility != "private" {
            format!(
                r#"<div class="js-vue-notification-dropdown" data-container-class="gl-align-top" data-disabled="false" data-dropdown-items="{}" data-group-id="{}" data-help-page-path="/help/user/profile/notifications.md" data-notification-level="{}"></div>"#,
                crate::v4::notification_settings::dropdown_items(true),
                g.id,
                escape(notification_level.as_deref().unwrap_or("global"))
            )
        } else {
            String::new()
        };
        let actions = format!(
            include_str!("../../../../web/groups/actions.html"),
            id = g.id,
            id_label = text("Group ID:", "ID группы:"),
            project = project,
            subgroup = subgroup,
            notifications = notifications,
            group = escape(&metadata(&g).to_string())
        );
        (create, subgroups, actions)
    };
    let data = json!({"subgroups_and_projects_endpoint":format!("/groups/{}/-/children.json",g.full_path),
        "initial_sort":"created_desc","full_path":g.full_path,
        "new_subgroup_path":subgroup_path,"new_project_path":project_path,
        "can_create_subgroups":subgroups,"can_create_projects":create,"empty_projects_illustration":EMPTY});
    let description=g.description.as_deref().filter(|d|!d.is_empty()).map(|d|format!(
        r#"<div class="group-home-desc gl-mt-2"><div class="home-panel-description gl-text-subtle gl-break-words"><div class="home-panel-description-markdown read-more-container" itemprop="description">{}</div><button class="gl-button btn btn-md btn-link js-read-more-trigger @lg/panel:gl-hidden" type="button"><span class="gl-button-text">{}</span></button></div></div>"#,
        markdown::render(d),text("Read more","Подробнее")
    )).unwrap_or_default();
    let initial = g
        .name
        .chars()
        .next()
        .unwrap_or_default()
        .to_uppercase()
        .to_string();
    let body = format!(
        include_str!("../../../../web/groups/overview.html"),
        color = g.id % 7 + 1,
        initial = escape(&initial),
        name = escape(&g.name),
        icon = icon,
        visibility = visibility,
        badges = badges,
        actions = actions,
        description = description,
        data = escape(&data.to_string())
    );
    Ok(Extension(Content {
        title: g.full_name,
        body,
        assets: STYLE.into(),
        guest: actor.is_empty(),
        lang,
    })
    .into_response())
}

fn metadata(group: &Namespace) -> Value {
    let url = format!("/groups/{}", group.full_path);
    // Administrative actions supported by GitCrab are in the group edit page.
    json!({"id":group.id,"name":group.name,"full_name":group.full_name,"full_path":group.full_path,
        "path":group.path,"parent_id":group.parent_id,"visibility":group.visibility,"type":"group",
        "web_url":url,"edit_path":format!("{url}/-/edit"),"can_edit":group.access_level==50,
        "can_archive":false,"can_transfer":false,"can_remove":false,"can_leave":false,
        "archived":group.archived,"marked_for_deletion":group.pending_deletion,"permission_integer":group.access_level})
}
