use super::{Namespace, Pagination, VISIBLE_GROUPS, issues, require_owner};
use crate::access::{WebError, missing};
use crate::v4::{bad_request, input::Input, members};
use crate::{
    App,
    access::{Permission, WebResult, identify_v4, internal},
    v4,
};
use axum::{
    Extension, Router,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
    routing::get,
};
use axum::{
    Json,
    http::StatusCode,
    routing::{delete, post},
};
use serde::Deserialize;
use serde_json::Value;

#[derive(Clone, Copy)]
enum Scope {
    Group,
    Project,
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/share_locations",
            get(list).layer(Extension(Collection::Destinations)),
        )
        .route(
            "/groups/{group}/shared_projects/{project}",
            delete(remove_project),
        )
        .route(
            "/projects/{id}/invited_groups",
            get(list).layer(Extension(Collection::ProjectInvitations)),
        )
        .route("/groups/{group}/share", post(share))
        .route("/groups/{group}/share/{destination}", delete(unshare))
        .route(
            "/groups/{group}/invited_groups",
            get(list).layer(Extension(Collection::Invitations)),
        )
        .route(
            "/groups/{group}/groups/shared",
            get(list).layer(Extension(Collection::Received)),
        )
        .route(
            "/projects/{id}/groups",
            get(list).layer(Extension(Collection::Ancestors)),
        )
        .route(
            "/groups/{group}/access_requests",
            get(requests).layer(Extension(Scope::Group)),
        )
        .route(
            "/projects/{id}/access_requests",
            get(requests).layer(Extension(Scope::Project)),
        )
}

async fn requests(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Extension(scope): Extension<Scope>,
    Query(query): Query<Pagination>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let allowed = match scope {
        Scope::Group => {
            super::lookup(&mut tx, &actor, &id, true)
                .await?
                .access_level
                >= 40
        }
        Scope::Project => {
            let project =
                v4::find_from_connection(&mut *tx, &actor, &id, v4::READABLE_PROJECTS).await?;
            Permission::from_role(&project.role)? >= Permission::Maintain
        }
    };
    if !allowed {
        return Err(issues::forbidden());
    }
    // GitCrab currently accepts memberships and invitations, but no pending access requests.
    query
        .validate()?
        .response(&app.origin, &uri, Vec::<Value>::new(), 0)
}

#[derive(Clone, Copy)]
enum Collection {
    Ancestors,
    ProjectInvitations,
    Destinations,
    Invitations,
    Received,
}

const ANCESTOR: &str =
    "EXISTS(SELECT FROM projects p JOIN namespaces home ON home.id=p.namespace_id
    WHERE p.api_id=$2 AND n.id=ANY(home.traversal_ids))";
const INVITED: &str =
    "EXISTS(SELECT FROM project_group_links l JOIN projects p ON p.id=l.project_id
    WHERE p.api_id=$2 AND l.group_id=n.id AND forge_membership_active(l.expires_at))";

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Extension(collection): Extension<Collection>,
    Query(query): Query<super::Filter>,
) -> WebResult<Response> {
    let actor = v4::viewer(&app, &headers).await?;
    let page = query.pagination.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let (scope, relation) = match collection {
        Collection::Invitations | Collection::Received => {
            let group = super::lookup_from(&mut tx, &actor, &id, true, VISIBLE_GROUPS).await?;
            let direction = if matches!(collection, Collection::Invitations) {
                "l.source_id=$2 AND l.invited_id=n.id"
            } else {
                "l.invited_id=$2 AND l.source_id=n.id"
            };
            (
                group.id,
                format!(
                    "EXISTS(SELECT FROM group_group_links l WHERE {direction} AND forge_membership_active(l.expires_at))"
                ),
            )
        }
        Collection::Destinations => {
            let project =
                v4::find_from_connection(&mut *tx, &actor, &id, v4::READABLE_PROJECTS).await?;
            if Permission::from_role(&project.role)? < Permission::Maintain {
                return Err(issues::forbidden());
            }
            (
                project.api_id,
                format!(
                    "a.access_level>=10 AND NOT forge_group_archived(n.id) AND NOT forge_group_pending_deletion(n.id) AND NOT {ANCESTOR} AND NOT {INVITED}"
                ),
            )
        }
        Collection::Ancestors | Collection::ProjectInvitations => {
            let project =
                v4::find_from_connection(&mut *tx, &actor, &id, v4::VISIBLE_PROJECTS).await?;
            let relation = if matches!(collection, Collection::ProjectInvitations) {
                INVITED.to_owned()
            } else if query.with_shared.unwrap_or(false) {
                format!("{ANCESTOR} OR {INVITED}")
            } else {
                ANCESTOR.to_owned()
            };
            (project.api_id, relation)
        }
    };
    let filter = format!(
        "{} AND n.kind='group' AND ({relation})
        AND ($3='' OR strpos(lower(n.name),lower($3))>0 OR strpos(lower(n.full_path),lower($3))>0)",
        super::VISIBLE_GROUPS
    );
    let search = query.search.as_deref().unwrap_or("");
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(scope)
        .bind(search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<super::Namespace> = sqlx::query_as(&format!(
        "{} {filter} ORDER BY n.name,n.id LIMIT $4 OFFSET $5",
        super::SELECT
    ))
    .bind(&actor)
    .bind(scope)
    .bind(search)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let items = rows
        .iter()
        .map(|n| match collection {
            Collection::Invitations | Collection::Received => n.json(&app),
            Collection::Ancestors | Collection::Destinations | Collection::ProjectInvitations => {
                n.summary_json(&app)
            }
        })
        .collect();
    page.response(&app.origin, &uri, items, total as u64)
}

pub(super) async fn detail(
    app: &App,
    conn: &mut sqlx::PgConnection,
    actor: &str,
    ns: &Namespace,
) -> WebResult<Json<Value>> {
    let mut group = ns.json(app);
    let links:Vec<Value>=sqlx::query_scalar(&format!(
        "SELECT jsonb_build_object('group_id',n.id,'group_name',n.name,'group_full_path',n.full_path,
             'group_access_level',l.group_access,'expires_at',l.expires_at)
         FROM group_group_links l JOIN namespaces n ON n.id=l.invited_id
         WHERE l.source_id=$2 AND forge_membership_active(l.expires_at)
           AND EXISTS(SELECT 1 {VISIBLE_GROUPS} AND n.id=l.invited_id) ORDER BY l.id"
    )).bind(actor).bind(ns.id).fetch_all(conn).await.map_err(internal)?;
    group["shared_with_groups"] = Value::Array(links);
    Ok(Json(group))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Share {
    group_id: i64,
    group_access: i32,
    expires_at: Option<chrono::NaiveDate>,
}

async fn share(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<Share>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let source = super::lookup(&mut tx, &actor, &id, true).await?;
    require_owner(&source)?;
    if source.archived || source.pending_deletion {
        return Err(issues::forbidden());
    }
    if input.group_access != 50 {
        crate::projects::Role::from_level(input.group_access)?;
    }
    crate::membership::validate_expiry(&mut tx, Some(input.expires_at)).await?;
    let target = super::lookup_from(
        &mut tx,
        &actor,
        &input.group_id.to_string(),
        true,
        VISIBLE_GROUPS,
    )
    .await?;
    if target.id == source.id || target.archived || target.pending_deletion {
        return Err(bad_request("Invalid group to invite"));
    }
    sqlx::query("DELETE FROM group_group_links WHERE source_id=$1 AND invited_id=$2 AND NOT forge_membership_active(expires_at)")
        .bind(source.id).bind(target.id).execute(&mut *tx).await.map_err(internal)?;
    let result = sqlx::query(
        "INSERT INTO group_group_links(source_id,invited_id,group_access,expires_at)
        VALUES($1,$2,$3,$4) ON CONFLICT(source_id,invited_id) DO NOTHING",
    )
    .bind(source.id)
    .bind(target.id)
    .bind(input.group_access)
    .bind(input.expires_at)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(WebError(StatusCode::CONFLICT, "Group already invited"));
    }
    let body = detail(&app, &mut tx, &actor, &source).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, body))
}

async fn unshare(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, target)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let source = super::lookup(&mut tx, &actor, &id, true).await?;
    require_owner(&source)?;
    let result = sqlx::query("DELETE FROM group_group_links WHERE source_id=$1 AND invited_id=$2")
        .bind(source.id)
        .bind(target)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn remove_project(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, project)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let group = super::lookup(&mut tx, &actor, &id, true).await?;
    require_owner(&group)?;
    let result = sqlx::query(
        "DELETE FROM project_group_links l USING projects p
        WHERE l.group_id=$1 AND p.id=l.project_id AND p.api_id=$2",
    )
    .bind(group.id)
    .bind(project)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
