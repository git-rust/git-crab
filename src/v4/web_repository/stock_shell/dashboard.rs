//! Rails mount data for the CE dashboard, Explore and shared application layout.
use super::{Page, create_groups, document, item, navigation, render};
use crate::{
    App,
    access::{WebResult, internal},
    stock_ce_assets::scripts,
    v4::{VISIBLE_PROJECTS, find_from, groups, personal, viewer},
    web::{Content, escape},
};
use axum::{
    http::{HeaderMap, Uri},
    response::Response,
};
use serde_json::{Value, json};

const STYLES: &str = include_str!("../../../../web/ce_styles.html");
const PROJECTS: &str = concat!(
    r#"<link rel="stylesheet" href="/assets/page_bundles/dashboard_projects-f227daa82303faa1066949405020529290d8c3d61d99cc400ffc0664482930e9.css">"#,
    include_str!("../../../../web/profile/projects_styles.html")
);

#[derive(Default, sqlx::FromRow)]
struct Account {
    id: i64,
    name: String,
    avatar: bool,
    appearance: Option<Value>,
    instance_admin: bool,
    can_create_project: bool,
    can_create_group: bool,
}

fn list(path: &str, uri: &Uri) -> Option<(&'static str, &'static str)> {
    match path {
        "/" if !url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
            .any(|(key, _)| matches!(key.as_ref(), "view" | "profile" | "group" | "namespace")) =>
        {
            Some(("projects", "pages.dashboard.projects"))
        }
        "/dashboard" | "/dashboard/projects" => Some(("projects", "pages.dashboard.projects")),
        "/dashboard/groups" => Some(("groups", "pages.dashboard.groups.index")),
        "/explore/projects" => Some(("projects", "pages.explore.projects")),
        "/explore/groups" => Some(("groups", "pages.explore.groups")),
        p if p.starts_with("/dashboard/projects/") => {
            Some(("projects", "pages.dashboard.projects"))
        }
        p if p.starts_with("/dashboard/groups/") => {
            Some(("groups", "pages.dashboard.groups.index"))
        }
        p if p.starts_with("/explore/projects/") => Some(("projects", "pages.explore.projects")),
        p if p.starts_with("/explore/groups/") => Some(("groups", "pages.explore.groups")),
        _ => None,
    }
}

// GitLab CE dashboard/projects/_zero_authorized_projects and Onboarding::ActionCardComponent.
fn welcome(account: &Account, ru: bool) -> String {
    use std::fmt::Write as _;
    let text = |en, rus| if ru { rus } else { en };
    let brand = crate::web::brand::current().name_html();
    let name = escape(account.name.split_whitespace().next().unwrap_or_default());
    let title = text("Welcome to", "Добро пожаловать в");
    let mut body = format!(
        r#"<div class="dashboard-projects gl-mx-auto">
<h1 class="page-title gl-text-size-h-display gl-text-center gl-mt-11" data-testid="welcome-title-content">{title} {brand}, {name}!</h1>
<div class="welcome-grid">"#
    );
    for (enabled, url, icon, title, description) in [
        (
            account.can_create_project,
            "/projects/new",
            "project",
            text("Create a project", "Создать проект"),
            text(
                "Projects are where you store your code, access issues, wiki, and other features.",
                "В проектах хранятся код, задачи и вики.",
            ),
        ),
        (
            true,
            "/explore/projects",
            "earth",
            text("Explore public projects", "Обзор публичных проектов"),
            text(
                "Public projects are an easy way to allow everyone to have read-only access.",
                "Публичные проекты открыты для чтения всем пользователям.",
            ),
        ),
        (
            account.can_create_group,
            "/groups/new",
            "group",
            text("Create a group", "Создать группу"),
            text(
                "Groups are the best way to manage projects and members.",
                "Используйте группы для управления проектами и участниками.",
            ),
        ),
        (
            true,
            "/help",
            "question-o",
            text("Help", "Справка"),
            text("Read the documentation.", "Открыть документацию."),
        ),
    ] {
        if enabled {
            let test = if url == "/projects/new" {
                r#" data-testid="new-project-button""#
            } else {
                ""
            };
            write!(body,r#"<div class="action-card"><a class="gl-link action-card-title" href="{url}"{test}>{}{title}{}</a>
<p class="action-card-text">{description}</p></div>"#,super::super::stock_overview::sprite(icon,""),
                super::super::stock_overview::sprite("arrow-right","action-card-arrow")).unwrap();
        }
    }
    body.push_str("</div></div>");
    body
}

fn list_body(section: &str, explore: bool, account: &Account, ru: bool) -> String {
    let projects = section == "projects";
    let create = if projects {
        account.can_create_project
    } else {
        account.can_create_group
    };
    if !explore {
        let mut data = json!({"initial_sort":"created_desc","base_path":"/"});
        if projects {
            data["programming_languages"] = json!([]);
            data["can_create_project"] = json!(create);
        } else {
            data["can_create_group"] = json!(create);
            data["base_path"] = json!("/dashboard/groups");
            data["endpoint"] = json!("/dashboard/groups.json");
        }
        return format!(
            r#"<div id="js-your-work-{section}-app" data-app-data="{}"></div>"#,
            escape(&data.to_string())
        );
    }
    let text = |en, rus| if ru { rus } else { en };
    let (heading, button, attributes) = if projects {
        (
            text("Explore projects", "Обзор проектов"),
            text("New project", "Новый проект"),
            r#"data-initial-sort="created_desc" data-programming-languages="[]""#,
        )
    } else {
        (
            text("Explore groups", "Обзор групп"),
            text("New group", "Новая группа"),
            r#"data-initial-sort="id_desc" data-endpoint="/explore/groups.json""#,
        )
    };
    let actions = if create {
        format!(r#"<a class="gl-button btn btn-confirm" href="/{section}/new">{button}</a>"#)
    } else {
        String::new()
    };
    let description = if projects {
        ""
    } else {
        text(
            "<p>Below you will find all the groups that are public or internal. Contribute by requesting to join a group.</p>",
            "<p>Здесь собраны публичные и внутренние группы. Чтобы участвовать в работе группы, запросите доступ.</p>",
        )
    };
    format!(
        r#"<div class="page-title-holder gl-flex gl-items-center" data-testid="explore-{section}-title">
<div><h1 class="page-title gl-text-size-h-display">{heading}</h1>{description}</div>
<div class="page-title-controls">{actions}</div></div>
<div id="js-explore-{section}" data-base-path="/explore/{section}" {attributes}></div>"#
    )
}

pub(crate) async fn application(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    content: Content,
) -> WebResult<Response> {
    application_with_profile(app, headers, uri, content, None).await
}

pub(in crate::v4) async fn application_with_profile(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    mut content: Content,
    profile: Option<crate::v4::profiles::Navigation>,
) -> WebResult<Response> {
    let actor = if content.guest {
        String::new()
    } else {
        viewer(app, headers).await?
    };
    let path = uri.path();
    let lang = content.lang;
    let ru = lang == "ru";
    let text = |en, rus| if ru { rus } else { en };
    let root = path
        .trim_start_matches('/')
        .split("/-/")
        .next()
        .unwrap_or_default();
    let first = root.split('/').next().unwrap_or_default();
    let mut query = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes());
    if path == "/"
        && let Some((_, id)) = query.clone().find(|(key, _)| key == "profile")
    {
        return crate::v4::profiles::redirect(app, &actor, &id).await;
    }
    if path == "/"
        && let Some((_, key)) = query.clone().find(|(k, _)| k == "group")
    {
        return crate::v4::dashboard::legacy_group(app, &actor, &key).await;
    }
    if root.contains('/')
        && !matches!(
            first,
            "dashboard"
                | "explore"
                | "groups"
                | "projects"
                | "users"
                | "help"
                | "-"
                | "admin"
                | "oauth"
        )
    {
        let full_path = percent_encoding::percent_decode_str(root).decode_utf8_lossy();
        let project = find_from(app, &actor, &full_path, VISIBLE_PROJECTS).await?;
        let view = query.find(|(k, _)| k == "view").map(|(_, v)| v);
        let section = path
            .split_once("/-/")
            .and_then(|(_, tail)| tail.split('/').next())
            .or(view.as_deref());
        let active = match section {
            Some("wikis") => "project_wiki",
            Some("merge_requests" | "reviews") => "project_merge_request_list",
            Some("work_items" | "issues") => "project_issue_list",
            Some("settings") if path.contains("/-/settings/repository") => "repository",
            Some("settings") => "general",
            Some("new" | "edit" | "blob" | "tree" | "blame") => "files",
            Some("commit") => "commits",
            Some(key) => key,
            None => "project_overview",
        };
        return render(
            app,
            &project,
            &actor,
            Page {
                lang,
                active,
                body: &content.body,
                assets: &content.assets,
                id: "projects",
                type_id: "",
                title: if content.title.is_empty() {
                    &project.display_name
                } else {
                    &content.title
                },
                reference: None,
                globals: None,
            },
        )
        .await;
    }
    let account: Account = if actor.is_empty() {
        Account::default()
    } else {
        sqlx::query_as("SELECT a.api_id AS id,coalesce(a.display_name,a.username) AS name,a.instance_admin,
            a.profile_details->'appearance' AS appearance,
            EXISTS(SELECT FROM account_avatars WHERE username=$1) AS avatar,
            forge_personal_project_allowed(a.username) AS can_create_project,
            a.instance_admin OR (a.can_create_group AND s.top_level_group_creation_enabled) AS can_create_group
            FROM accounts a CROSS JOIN instance_settings s WHERE a.username=$1")
        .bind(&actor).fetch_one(&app.db).await.map_err(internal)?
    };
    let explore = first == "explore";
    let section = list(path, uri);
    let active = section.map(|(key, _)| key).unwrap_or_else(|| match root {
        "projects/new" => "projects",
        "search" => "search",
        "explore/snippets" => "snippets",
        _ if path.starts_with("/-/snippets/") => "snippets",
        "dashboard/merge_requests/"
        | "dashboard/merge_requests/merged"
        | "dashboard/merge_requests/search" => "merge_requests",
        "groups/new" => "groups",
        _ => root.strip_prefix("dashboard/").unwrap_or("home"),
    });
    if path == "/"
        && query
            .clone()
            .any(|(key, value)| key == "view" && value == "assigned-issues")
    {
        let mut destination = app.origin.join("dashboard/work_items").map_err(internal)?;
        destination
            .query_pairs_mut()
            .append_pair("assignee_username[]", &actor);
        return Ok(axum::response::IntoResponse::into_response(
            axum::response::Redirect::temporary(destination.as_str()),
        ));
    }
    if path == "/"
        && let Some(route) =
            query
                .clone()
                .find_map(|(key, value)| match (key.as_ref(), value.as_ref()) {
                    ("view", "keys") => Some("-/user_settings/ssh_keys"),
                    ("view", "todos") => Some("dashboard/todos"),
                    ("view", "assigned-merge-requests") => Some("dashboard/merge_requests"),
                    _ => None,
                })
    {
        let mut destination = app.origin.join(route).map_err(internal)?;
        destination
            .query_pairs_mut()
            .extend_pairs(query.filter(|(key, _)| key != "view"));
        return Ok(axum::response::IntoResponse::into_response(
            axum::response::Redirect::temporary(destination.as_str()),
        ));
    }
    let mut menu = Vec::new();
    let base = if explore { "/explore" } else { "/dashboard" };
    for (key, id, title, icon, count) in [
        ("home", "homepage_menu", text("Home", "Главная"), "home", ""),
        (
            "projects",
            "projects_menu",
            text("Projects", "Проекты"),
            "project",
            "",
        ),
        (
            "groups",
            "groups_menu",
            text("Groups", "Группы"),
            "group",
            "",
        ),
        (
            "work_items",
            "issues_menu",
            text("Work items", "Рабочие элементы"),
            "work-items",
            "assigned_issues",
        ),
        (
            "merge_requests",
            "merge_requests_menu",
            text("Merge requests", "Запросы на слияние"),
            "merge-request",
            "total_merge_requests",
        ),
        (
            "milestones",
            "milestones_menu",
            text("Milestones", "Этапы"),
            "milestone",
            "",
        ),
        (
            "todos",
            "todos_menu",
            text("To-Do List", "Список дел"),
            "todo-done",
            "todos",
        ),
        (
            "snippets",
            "snippets_menu",
            text("Snippets", "Сниппеты"),
            "snippet",
            "",
        ),
        (
            "activity",
            "activity_menu",
            text("Activity", "Активность"),
            "history",
            "",
        ),
    ] {
        if explore && !matches!(key, "groups" | "projects" | "snippets") {
            continue;
        }
        let mut row = json!({"id":id,"title":title,"link":format!("{base}/{key}"),"icon":icon,"is_active":key==active,"items":[]});
        if !count.is_empty() {
            row["pill_count_field"] = json!(count);
        }
        menu.push(row);
    }
    let mut panel = if explore { "explore" } else { "your_work" };
    let mut heading = if explore {
        text("Explore", "Обзор")
    } else {
        text("Your work", "Ваша работа")
    };
    let mut breadcrumbs = vec![json!({"text":heading,"href":base,"avatarPath":null})];
    let mut group_context = None;
    if let Some(group) = root.strip_prefix("groups/").filter(|p| *p != "new") {
        let group = percent_encoding::percent_decode_str(group).decode_utf8_lossy();
        let ns = groups::web_group(&app.db, &actor, &group).await?;
        panel = "group";
        heading = text("Group", "Группа");
        let url = format!("/groups/{}", ns.full_path);
        let section = path
            .split_once("/-/")
            .and_then(|(_, tail)| tail.split('/').next())
            .unwrap_or("");
        let current = match section {
            "" | "shared" | "shared_groups" | "inactive" => "group_overview",
            "group_members" => "members",
            "work_items" | "issues" => "group_issue_list",
            "boards" => "issue_boards",
            "merge_requests" => "group_merge_request_list",
            "edit" => "general",
            section => section,
        };
        let mut overview = item("group_overview", &ns.name, &url, current);
        overview["entity_id"] = json!(ns.id);
        menu = vec![overview];
        let link = |id, title, suffix| item(id, title, &format!("{url}/-/{suffix}"), current);
        menu.push(super::group(
            "manage_menu",
            text("Manage", "Управление"),
            "users",
            vec![
                link("members", text("Members", "Участники"), "group_members"),
                link("labels", text("Labels", "Метки"), "labels"),
            ],
        ));
        let mut issues = link(
            "group_issue_list",
            text("Work items", "Рабочие элементы"),
            "work_items",
        );
        issues["pill_count_field"] = json!("openWorkItemsCount");
        menu.push(super::group(
            "plan_menu",
            text("Plan", "План"),
            "planning",
            vec![
                issues,
                link("issue_boards", text("Issue board", "Доска задач"), "boards"),
                link("milestones", text("Milestones", "Этапы"), "milestones"),
            ],
        ));
        let mut reviews = link(
            "group_merge_request_list",
            text("Merge requests", "Запросы на слияние"),
            "merge_requests",
        );
        reviews["pill_count_field"] = json!("openMergeRequestsCount");
        menu.push(super::group(
            "code_menu",
            text("Code", "Код"),
            "code",
            vec![reviews],
        ));
        if ns.access_level >= 50 {
            menu.push(super::group(
                "settings_menu",
                text("Settings", "Настройки"),
                "settings",
                vec![link("general", text("General", "Общие"), "edit")],
            ));
        }
        breadcrumbs = vec![json!({"text":ns.full_name,"href":url,"avatarPath":null})];
        group_context = Some(ns);
    } else if let Some(row) = menu.iter().find(|row| row["is_active"] == true) {
        breadcrumbs.push(json!({"text":row["title"],"href":row["link"],"avatarPath":null}));
    }
    let mut sidebar = json!({"logo_url":crate::web::brand::current().logo_url(),"panel_type":panel,
        "current_context_header":heading,"current_menu_items":menu,"current_context":{},
        "is_logged_in":!actor.is_empty(),"create_new_menu_groups":[],"search":{"search_context":{}}});
    if let Some(ns) = group_context {
        sidebar["pinned_items"] =
            json!(crate::navigation::read_current_pins(app, &actor, "group").await?);
        sidebar["work_items"] = json!({"full_path":ns.full_path});
        sidebar["search"]["search_context"]["group"] = json!({
            "id":ns.id, "name":ns.name, "full_name":ns.full_name
        });
        sidebar["current_context"] = json!({"namespace":"groups","item":{
            "id":ns.id,"name":ns.name,"namespace":ns.full_name,"fullPath":ns.full_path,
            "webUrl":format!("/groups/{}",ns.full_path),"avatarUrl":null,
        }});
    }
    let mut user = Value::Null;
    if !actor.is_empty() {
        let avatar = (account.avatar || path == "/dashboard/home")
            .then(|| format!("/api/v4/users/{}/avatar", account.id));
        user = json!({"id":account.id,"name":account.name,"username":actor,"avatar_url":avatar,"appearance":account.appearance});
        sidebar["name"] = json!(account.name);
        sidebar["username"] = json!(actor);
        sidebar["avatar_url"] = json!(avatar);
        sidebar["status"] = crate::v4::user_status::sidebar(app, &actor).await?;
        sidebar["admin_mode"] = json!({"user_is_admin":account.instance_admin});
        sidebar["user_counts"] = personal::navigation_counts(app, &actor).await?;
        sidebar["create_new_menu_groups"] = create_groups(
            account.can_create_project,
            account.can_create_group,
            lang,
            vec![],
        );
    }
    let mut entries = vec!["super_sidebar", "main"];
    let mut id = String::from("dashboard");
    if panel == "group"
        && matches!(
            path.split_once("/-/").map(|(_, section)| section),
            None | Some("shared" | "shared_groups" | "inactive")
        )
    {
        entries.push("pages.groups.show");
        id = "groups:show".into();
    }
    if panel == "group" && path.ends_with("/-/merge_requests") {
        entries.push("pages.groups.merge_requests");
        id = "groups:merge_requests".into();
        breadcrumbs.push(
            json!({"text":text("Merge requests","Запросы на слияние"),"href":path,"avatarPath":null}),
        );
    }
    if panel == "group" && path.ends_with("/-/work_items") {
        entries.push("pages.groups.work_items");
        id = "groups:work_items:index".into();
        breadcrumbs.push(
            json!({"text":text("Work items","Рабочие элементы"),"href":path,"avatarPath":null}),
        );
    }
    if panel == "group"
        && let Some((_, section)) = path.rsplit_once("/-/")
        && (section == "boards" || section.starts_with("boards/"))
    {
        entries.push("pages.groups.boards");
        id = (if section == "boards" {
            "groups:boards:index"
        } else {
            "groups:boards:show"
        })
        .to_owned();
        breadcrumbs
            .push(json!({"text":text("Issue Boards","Доски задач"),"href":path,"avatarPath":null}));
    }
    if panel == "group"
        && let Some((_, section)) = path.rsplit_once("/-/")
    {
        let parts = section.split('/').collect::<Vec<_>>();
        let page_entry = match parts.as_slice() {
            ["edit"] => Some(("edit", "pages.groups.edit")),
            ["group_members"] => Some(("group_members:index", "pages.groups.group_members")),
            ["labels"] => Some(("labels:index", "pages.groups.labels.index")),
            ["labels", "new"] => Some(("labels:new", "pages.groups.labels.new")),
            ["labels", _, "edit"] => Some(("labels:edit", "pages.groups.labels.edit")),
            ["milestones"] => Some(("milestones:index", "pages.groups.milestones.index")),
            ["milestones", "new"] => Some(("milestones:new", "pages.groups.milestones.new")),
            ["milestones", _] => Some(("milestones:show", "pages.groups.milestones.show")),
            ["milestones", _, "edit"] => Some(("milestones:edit", "pages.groups.milestones.edit")),
            _ => None,
        };
        if let Some((page, entry)) = page_entry {
            entries.push(entry);
            id = format!("groups:{page}");
            breadcrumbs.push(json!({"text": &content.title,"href":path,"avatarPath":null}));
        }
    }
    if path == "/dashboard/snippets" || path == "/explore/snippets" {
        id = format!("{first}:snippets:index");
    } else if let Some(section) = path.strip_prefix("/-/snippets/") {
        let (action, entry) = match section {
            "new" => ("new", "pages.snippets.new"),
            _ if section.ends_with("/edit") => ("edit", "pages.snippets.edit"),
            _ => ("show", "pages.snippets.show"),
        };
        entries.push(entry);
        id = format!("snippets:{action}");
        breadcrumbs.push(json!({"text": &content.title,"href":path,"avatarPath":null}));
    } else if path == "/dashboard/home" {
        entries.push("pages.dashboard.home");
        id = "dashboard:home".into();
        content.assets = r#"<link rel="stylesheet" href="/assets/page_bundles/personal_homepage-da4ba269444310d2d8cf0b316f40e353acf96c8cc12e136352cafa8b09c81154.css">"#.into();
        let dismissed: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM user_callout_dismissals
             WHERE username=$1 AND feature_name='use_gitlab_locally_homepage_widget')",
        )
        .bind(&actor)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
        content.body = include_str!("../../../../web/dashboard/home.html")
            .replace("@LOCAL_SETUP@", if dismissed { "false" } else { "true" });
    } else if path == "/dashboard/activity" {
        entries.push("pages.dashboard.activity");
        id = "dashboard:activity".into();
        content.assets.clear();
        content.body = crate::v4::dashboard::activity::page(headers, uri, lang);
    } else if path == "/dashboard/work_items" {
        entries.push("pages.dashboard.work_items");
        id = "dashboard:work_items".into();
        content.assets.clear();
        content.body = include_str!("../../../../web/dashboard/work_items.html").to_owned();
    } else if active == "merge_requests" && first == "dashboard" {
        entries.push("pages.dashboard.merge_requests");
        id = "dashboard:merge_requests".into();
        content.assets = r#"<link rel="stylesheet" href="/assets/page_bundles/issuable_list-2011c09d156c199953618a4f91d5e4977cbe0e55950809e0520ff63f69a4a658.css">"#.into();
        content.body = personal::merge_requests_page(app, &actor).await?;
    } else if path == "/dashboard/milestones" {
        entries.push("pages.dashboard.milestones.index");
        id = "dashboard:milestones:index".into();
        content.assets = crate::v4::planning_pages::MILESTONE.to_owned();
        content.body = crate::v4::planning_pages::dashboard(app, &actor, uri).await?;
    } else if path == "/dashboard/todos" {
        entries.push("pages.dashboard.todos.index");
        id = "dashboard:todos:index".into();
        content.assets = r#"<link rel="stylesheet" href="/assets/page_bundles/todos-36852e3b5cfc6d9691cfa92bb55e99828f7bed654a6df6ad5cb83ee35bff0b61.css">"#.to_owned();
        content.body = personal::todos_page(app, &actor, lang).await?;
    } else if matches!(path, "/projects/new" | "/groups/new") {
        let project = path == "/projects/new";
        let parent_key = if project { "namespace_id" } else { "parent_id" };
        let parent = query
            .find(|(key, _)| key == parent_key)
            .map(|(_, value)| value);
        let mut conn = app.db.acquire().await.map_err(internal)?;
        let personal = groups::lookup(&mut conn, &actor, &actor, false).await?;
        let parent = match parent {
            Some(value) if !value.is_empty() && value != personal.id.to_string() => {
                Some(groups::lookup(&mut conn, &actor, &value, true).await?)
            }
            _ => None,
        };
        drop(conn);
        let cancel = parent
            .as_ref()
            .map(|p| format!("/groups/{}", p.full_path))
            .unwrap_or_else(|| format!("/dashboard/{active}"));
        let (entry, title, template) = if project {
            let options = parent
                .as_ref()
                .map(|p| {
                    format!(
                        r#"data-namespace-id="{}" data-namespace-full-path="{}""#,
                        p.id,
                        escape(&p.full_path)
                    )
                })
                .unwrap_or_default();
            (
                "pages.projects.new",
                "New project",
                include_str!("../../../../web/dashboard/new_project.html")
                    .replace("@USERNAME@", &escape(&actor))
                    .replace("@USER_ID@", &personal.id.to_string())
                    .replace("@NAMESPACE@", &options),
            )
        } else {
            let mut template = include_str!("../../../../web/dashboard/new_group.html")
                .replace(
                    "@SUBGROUP@",
                    if parent.is_some() { "true" } else { "false" },
                )
                .replace(
                    "@PERSONALIZE@",
                    if parent.is_some() {
                        ""
                    } else {
                        include_str!("../../../../web/dashboard/group_personalize.html")
                    },
                );
            let title = if let Some(group) = parent {
                template = template
                    .replace("@PARENT_ID@", &group.id.to_string())
                    .replace("@PARENT_PATH@", &escape(&group.full_path))
                    .replace(
                        "@PARENT@",
                        &format!(
                            r#"data-parent-group-url="{}" data-parent-group-name="{}""#,
                            escape(&cancel),
                            escape(&group.name)
                        ),
                    );
                for (value, disallowed) in [
                    (20, group.visibility != "public"),
                    (10, group.visibility == "private"),
                ] {
                    if disallowed {
                        template = template.replace(
                            &format!(r#"id="group_visibility_level_{value}""#),
                            &format!(r#"id="group_visibility_level_{value}" disabled"#),
                        );
                    }
                }
                "Create subgroup"
            } else {
                template = template
                    .replace("@PARENT_ID@", "")
                    .replace("@PARENT_PATH@", "")
                    .replace("@PARENT@", "");
                "Create group"
            };
            (
                "pages.groups.new",
                title,
                template.replace("@SUBMIT@", title),
            )
        };
        entries.push(entry);
        content.body = template
            .replace("@ORIGIN@", &escape(app.origin.as_str()))
            .replace("@CANCEL@", &escape(&cancel));
        content.assets=r#"<link rel="stylesheet" href="/assets/page_bundles/new_namespace-8b52cb05512789a9c2c418a69302dcd124a864a6335a635a413e1468b09557db.css">"#.to_owned();
        if project {
            content.assets.push_str(PROJECTS);
        }
        id = format!("{active}:new");
        breadcrumbs.push(json!({"text":title,"href":path,"avatarPath":null}));
    } else if path.starts_with("/explore/projects/topics/") {
        id = "explore:projects:topic".into();
        content.assets = PROJECTS.to_owned();
        breadcrumbs.push(json!({"text":text("Topics", "Темы"),"href":null,"avatarPath":null}));
        breadcrumbs.push(json!({"text":content.title,"href":path,"avatarPath":null}));
    } else if let Some((section, entry)) = section {
        entries.push(entry);
        content.assets = if section == "projects" {
            PROJECTS.to_owned()
        } else {
            String::new()
        };
        content.body = if matches!(path, "/" | "/dashboard" | "/dashboard/projects")
            && uri.query().is_none()
            && !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM project_membership WHERE actor=$1)",
            )
            .bind(&actor)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?
        {
            welcome(&account, ru)
        } else {
            list_body(section, explore, &account, ru)
        };
        id = format!(
            "{}:{section}:index",
            if explore { "explore" } else { "dashboard" }
        );
    }
    if content.title.is_empty() {
        content.title = breadcrumbs
            .last()
            .and_then(|b| b["text"].as_str())
            .unwrap_or(heading)
            .to_owned();
    }
    let mut actions = String::new();
    if let Some(profile) = profile {
        entries.push("pages.users.show");
        id = "users:show".into();
        sidebar["panel_type"] = json!("user_profile");
        sidebar["current_context_header"] = json!(text("Profile", "Профиль"));
        sidebar["current_menu_items"] = json!(profile.menu);
        breadcrumbs = vec![
            json!({"text":text("User profile", "Профиль пользователя"), "href":profile.path,"avatarPath":null}),
        ];
        actions = profile.actions;
    }
    if let Some((page, entry)) = crate::v4::admin_accounts::browser::navigation(
        path,
        &content.title,
        &mut sidebar,
        &mut breadcrumbs,
    ) {
        entries.push(entry);
        id = page.to_owned();
    }
    if matches!(path, "/help" | "/help/" | "/help/instance_configuration") {
        breadcrumbs = vec![json!({"text":"Help","href":"/help","avatarPath":null})];
        if path == "/help/instance_configuration" {
            id = "help:instance_configuration".into();
            breadcrumbs.push(json!({"text":content.title,"href":path,"avatarPath":null}));
        } else {
            id = "help:index".into();
            entries.push("pages.help.index");
        }
    }
    if path == "/oauth/authorize" {
        id = "oauth:authorizations:new".into();
        breadcrumbs = vec![json!({"text": content.title, "href":path,"avatarPath":null})];
    }
    if crate::web::is_unsubscribe(path) {
        id = "sent_notifications:unsubscribe".into();
        // The URL contains a private unsubscribe token.
        breadcrumbs =
            vec![json!({"text":text("Unsubscribe", "Отписаться"),"href":null,"avatarPath":null})];
    }
    if path == "/search" {
        breadcrumbs = vec![json!({"text":"Search","href":path,"avatarPath":null})];
        id = "search:show".into();
        entries.push("pages.search.show");
    }
    let shell = navigation(&id, sidebar, json!({}), breadcrumbs, &actions, user);
    document(
        app,
        None,
        &actor,
        Page {
            lang,
            active,
            body: &content.body,
            assets: &content.assets,
            id: &id,
            type_id: "",
            title: &content.title,
            reference: None,
            globals: None,
        },
        shell,
        &format!("{STYLES}{}", scripts(&entries)),
    )
}
