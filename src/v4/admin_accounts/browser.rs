use super::{Actor, NewUser, Operation, UserUpdate, UserWriteError, actor, create, edit, instance};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::{redirect_to_login, same_origin},
    v4::bad_request,
    web::{Content, escape},
};
use axum::{
    Form, Router,
    extract::{OriginalUri, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, Utc};
use ring::hmac;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{collections::HashMap, fmt::Write as _, sync::LazyLock};

mod dashboard;
mod directory;
mod settings;
use directory::Search;
pub(in crate::v4) use directory::{Memberships, membership_counts};

const STATS: &str = "/admin/dashboard/stats";
const USERS: &str = "/admin/users";
const SETTINGS: &str = "/admin/application_settings/general";
static CSRF_KEY: LazyLock<hmac::Key> =
    LazyLock::new(|| hmac::Key::new(hmac::HMAC_SHA256, &rand::random::<[u8; 32]>()));

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/admin", get(page))
        .route(STATS, get(page))
        .route(USERS, get(page).post(submit))
        .route("/admin/users/new", get(page))
        .route(
            "/admin/users/{username}",
            get(page).post(submit).put(submit).patch(submit),
        )
        .route("/admin/users/{username}/edit", get(page))
        .route("/admin/users/{username}/block", post(submit).put(submit))
        .route("/admin/users/{username}/unblock", post(submit).put(submit))
        .route(SETTINGS, get(page).post(submit).put(submit).patch(submit))
}

#[derive(sqlx::FromRow)]
struct User {
    api_id: i64,
    username: String,
    name: String,
    email: Option<String>,
    blocked: bool,
    can_create_group: bool,
    projects_limit: i32,
    external: Option<bool>,
    instance_admin: bool,
    created_at: DateTime<Utc>,
    last_activity_on: Option<DateTime<Utc>>,
}

const USER_SELECT: &str = "SELECT api_id,username,coalesce(display_name,username) AS name,primary_email AS email,
    blocked,can_create_group,projects_limit,external,instance_admin,created_at,
    greatest((SELECT max(created_at) FROM browser_sessions s WHERE s.username=u.username),
             (SELECT max(viewed_at) FROM recently_viewed_items v WHERE v.username=u.username)) AS last_activity_on
    FROM accounts u WHERE NOT resource_bot";

async fn user(conn: &mut PgConnection, name: &str) -> WebResult<User> {
    sqlx::query_as(&format!("{USER_SELECT} AND username=$1"))
        .bind(name)
        .fetch_optional(conn)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn page(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(search): Query<Search>,
) -> WebResult<Response> {
    let (me, mut tx) = match actor(&app, &headers, Operation::BrowserAdmin).await {
        Err(WebError(StatusCode::UNAUTHORIZED, _)) => return Ok(redirect_to_login(&app, &uri)),
        other => other?,
    };
    let token = URL_SAFE_NO_PAD.encode(hmac::sign(&CSRF_KEY, &me.digest));
    let csrf = format!(r#"<input type="hidden" name="authenticity_token" value="{token}">"#);
    let (title, body) = match uri.path() {
        "/admin" => (
            "Dashboard".to_owned(),
            dashboard::index(&app, &mut tx, &me.name).await?,
        ),
        STATS => (
            "Users statistics".to_owned(),
            dashboard::users(&mut tx).await?,
        ),
        USERS => (
            "Users".to_owned(),
            directory::list(&mut tx, &me, search).await?,
        ),
        SETTINGS => (
            "General settings".to_owned(),
            settings::general(&instance::read(&mut tx).await?, &csrf),
        ),
        "/admin/users/new" => {
            let defaults = instance::read(&mut tx).await?;
            (
                "New user".to_owned(),
                form(
                    &csrf,
                    None,
                    defaults["default_projects_limit"]
                        .as_i64()
                        .unwrap_or_default() as i32,
                    defaults["can_create_group"] == true,
                ),
            )
        }
        path => {
            let (name, action) = resource(path)?;
            let account = user(&mut tx, name).await?;
            if action == "edit" {
                (
                    "Edit user".to_owned(),
                    form(
                        &csrf,
                        Some(&account),
                        account.projects_limit,
                        account.can_create_group,
                    ),
                )
            } else {
                (account.name.clone(), detail(&account, &me))
            }
        }
    };
    tx.commit().await.map_err(internal)?;
    let styles = match uri.path() {
        USERS => {
            r#"<link rel="stylesheet" href="/assets/page_bundles/search-a2867fce95655ca0e03ab25ee54cd353a3c577bd9a8a811ac65cceb841742bde.css">"#
        }
        SETTINGS => {
            r#"<link rel="stylesheet" href="/assets/page_bundles/settings-0a85475764aef5d8a80b73119c49c8580f964282e87b0e6ba3802792c53f78e9.css">"#
        }
        _ => "",
    };
    let assets = format!(
        r#"<meta name="csrf-param" content="authenticity_token"><meta name="csrf-token" content="{token}">{styles}"#
    );
    Ok(axum::Extension(Content {
        title,
        body,
        assets,
        guest: false,
        lang: crate::sessions::page_locale(&headers),
    })
    .into_response())
}

pub(in crate::v4) fn navigation(
    path: &str,
    title: &str,
    sidebar: &mut Value,
    breadcrumbs: &mut Vec<Value>,
) -> Option<(&'static str, &'static str)> {
    let (id, entry, active) = match path {
        "/admin" => (
            "admin:dashboard:index",
            "pages.admin.dashboard",
            "dashboard",
        ),
        STATS => (
            "admin:dashboard:stats",
            "pages.admin.dashboard",
            "dashboard",
        ),
        USERS => ("admin:users:index", "pages.admin.users", "users"),
        "/admin/users/new" => ("admin:users:new", "pages.admin.users.new", "users"),
        p if p.starts_with("/admin/users/") && p.ends_with("/edit") => {
            ("admin:users:edit", "pages.admin.users.edit", "users")
        }
        p if p.starts_with("/admin/users/") => ("admin:users:show", "pages.admin.users", "users"),
        SETTINGS => (
            "admin:application_settings:general",
            "pages.admin.application_settings.general",
            "settings",
        ),
        "/admin/hooks" => ("admin:hooks:index", "pages.admin.hooks", "hooks"),
        p if p.starts_with("/admin/hooks/") && p.ends_with("/edit") => {
            ("admin:hooks:edit", "pages.admin.hooks", "hooks")
        }
        p if p.starts_with("/admin/hooks/") => {
            ("admin:hook_logs:show", "pages.admin.hooks", "hooks")
        }
        _ => return None,
    };
    sidebar["panel_type"] = json!("admin");
    sidebar["current_context_header"] = json!("Admin area");
    sidebar["current_menu_items"] = json!([
        {"id":"admin_overview_menu","title":"Instance overview","icon":"overview","link":"/admin","is_active":active=="dashboard","items":[]},
        {"id":"access_menu","title":"Access","icon":"shield","is_active":active=="users","items":[
            {"id":"users","title":"Users","link":USERS,"is_active":active=="users"}
        ]},
        {"id":"system_hooks_menu","title":"System hooks","icon":"hook","link":"/admin/hooks","is_active":active=="hooks","items":[]},
        {"id":"admin_settings_menu","title":"Settings","icon":"settings","is_active":active=="settings","items":[
            {"id":"general","title":"General","link":SETTINGS,"is_active":active=="settings"}
        ]}
    ]);
    *breadcrumbs = vec![json!({"text":"Admin area","href":"/admin","avatarPath":null})];
    if active == "users" && path != USERS {
        breadcrumbs.push(json!({"text":"Users","href":USERS,"avatarPath":null}));
    }
    breadcrumbs.push(json!({"text":title,"href":path,"avatarPath":null}));
    Some((id, entry))
}

fn resource(path: &str) -> WebResult<(&str, &str)> {
    let tail = path.strip_prefix("/admin/users/").ok_or_else(missing)?;
    Ok(tail.split_once('/').unwrap_or((tail, "")))
}

fn form(csrf: &str, account: Option<&User>, limit: i32, groups: bool) -> String {
    let (title, form_class, form_id, path, method, button, new_fields) = match account {
        None => (
            "New user",
            "user_new",
            "new_user".to_string(),
            USERS.to_owned(),
            "post",
            "Create user",
            include_str!("../../../web/admin/user_new_fields.html"),
        ),
        Some(user) => (
            "Edit user",
            "user_edit",
            format!("edit_user_{}", user.api_id),
            format!("{USERS}/{}", escape(&user.username)),
            "patch",
            "Save changes",
            "</div>",
        ),
    };
    let checked = |value| if value { "checked" } else { "" };
    format!(
        include_str!("../../../web/admin/user_form.html"),
        title = title,
        form_class = form_class,
        form_id = form_id,
        path = path,
        method = method,
        csrf = csrf,
        name = account.map(|u| escape(&u.name)).unwrap_or_default(),
        new_fields = new_fields,
        limit = limit,
        group_checked = checked(groups),
        external_checked = checked(account.is_some_and(|u| u.external == Some(true))),
        button = button
    )
}

fn detail(user: &User, me: &Actor) -> String {
    let field = |key: &str, value: &str| {
        format!(
            r#"<li class="!gl-grid @md/panel:gl-grid-cols-3 gl-gap-x-3">
<span class="gl-text-subtle">{key}:</span><div class="gl-col-span-2"><strong>{}</strong></div></li>"#,
            escape(value)
        )
    };
    let state = if user.blocked { "Blocked" } else { "Active" };
    let role = if user.instance_admin {
        "Administrator"
    } else {
        "Regular"
    };
    let summary =
        field("Username", &user.username) + &field("State", state) + &field("User type", role);
    let details = field("User ID", &user.api_id.to_string())
        + &field("Email", user.email.as_deref().unwrap_or_default())
        + &field(
            "Created on",
            &user.created_at.format("%B %-d, %Y").to_string(),
        )
        + &field("Projects limit", &user.projects_limit.to_string());
    let props = user.props(me);
    let mut badges = String::new();
    if let Some(items) = props["badges"].as_array() {
        for badge in items {
            write!(
                badges,
                r#"<span class="gl-badge badge badge-pill badge-{}"><span class="gl-badge-content">{}</span></span>"#,
                badge["variant"].as_str().unwrap_or_default(),
                badge["text"].as_str().unwrap_or_default(),
            ).unwrap();
        }
    }
    format!(
        include_str!("../../../web/admin/show.html"),
        name = escape(&user.name),
        badges = badges,
        username = escape(&user.username),
        summary = summary,
        details = details,
        user = escape(&props.to_string()),
        paths = directory::paths(),
        actions_label = if user.blocked {
            "Unblock user"
        } else {
            "User administration"
        }
    )
}

fn fields<T: serde::de::DeserializeOwned>(
    data: &HashMap<String, String>,
    prefix: &str,
) -> WebResult<T> {
    let mut raw = url::form_urlencoded::Serializer::new(String::new());
    for (key, value) in data {
        if let Some(field) = key.strip_prefix(prefix).and_then(|s| s.strip_suffix(']')) {
            raw.append_pair(field, value);
        }
    }
    serde_qs::Config::new()
        .use_form_encoding(true)
        .max_depth(1)
        .deserialize_str(&raw.finish())
        .map_err(|_| bad_request("Invalid admin form"))
}

async fn submit(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Form(data): Form<HashMap<String, String>>,
) -> Result<Response, UserWriteError> {
    let (me, mut tx) = actor(&app, &headers, Operation::BrowserAdmin).await?;
    if !same_origin(&app, &headers)
        || !data
            .get("authenticity_token")
            .and_then(|value| URL_SAFE_NO_PAD.decode(value).ok())
            .is_some_and(|v| hmac::verify(&CSRF_KEY, &me.digest, &v).is_ok())
    {
        return Err(WebError(StatusCode::FORBIDDEN, "Invalid admin form token").into());
    }
    let destination = match uri.path() {
        SETTINGS => {
            instance::change(&mut tx, &me, fields(&data, "application_setting[")?).await?;
            tx.commit().await.map_err(internal)?;
            SETTINGS.to_owned()
        }
        USERS => {
            let mut input: NewUser = fields(&data, "user[")?;
            input.skip_confirmation = true;
            input.reset_password = true;
            input.password = None;
            let created = create(&app, &me, tx, input).await?;
            format!(
                "{USERS}/{}",
                created["username"].as_str().ok_or_else(missing)?
            )
        }
        path => {
            let (name, action) = resource(path)?;
            let account = user(&mut tx, name).await?;
            if action.is_empty() {
                let input: UserUpdate = fields(&data, "user[")?;
                if input.color_scheme_id.is_some() {
                    return Err(bad_request("Invalid admin form").into());
                }
                edit(&app, &me, &mut tx, account.api_id, input).await?;
            } else {
                instance::set_blocked(&mut tx, &me, account.api_id, action == "block").await?;
            }
            tx.commit().await.map_err(internal)?;
            format!("{USERS}/{name}")
        }
    };
    Ok((
        StatusCode::FOUND,
        [
            (header::LOCATION, destination),
            (header::CACHE_CONTROL, "no-store".to_string()),
        ],
    )
        .into_response())
}
