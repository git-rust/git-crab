//! CE Admin::Users list and the membership count query used by UsersTable.
use super::{Actor, Operation, User, actor};
use crate::{
    App,
    access::{WebResult, internal},
    web::escape,
};

use axum::http::HeaderMap;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::fmt::Write as _;

pub(in crate::v4) async fn membership_counts(
    app: &App,
    headers: &HeaderMap,
    usernames: Vec<String>,
    limit: i32,
) -> WebResult<Vec<(i64, String, String, i32, i32)>> {
    let (_, mut tx) = actor(app, headers, Operation::BrowserAdmin).await?;
    let rows = sqlx::query_as(
        "SELECT u.api_id,u.username,coalesce(u.display_name,u.username),
            (SELECT count(*)::int FROM namespace_membership m JOIN namespaces n ON n.id=m.namespace_id
             WHERE m.actor=u.username AND n.kind='group'),
            (SELECT count(*)::int FROM project_membership p WHERE p.actor=u.username)
         FROM accounts u WHERE u.username=ANY($1) AND NOT u.resource_bot ORDER BY u.api_id LIMIT $2",
    )
    .bind(usernames).bind(limit)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(rows)
}

#[derive(Deserialize)]
pub(super) struct Search {
    #[serde(alias = "search_query")]
    search: Option<String>,
    filter: Option<String>,
    sort: Option<String>,
    page: Option<u32>,
}

impl Search {
    fn href(&self, sort: &str, page: u32) -> String {
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        if let Some(term) = &self.search {
            query.append_pair("search_query", term);
        }
        if let Some(filter) = &self.filter {
            query.append_pair("filter", filter);
        }
        query.append_pair("sort", sort);
        if page > 1 {
            query.append_pair("page", &page.to_string());
        }
        format!("/admin/users?{}", query.finish())
    }
}

const SORTS: &[(&str, &str, &str)] = &[
    ("name_asc", "Name", "lower(coalesce(display_name,username))"),
    ("created_desc", "Recent creation", "api_id DESC"),
    ("created_asc", "Oldest creation", "api_id ASC"),
];

pub(super) async fn list(conn: &mut PgConnection, me: &Actor, search: Search) -> WebResult<String> {
    let page = search.page.unwrap_or(1).max(1);
    let &(sort, sort_label, order) = SORTS
        .iter()
        .find(|row| Some(row.0) == search.sort.as_deref())
        .unwrap_or(&SORTS[0]);
    let term = search.search.as_deref().unwrap_or_default();
    let mut rows: Vec<User> = sqlx::query_as(&format!(
        "{} AND CASE $1::text
           WHEN 'active' THEN NOT blocked
           WHEN 'blocked' THEN blocked
           WHEN 'admins' THEN instance_admin
           WHEN 'two_factor_disabled' THEN NOT EXISTS(SELECT FROM account_totp t WHERE t.id=api_id)
           ELSE true END
         AND (strpos(username,lower($2))>0 OR strpos(lower(display_name),lower($2))>0 OR lower(primary_email)=lower($2))
         ORDER BY {order}, api_id DESC LIMIT 21 OFFSET $3",
        super::USER_SELECT,
    ))
    .bind(search.filter.as_deref())
    .bind(term)
    .bind((i64::from(page)-1)*20)
    .fetch_all(&mut *conn)
    .await
    .map_err(internal)?;
    let next = rows.len() > 20;
    rows.truncate(20);
    let users = rows.iter().map(|user| user.props(me)).collect::<Vec<_>>();
    let sort_options = SORTS
        .iter()
        .map(|&(value, text, _)| json!({"value":value,"text":text,"href":search.href(value,1)}))
        .collect::<Vec<_>>();
    let mut pagination = String::new();
    if page > 1 || next {
        pagination.push_str(r#"<nav class="gl-pagination"><ul class="pagination">"#);
        for (number, label, rel, show) in [
            (page - 1, "Prev", "prev", page > 1),
            (page.saturating_add(1), "Next", "next", next),
        ] {
            if show {
                write!(
                    pagination,
                    r#"<li class="page-item"><a class="page-link" rel="{rel}" href="{}">{label}</a></li>"#,
                    escape(&search.href(sort, number)),
                ).unwrap();
            }
        }
        pagination.push_str("</ul></nav>");
    }
    let (active, admins, blocked): (i64, i64, i64) = sqlx::query_as(
        "SELECT count(*) FILTER(WHERE NOT blocked),count(*) FILTER(WHERE instance_admin),
                count(*) FILTER(WHERE blocked)
         FROM accounts WHERE NOT resource_bot",
    )
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    let mut stats = String::new();
    for (title, count, filter) in [
        ("Active users", active, "active"),
        ("Administrators", admins, "admins"),
        ("Blocked users", blocked, "blocked"),
    ] {
        write!(
            stats,
            include_str!("../../../../web/admin/user_stat.html"),
            title = title,
            count = count,
            filter = filter
        )
        .unwrap();
    }
    Ok(format!(
        include_str!("../../../../web/admin/users.html"),
        stats = stats,
        sort = sort,
        sort_label = sort_label,
        sort_options = escape(&json!(sort_options).to_string()),
        users = escape(&json!(users).to_string()),
        paths = paths(),
        pagination = pagination
    ))
}

pub(super) fn paths() -> String {
    escape(&json!({"admin_user":"/admin/users/id","edit":"/admin/users/id/edit","block":"/admin/users/id/block","unblock":"/admin/users/id/unblock"}).to_string())
}

impl User {
    pub(super) fn props(&self, me: &Actor) -> Value {
        let mut badges = Vec::new();
        if self.instance_admin {
            badges.push(json!({"text":"Admin","variant":"success"}));
        }
        if self.blocked {
            badges.push(json!({"text":"Blocked","variant":"danger"}));
        }
        let mut actions = vec!["edit"];
        if self.api_id != me.user_id {
            actions.push(if self.blocked { "unblock" } else { "block" });
        }
        json!({"id":self.api_id,"username":self.username,"name":self.name,"email":self.email,
            "created_at":self.created_at,"last_activity_on":self.last_activity_on,
            "avatar_url":format!("/api/v4/users/{}/avatar",self.api_id),
            "badges":badges,"actions":actions})
    }
}
