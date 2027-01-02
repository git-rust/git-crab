use super::{bad_request, groups, input::Input, issues, members};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    membership::validate_expiry,
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    routing::{delete, post},
};
use chrono::NaiveDate;
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashMap;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/share", post(share))
        .route("/projects/{id}/share/{group_id}", delete(unshare))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Share {
    group_id: Option<i64>,
    group_access: Option<i32>,
    expires_at: Option<NaiveDate>,
    #[serde(rename = "member_role_id")]
    _custom_role: Option<()>,
}

async fn share(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<Share>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let project = members::managed_project(&mut tx, &actor, &id).await?;
    let group = input
        .group_id
        .ok_or_else(|| bad_request("group_id is missing"))?;
    let level = input
        .group_access
        .ok_or_else(|| bad_request("group_access is missing"))?;
    validate_level(level, &project.role)?;
    validate_expiry(&mut tx, Some(input.expires_at)).await?;
    let ancestor: bool = sqlx::query_scalar(
        "SELECT g.id=ANY(p.traversal_ids) FROM namespaces p, namespaces g
         JOIN namespace_membership m ON m.namespace_id=g.id
         WHERE p.id=$1 AND g.id=$2 AND g.kind='group' AND m.actor=$3
           AND NOT forge_group_pending_deletion(g.id) AND NOT forge_group_archived(g.id)",
    )
    .bind(project.namespace_id)
    .bind(group)
    .bind(&actor)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if ancestor {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Project cannot be shared with the group it is in or one of its ancestors.",
        ));
    }
    // Finish revocation (including assignment cleanup) even before the next sweep.
    sqlx::query(
        "DELETE FROM project_group_links WHERE project_id=$1 AND group_id=$2
                 AND NOT forge_membership_active(expires_at)",
    )
    .bind(project.api_id)
    .bind(group)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let link: i64 = sqlx::query_scalar(
        "INSERT INTO project_group_links(project_id,group_id,group_access,expires_at)
         VALUES($1,$2,$3,$4) ON CONFLICT(project_id,group_id) DO NOTHING RETURNING id",
    )
    .bind(project.api_id)
    .bind(group)
    .bind(level)
    .bind(input.expires_at)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(
        StatusCode::CONFLICT,
        "Project already shared with this group",
    ))?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        Json(json!({
            "id":link,"project_id":project.api_id,"group_id":group,"group_access":level,
            "expires_at":input.expires_at
        })),
    ))
}

fn validate_level(level: i32, role: &str) -> WebResult<()> {
    if level != 50 {
        crate::projects::Role::from_level(level)?;
    }
    if matches!(level, 15 | 50) && role != "owner" {
        return Err(issues::forbidden());
    }
    Ok(())
}

pub(super) async fn change_link(
    conn: &mut sqlx::PgConnection,
    actor: &str,
    project: &super::Project,
    link: i64,
    change: Option<(Option<i32>, crate::membership::Expiry)>,
) -> WebResult<Option<NaiveDate>> {
    let level: i32 = sqlx::query_scalar(&format!(
        "SELECT group_access FROM project_group_links l
         WHERE l.id=$2 AND l.project_id=$3 AND forge_membership_active(l.expires_at)
           AND EXISTS(SELECT 1 {} AND n.id=l.group_id) FOR UPDATE",
        groups::VISIBLE_GROUPS
    ))
    .bind(actor)
    .bind(link)
    .bind(project.api_id)
    .fetch_optional(&mut *conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if level == 50 && project.role != "owner" {
        return Err(issues::forbidden());
    }
    if let Some((role, expiry)) = change {
        if let Some(role) = role {
            validate_level(role, &project.role)?;
        }
        validate_expiry(conn, expiry).await?;
        sqlx::query_scalar(
            "UPDATE project_group_links SET group_access=coalesce($2,group_access),
             expires_at=CASE WHEN $3 THEN $4 ELSE expires_at END WHERE id=$1 RETURNING expires_at",
        )
        .bind(link)
        .bind(role)
        .bind(expiry.is_some())
        .bind(expiry.flatten())
        .fetch_one(conn)
        .await
        .map_err(internal)
    } else {
        sqlx::query("DELETE FROM project_group_links WHERE id=$1")
            .bind(link)
            .execute(conn)
            .await
            .map_err(internal)?;
        Ok(None)
    }
}

async fn unshare(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, group)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let project = members::managed_project(&mut tx, &actor, &id).await?;
    let removed =
        sqlx::query("DELETE FROM project_group_links WHERE project_id=$1 AND group_id=$2")
            .bind(project.api_id)
            .bind(group)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    if removed.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

// The right to read a project does not imply visibility of its invited groups.
pub(super) async fn visible(
    app: &App,
    viewer: &str,
    ids: &[Uuid],
) -> WebResult<HashMap<Uuid, Value>> {
    let rows: Vec<(Uuid, Value)> = sqlx::query_as(&format!(
        "SELECT p.id, jsonb_agg(jsonb_build_object('group_id',l.group_id,
            'group_name',g.name,'group_full_path',g.full_path,
            'group_access_level',l.group_access,'expires_at',l.expires_at) ORDER BY l.id)
         FROM project_group_links l JOIN namespaces g ON g.id=l.group_id
         JOIN forge_projects p ON p.api_id=l.project_id
         WHERE p.id=ANY($2) AND forge_membership_active(l.expires_at)
           AND EXISTS(SELECT 1 {} AND n.id=l.group_id)
         GROUP BY p.id",
        groups::VISIBLE_GROUPS
    ))
    .bind(viewer)
    .bind(ids)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    Ok(rows.into_iter().collect())
}
