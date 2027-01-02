use super::{Filters, Project, Source, access_level, changes, groups};
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::{bad_request, members, project_shares},
};
use axum::{
    Form, Json,
    extract::{Path, State},
    http::HeaderMap,
    response::Redirect,
};
use chrono::{DateTime, NaiveDate, Utc};
use serde_json::{Value, json};
use sqlx::PgConnection;

#[derive(sqlx::FromRow)]
struct Link {
    id: i64,
    group_id: i64,
    name: String,
    full_path: String,
    group_access: i32,
    created_at: Option<DateTime<Utc>>,
    expires_at: Option<NaiveDate>,
    total: i64,
}

pub(super) async fn list(
    conn: &mut PgConnection,
    source: &Source,
    project: &Project,
    actor: &str,
    filters: &Filters,
) -> WebResult<Value> {
    let page = filters.groups_page.unwrap_or(1);
    if page == 0 {
        return Err(bad_request("Invalid groups page"));
    }
    let rows: Vec<Link> = sqlx::query_as(&format!(
        "SELECT l.id,l.group_id,g.name,g.full_path,l.group_access,l.created_at,l.expires_at,count(*) OVER () AS total
         FROM project_group_links l JOIN namespaces g ON g.id=l.group_id
         WHERE l.project_id=$2 AND forge_membership_active(l.expires_at)
           AND EXISTS(SELECT 1 {} AND n.id=l.group_id)
           AND (strpos(lower(g.name),lower($3))>0 OR strpos(lower(g.full_path),lower($3))>0)
         ORDER BY lower(g.name),l.id LIMIT 20 OFFSET $4",
        groups::VISIBLE_GROUPS
    ))
    .bind(actor)
    .bind(project.api_id)
    .bind(&filters.search_groups)
    .bind(i64::from(page - 1) * 20)
    .fetch_all(conn)
    .await
    .map_err(internal)?;
    let total = rows.first().map_or(0, |row| row.total);
    let members = rows.into_iter().map(|link| {
        let edit = source.manage && (link.group_access < 50 || project.role == "owner");
        json!({
            "id":link.id,"created_at":link.created_at,"expires_at":link.expires_at,"is_direct_member":true,"is_inherited_member":false,
            "can_update":edit,"can_remove":edit,"access_level":access_level(link.group_access),
            "valid_roles":source.roles(0),"custom_roles":[],"is_shared_with_group_private":false,
            "source":{"id":source.id,"full_name":source.full_name},
            "shared_with_group":{"id":link.group_id,"name":link.name,"full_name":link.name,
                "full_path":link.full_path,"web_url":format!("/groups/{}",link.full_path),"avatar_url":null}
        })
    }).collect::<Vec<_>>();
    Ok(
        json!({"members":members,"member_path":format!("{}/-/group_links/:id",source.url()),
        "pagination":{"current_page":page,"per_page":20,"total_items":total,"param_name":"groups_page","params":{}}}),
    )
}

type Route = (String, String, i64);

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, link)): Path<Route>,
    Json(edit): Json<changes::Edit>,
) -> WebResult<Json<Value>> {
    let change = changes::fields(edit, "group_link")?;
    let (actor, mut tx) = changes::transaction(&app, &headers).await?;
    let project = members::managed_project(&mut tx, &actor, &format!("{owner}/{name}")).await?;
    let expiry = project_shares::change_link(&mut tx, &actor, &project, link, Some(change)).await?;
    tx.commit().await.map_err(internal)?;
    let Some(date) = expiry else {
        return Ok(Json(json!({})));
    };
    let title = date.format("%b %-d, %Y 12:00am");
    let label = date.format("%b %d, %Y");
    let time = format!(
        r#"<time class="js-timeago" title="{title}" datetime="{date}T00:00:00Z" tabindex="0" aria-label="{title}" data-toggle="tooltip" data-placement="top" data-container="body">{label}</time>"#
    );
    Ok(Json(json!({
        "expires_in":time, "expires_soon":(date - Utc::now().date_naive()).num_days() <= 7
    })))
}

pub(super) async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, link)): Path<Route>,
    Form(form): Form<changes::Delete>,
) -> WebResult<Redirect> {
    if form.method != "delete" {
        return Err(missing());
    }
    let (actor, mut tx) = changes::transaction(&app, &headers).await?;
    let project = members::managed_project(&mut tx, &actor, &format!("{owner}/{name}")).await?;
    project_shares::change_link(&mut tx, &actor, &project, link, None).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Redirect::to(&Source::project(&project).page()))
}
