//! GitLab CE profiles/notifications/show and the group_settings and project_settings partials.
use super::{Account, NOTIFICATIONS};
use crate::{
    App,
    access::{WebResult, internal},
    v4::notification_settings,
    web::{escape, pagination, stock_settings},
};
use axum::{
    http::{HeaderMap, header},
    response::{IntoResponse, Response},
};

pub(super) const ADDRESS_SCRIPT: &str = "/assets/forge-stock-notification-address.js";

const ASSETS: &str = concat!(
    r#"<script defer src="/assets/webpack/57725.b4fdeb5e.chunk.js"></script>"#,
    r#"<script defer src="/assets/webpack/pages.profiles.e1df13f7.chunk.js"></script>"#,
    r#"<script defer src="/assets/forge-stock-notification-address.js"></script>"#,
);

pub(super) async fn address_script() -> impl IntoResponse {
    (
        [(header::CONTENT_TYPE, "text/javascript; charset=utf-8")],
        include_str!("../../web/settings/stock_notification_address.js"),
    )
}

pub(super) async fn render(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    account: Option<&Account>,
    page: u32,
    notice: &str,
) -> WebResult<Response> {
    let level = notification_settings::account_level(app, actor).await?;
    // Address fields are browser-only, as are updates to notification preferences.
    let address = account.map_or_else(String::new, |account| {
        format!(
            include_str!("../../web/settings/notification_address.html"),
            emails = email_list(account),
            primary = escape(account.primary_email.as_deref().unwrap_or_default()),
            notification_email = escape(account.notification_email.as_deref().unwrap_or_default()),
        )
    });
    let scoped = if let Some(account) = account {
        scoped_sections(app, actor, account, page, &level).await?
    } else {
        String::new()
    };
    let content = format!(
        include_str!("../../web/settings/stock_notifications.html"),
        address = address,
        levels = dropdown(&level, ""),
        checked = if account.is_some_and(|user| user.notified_of_own_activity) {
            "checked"
        } else {
            ""
        },
        scoped = scoped,
    );
    stock_settings::render(
        app,
        headers,
        actor,
        stock_settings::NOTIFICATIONS,
        stock_settings::Body {
            assets: ASSETS,
            notice,
            ..stock_settings::Body::html(&content)
        },
    )
    .await
}

fn email_list(account: &Account) -> String {
    escape(&serde_json::json!(&account.verified_emails).to_string())
}

fn dropdown(level: &str, scope: &str) -> String {
    let choices = notification_settings::dropdown_items(!scope.is_empty());
    let level = escape(level);
    format!(
        r#"<div class="js-vue-notification-dropdown" data-dropdown-items="{choices}"
  data-notification-level="{level}" data-help-page-path="/help/user/profile/notifications.md" data-show-label="true" {scope}></div>"#
    )
}

#[derive(sqlx::FromRow)]
struct ScopedNotification {
    id: i64,
    name: String,
    path: String,
    namespace: Option<String>,
    level: String,
    notification_email: Option<String>,
}

fn row(setting: &ScopedNotification, account: &Account, global: &str) -> String {
    let id = setting.id;
    let name = escape(&setting.name);
    let path = escape(&setting.path);
    let (scope, link, email) = if let Some(namespace) = &setting.namespace {
        let namespace = escape(namespace);
        (
            format!(
                r#"data-project-id="{id}" data-container-class="gl-mr-3" data-disabled="false""#
            ),
            format!(
                r#"<a title="{name}" class="gl-link" href="/{path}"><span class="namespace-name">{namespace} / </span><span class="project-name">{name}</span></a>"#
            ),
            String::new(),
        )
    } else {
        let value = escape(setting.notification_email.as_deref().unwrap_or_default());
        let emails = email_list(account);
        let email = format!(
            r#"<form class="update-notifications gl-flex" method="post" action="/-/profile/groups/{path}/notifications"
  data-notification-address="notification_setting[notification_email]">
  <input type="hidden" name="_method" value="put">
  <div class="js-notification-email-listbox-input" data-name="notification_setting[notification_email]"
    data-emails="{emails}" data-empty-value-text="Global notification email" data-value="{value}" data-placement="bottom-end"></div>
</form>"#
        );
        (
            format!(r#"data-group-id="{id}" data-disabled="false""#),
            format!(r#"<a href="/groups/{path}">{name}</a>"#),
            email,
        )
    };
    let level = if setting.level == "global" {
        global
    } else {
        setting.level.as_str()
    };
    let icon = match level {
        "disabled" => "notifications-off",
        "watch" => "eye",
        "mention" => "at",
        "global" => "earth",
        _ => "notifications",
    };
    let levels = dropdown(&setting.level, &scope);
    format!(
        include_str!("../../web/settings/notification_row.html"),
        sprite = stock_settings::SPRITE,
        icon = icon,
        link = link,
        levels = levels,
        email = email
    )
}

fn section(kind: &str, title: &str, count: usize, rows: String, links: &str) -> String {
    let projects = kind == "project";
    let body = if count == 0 {
        format!(r#"<div class="gl-text-subtle">You do not belong to any {kind}s yet.</div>"#)
    } else {
        format!(r#"<ul class="content-list">{rows}</ul>"#)
    };
    let pagination = if !projects && count > 0 {
        format!(
            r#"<div class="crud-pagination gl-flex gl-justify-center gl-p-3" data-testid="crud-pagination">{links}</div>"#
        )
    } else {
        String::new()
    };
    format!(
        include_str!("../../web/settings/notification_section.html"),
        kind = kind,
        title = title,
        count = count,
        sprite = stock_settings::SPRITE,
        classes = if projects { "gl-mt-5 " } else { "" },
        description = if projects {
            r#"<p class="gl-text-sm gl-text-subtle gl-leading-normal !gl-mb-0" data-testid="crud-description">To specify the notification level per project of a group you belong to, visit the project page and change the notification level there.</p>"#
        } else {
            ""
        },
        body = body,
        pagination = pagination
    )
}

async fn scoped_sections(
    app: &App,
    actor: &str,
    account: &Account,
    page: u32,
    global: &str,
) -> WebResult<String> {
    const PER_PAGE: u32 = 20;
    let count: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM namespace_membership m JOIN namespaces n ON n.id=m.namespace_id
         WHERE m.actor=$1 AND n.kind='group'",
    )
    .bind(actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    let total_pages = u32::try_from(count).unwrap_or(u32::MAX).div_ceil(PER_PAGE);
    let current = page.clamp(1, total_pages.max(1));
    let groups: Vec<ScopedNotification> = sqlx::query_as(
        "SELECT n.id,n.name,n.full_path AS path,NULL::text AS namespace,coalesce(s.level,'global') AS level,s.notification_email
         FROM namespace_membership m JOIN namespaces n ON n.id=m.namespace_id
         LEFT JOIN account_scoped_notification_settings s ON s.username=m.actor AND s.namespace_id=n.id
         WHERE m.actor=$1 AND n.kind='group' ORDER BY lower(n.name),n.full_path LIMIT $2 OFFSET $3",
    ).bind(actor).bind(i64::from(PER_PAGE)).bind(i64::from(current-1)*i64::from(PER_PAGE))
     .fetch_all(&app.db).await.map_err(internal)?;
    let projects: Vec<ScopedNotification> = sqlx::query_as(
        "SELECT p.api_id AS id,p.display_name AS name,p.owner||'/'||p.name AS path,
           coalesce(s.level,'global') AS level,s.notification_email,
           (SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality)
            FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
            JOIN namespaces ancestor ON ancestor.id=k.id) AS namespace
         FROM forge_visible_projects($1) p
         JOIN namespaces n ON n.id=p.namespace_id
         LEFT JOIN account_scoped_notification_settings s ON s.username=$1 AND s.project_id=p.id
         WHERE p.direct_level IS NOT NULL OR s.project_id IS NOT NULL
         ORDER BY lower(p.display_name),p.api_id",
    )
    .bind(actor)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let links = pagination::render(current, total_pages, |n| {
        format!("{NOTIFICATIONS}?page={n}")
    });
    let rows = |settings: &[ScopedNotification]| {
        settings
            .iter()
            .map(|setting| row(setting, account, global))
            .collect::<String>()
    };
    Ok(
        section("group", "Groups", count as usize, rows(&groups), &links)
            + &section("project", "Projects", projects.len(), rows(&projects), ""),
    )
}
