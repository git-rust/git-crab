//! GitLab CE admin/dashboard/index and admin/dashboard/stats.
use super::instance;
use crate::{
    App,
    access::{WebResult, internal},
    v4::{groups::VISIBLE_GROUPS, notifications},
    web::{escape, stock_settings::SPRITE},
};
use chrono::{DateTime, Utc};
use sqlx::PgConnection;
use std::{collections::HashMap, fmt::Write as _};

#[derive(sqlx::FromRow)]
struct Item {
    href: String,
    name: String,
    created_at: Option<DateTime<Utc>>,
}

fn items(rows: &[Item]) -> String {
    let mut list = String::new();
    for (index, row) in rows.iter().enumerate() {
        let time = row.created_at.map_or_else(String::new, |date| {
            format!(
                r#"<time class="js-timeago" title="{title}" datetime="{timestamp}" tabindex="0" aria-label="{title}" data-toggle="tooltip" data-placement="top" data-container="body">{date}</time>"#,
                timestamp = date.to_rfc3339(),
                title = date.format("%b %-d, %Y %-I:%M%P"),
                date = date.format("%b %-d, %Y")
            )
        });
        write!(
            list,
            include_str!("../../../../web/admin/dashboard_item.html"),
            border = if index + 1 == rows.len() {
                ""
            } else {
                " gl-border-b"
            },
            href = escape(&row.href),
            name = escape(&row.name),
            time = time
        )
        .unwrap();
    }
    list
}

fn features(app: &App, signup: bool) -> String {
    // Match CE's feature_entry. Offer a settings action only when the
    // feature can be configured through the GitCrab administration page.
    let configure = format!(
        include_str!("../../../../web/admin/dashboard_signup.html"),
        sprite = SPRITE
    );
    let enabled_icon = format!(
        r##"<svg class="s16 gl-text-success" data-testid="check-icon"><use href="{SPRITE}#check"></use></svg><span class="gl-pl-2 gl-text-subtle">Enabled</span>"##
    );
    let rows = [
        ("Sign up", signup, configure.as_str()),
        ("LDAP", false, ""),
        ("Gravatar", app.gravatar_enabled, ""),
        ("OmniAuth", false, ""),
        ("Reply by email", notifications::incoming_enabled(), ""),
        (
            "Container registry",
            app.registry_signer.is_some() && app.registry_public_url.is_some(),
            "",
        ),
        ("GitCrab Pages", app.pages.is_some(), ""),
        // GitCrab currently registers project runners only.
        ("Instance Runners", false, ""),
    ];
    let mut html = String::new();
    for (i, (name, enabled, action)) in rows.iter().enumerate() {
        let (label, state) = if *enabled {
            ("enabled", enabled_icon.as_str())
        } else {
            (
                "not enabled",
                r#"<span class="gl-text-subtle">Not enabled</span>"#,
            )
        };
        let border = if i + 1 == rows.len() {
            ""
        } else {
            " gl-border-b"
        };
        writeln!(
            html,
            r#"<p aria-label="{name}: {label}" class="gl-py-4 gl-m-0{border}">{name}<span class="gl-float-right">{state}{action}</span></p>"#
        ).unwrap();
    }
    html
}

pub(super) async fn index(app: &App, conn: &mut PgConnection, actor: &str) -> WebResult<String> {
    let counts = instance::statistics::counts(conn, false).await?;
    // The totals cover the instance. The linked overviews retain the
    // ordinary repository and group access checks even for administrators.
    let projects: Vec<Item> = sqlx::query_as(
        "SELECT '/' || n.full_path || '/' || p.name AS href,
            (SELECT string_agg(a.name,' / ' ORDER BY t.ord) FROM unnest(n.traversal_ids)
             WITH ORDINALITY t(id,ord) JOIN namespaces a ON a.id=t.id) || ' / ' || p.display_name AS name,
            pr.created_at
         FROM forge_readable_projects($1) p JOIN namespaces n ON n.id=p.namespace_id
         JOIN forge_projects pr ON pr.id=p.id WHERE pr.deletion_marked_at IS NULL
         ORDER BY p.api_id DESC LIMIT 10"
    ).bind(actor).fetch_all(&mut *conn).await.map_err(internal)?;
    let users: Vec<Item> = sqlx::query_as(
        "SELECT '/admin/users/' || username AS href, coalesce(display_name, username) AS name, created_at
         FROM accounts WHERE NOT resource_bot ORDER BY api_id DESC LIMIT 10"
    ).fetch_all(&mut *conn).await.map_err(internal)?;
    let groups: Vec<Item> = sqlx::query_as(&format!(
        "SELECT '/groups/' || n.full_path AS href,
            (SELECT string_agg(parent.name,' / ' ORDER BY t.ord) FROM unnest(n.traversal_ids)
             WITH ORDINALITY t(id,ord) JOIN namespaces parent ON parent.id=t.id) AS name, n.created_at
         {VISIBLE_GROUPS} AND n.kind='group' AND NOT forge_group_pending_deletion(n.id)
         ORDER BY n.id DESC LIMIT 10"
    )).bind(actor).fetch_all(&mut *conn).await.map_err(internal)?;
    let settings = instance::read(conn).await?;
    let database: String =
        sqlx::query_scalar("SELECT split_part(current_setting('server_version'),' ',1)")
            .fetch_one(conn)
            .await
            .map_err(internal)?;
    Ok(format!(
        include_str!("../../../../web/admin/dashboard.html"),
        projects_count = counts["projects"],
        users_count = counts["users"],
        groups_count = counts["groups"],
        projects = items(&projects),
        users = items(&users),
        groups = items(&groups),
        features = features(app, settings["signup_enabled"] == true),
        database = escape(&database),
        version = env!("CARGO_PKG_VERSION"),
    ))
}

pub(super) async fn users(conn: &mut PgConnection) -> WebResult<String> {
    // Personal namespaces do not count as a group membership. Each account
    // belongs to exactly one row, even with multiple inherited memberships.
    let rows: Vec<(i32, i64)> = sqlx::query_as(
        "WITH memberships AS (
            SELECT m.actor,m.access_level FROM namespace_membership m
            JOIN namespaces n ON n.id=m.namespace_id WHERE n.kind='group'
            UNION ALL
            SELECT actor,greatest(direct_level,group_level) FROM project_membership
         ), roles AS (
            SELECT actor,max(access_level) AS highest FROM memberships GROUP BY actor
         )
         SELECT CASE WHEN blocked THEN -1 WHEN resource_bot THEN -2 ELSE coalesce(highest,0) END, count(*)
         FROM accounts LEFT JOIN roles ON username=actor GROUP BY 1"
    ).fetch_all(conn).await.map_err(internal)?;
    let counts: HashMap<_, _> = rows.into_iter().collect();
    let count = |level| counts.get(&level).copied().unwrap_or_default();
    let mut roles = String::new();
    for (level, title) in [
        (15, "Planner"),
        (20, "Reporter"),
        (25, "Security Manager"),
        (30, "Developer"),
        (40, "Maintainer"),
        (50, "Owner"),
        (10, "Guest"),
    ] {
        writeln!(roles,
            r#"<tr><td class="!gl-p-5">Users with highest role <strong>{title}</strong></td><td class="gl-text-right !gl-p-5">{}</td></tr>"#,
            count(level)).unwrap();
    }
    Ok(format!(
        include_str!("../../../../web/admin/dashboard_stats.html"),
        unassigned = count(0),
        roles = roles,
        bots = count(-2),
        blocked = count(-1),
        total = counts.values().sum::<i64>(),
    ))
}
