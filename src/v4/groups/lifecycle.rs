use super::{
    EditGroup, Namespace, VISIBLE_GROUPS, bad_request, lock, lookup_from, route_error, transfer,
};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, internal, lock_token},
    v4::{input::WriteResult, lifecycle as project},
};
use axum::{
    Json,
    body::Bytes,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use std::fs::File;
use uuid::Uuid;

pub(super) fn not_found() -> WebError {
    WebError(StatusCode::NOT_FOUND, "404 Group Not Found")
}
pub(super) fn forbidden() -> WebError {
    WebError(StatusCode::FORBIDDEN, "403 Forbidden")
}

pub(super) async fn owner(conn: &mut PgConnection, actor: &str, id: &str) -> WebResult<Namespace> {
    let admin: bool =
        sqlx::query_scalar("SELECT instance_admin FROM accounts WHERE username=$1 AND NOT blocked")
            .bind(actor)
            .fetch_optional(&mut *conn)
            .await
            .map_err(internal)?
            .ok_or_else(forbidden)?;
    let scope = if admin {
        "FROM namespaces n CROSS JOIN (SELECT 50 AS access_level) a WHERE $1::text IS NOT NULL"
    } else {
        VISIBLE_GROUPS
    };
    let group = lookup_from(conn, actor, id, true, scope).await?;
    if group.access_level != 50 {
        return Err(forbidden());
    }
    Ok(group)
}

pub(super) struct Tree {
    pub(super) tx: Transaction<'static, Postgres>,
    pub(super) projects: Vec<Uuid>,
    _guards: Vec<File>,
}

// Project transitions and Git writes acquire their repository lock before the
// grant lock. Retry if a concurrent create or transfer changed this snapshot.
pub(super) async fn lock_tree(app: &App, id: i64) -> WebResult<Tree> {
    const IDS: &str = "SELECT p.id FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
        WHERE $1=ANY(n.traversal_ids) AND p.ready ORDER BY p.id";
    for _ in 0..3 {
        let projects: Vec<Uuid> = sqlx::query_scalar(IDS)
            .bind(id)
            .fetch_all(&app.db)
            .await
            .map_err(internal)?;
        let mut guards = Vec::with_capacity(projects.len());
        for &pid in &projects {
            guards.push(project::lock(app, pid, true).await?);
        }
        let mut tx = app.db.begin().await.map_err(internal)?;
        lock(&mut tx).await?;
        let current: Vec<Uuid> = sqlx::query_scalar(IDS)
            .bind(id)
            .fetch_all(&mut *tx)
            .await
            .map_err(internal)?;
        if current == projects {
            return Ok(Tree {
                tx,
                projects,
                _guards: guards,
            });
        }
        tx.rollback().await.map_err(internal)?;
    }
    Err(WebError(
        StatusCode::CONFLICT,
        "Group projects changed during the operation",
    ))
}

pub(super) async fn acquire(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Tree, String, Namespace)> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let initial = owner(&mut *app.db.acquire().await.map_err(internal)?, &actor, id).await?;
    let mut tree = lock_tree(app, initial.id).await?;
    let group = owner(&mut tree.tx, &actor, id).await?;
    if group.id != initial.id {
        return Err(not_found());
    }
    lock_token(&mut tree.tx, &actor, &token).await?;
    Ok((tree, actor, group))
}

pub(super) async fn has_registry(tree: &mut Tree) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM container_registry_repositories WHERE project_id=ANY($1))",
    )
    .bind(&tree.projects)
    .fetch_one(&mut *tree.tx)
    .await
    .map_err(internal)
}

// One namespace statement changes every route, ancestry-based grant and
// project owner. Project and namespace route collisions roll it all back.
pub(super) async fn relocate(
    conn: &mut PgConnection,
    id: i64,
    path: &str,
    parent: Option<i64>,
) -> WebResult<()> {
    sqlx::query("WITH target AS (
        SELECT coalesce(p.full_path||'/','')||$2 AS prefix,coalesce(p.traversal_ids,'{}'::bigint[]) AS ancestors,
               length(g.full_path) AS old_len
        FROM namespaces g LEFT JOIN namespaces p ON p.id=$3 WHERE g.id=$1
    )
    UPDATE namespaces n SET full_path=t.prefix||substr(n.full_path,t.old_len+1),
        traversal_ids=t.ancestors||n.traversal_ids[array_position(n.traversal_ids,$1):],
        parent_id=CASE WHEN n.id=$1 THEN $3 ELSE n.parent_id END,
        path=CASE WHEN n.id=$1 THEN $2 ELSE n.path END
    FROM target t WHERE n.kind='group' AND $1=ANY(n.traversal_ids)")
        .bind(id).bind(path).bind(parent).execute(conn).await.map_err(route_error)?;
    Ok(())
}

pub(super) async fn edit(tree: &mut Tree, group: &Namespace, input: &EditGroup) -> WriteResult<()> {
    if let Some(level) = input.visibility.as_deref() {
        if !matches!(level, "private" | "internal" | "public") {
            return Err(bad_request("Invalid group visibility").into());
        }
        if (group.archived || group.pending_deletion) && level != group.visibility {
            return Err((StatusCode::BAD_REQUEST, Json(json!({"message":{"visibility_level":[format!("{level} has been restricted by your GitLab administrator")]}}))).into());
        }
        let reason:Option<String>=sqlx::query_scalar(
            "SELECT CASE
                WHEN EXISTS(SELECT FROM namespaces WHERE id=$2 AND forge_project_visibility_for(full_path,$3)<>$3)
                THEN 'is not allowed since the parent group has a '||(SELECT visibility FROM namespaces WHERE id=$2)||' visibility.'
                WHEN EXISTS(SELECT FROM namespaces WHERE kind='group' AND parent_id=$1 AND visibility<>$3 AND ($3='private' OR visibility='public'))
                THEN 'is not allowed since there are sub-groups with higher visibility.'
                WHEN EXISTS(SELECT FROM forge_projects WHERE namespace_id=$1 AND visibility<>$3 AND ($3='private' OR visibility='public'))
                THEN 'is not allowed since this group contains projects with higher visibility.'
            END")
            .bind(group.id).bind(group.parent_id).bind(level).fetch_one(&mut *tree.tx).await.map_err(internal)?;
        if let Some(reason) = reason {
            return Err((
                StatusCode::BAD_REQUEST,
                Json(json!({"message":{"visibility_level":[format!("{level} {reason}")]}})),
            )
                .into());
        }
    }
    if let Some(path) = input.path.as_deref()
        && path != group.path
    {
        if !crate::namespaces::group_slug(path, group.parent_id.is_none()) {
            return Err(bad_request("Invalid group path").into());
        }
        if has_registry(tree).await? {
            return Err(bad_request("Group projects have Container Registry repositories").into());
        }
        if let Err(err) = relocate(&mut tree.tx, group.id, path, group.parent_id).await {
            if err.0 == StatusCode::CONFLICT {
                return Err((
                    StatusCode::BAD_REQUEST,
                    Json(json!({"message":{"path":["has already been taken"]}})),
                )
                    .into());
            }
            return Err(err.into());
        }
    }
    Ok(())
}

fn suffixed(value: &str, limit: usize, suffix: &str) -> String {
    let mut value =
        value[..value.floor_char_boundary(value.len().min(limit - suffix.len()))].to_owned();
    value.push_str(suffix);
    value
}

async fn mark(tree: &mut Tree, group: &Namespace, actor: &str) -> WebResult<()> {
    if group.deletion_marked_at.is_some() {
        return Err(bad_request("Group has already been marked for deletion"));
    }
    let rename = !has_registry(tree).await?;
    let suffix = format!("-deletion_scheduled-{}", group.id);
    let name = if rename {
        suffixed(&group.name, 255, &suffix)
    } else {
        group.name.clone()
    };
    sqlx::query(
        "UPDATE namespaces SET deletion_original_path=path,deletion_original_name=name,
            deletion_marked_at=clock_timestamp(),deletion_marked_by=$2,name=$3 WHERE id=$1",
    )
    .bind(group.id)
    .bind(actor)
    .bind(name)
    .execute(&mut *tree.tx)
    .await
    .map_err(internal)?;
    if rename {
        relocate(
            &mut tree.tx,
            group.id,
            &suffixed(&group.path, 64, &suffix),
            group.parent_id,
        )
        .await?;
    }
    Ok(())
}

async fn recover(conn: &mut PgConnection, id: i64) -> WebResult<()> {
    let (parent,mut path,mut name,taken):(Option<i64>,String,String,bool)=sqlx::query_as(
        "WITH origin AS (SELECT n.id,n.parent_id,coalesce(p.full_path||'/','') AS prefix,
            CASE WHEN right(n.path,length('-deletion_scheduled-'||n.id))='-deletion_scheduled-'||n.id THEN n.deletion_original_path ELSE n.path END AS path,
            CASE WHEN right(n.name,length('-deletion_scheduled-'||n.id))='-deletion_scheduled-'||n.id THEN n.deletion_original_name ELSE n.name END AS name
            FROM namespaces n LEFT JOIN namespaces p ON p.id=n.parent_id WHERE n.id=$1 AND n.deletion_marked_at IS NOT NULL)
        SELECT parent_id,path,name,EXISTS(SELECT FROM namespace_routes r WHERE r.full_path=origin.prefix||origin.path AND r.namespace_id IS DISTINCT FROM origin.id) FROM origin")
        .bind(id).fetch_optional(&mut *conn).await.map_err(internal)?
        .ok_or_else(||bad_request("Group has not been marked for deletion"))?;
    if taken {
        let suffix = format!("-{:.5}", Uuid::new_v4().simple().to_string());
        path = suffixed(&path, 64, &suffix);
        name = suffixed(&name, 255, &suffix);
    }
    relocate(conn, id, &path, parent).await?;
    sqlx::query(
        "UPDATE namespaces SET name=$2,deletion_marked_at=NULL,deletion_marked_by=NULL,
        deletion_original_path=NULL,deletion_original_name=NULL,purge_requested=false WHERE id=$1",
    )
    .bind(id)
    .bind(name)
    .execute(conn)
    .await
    .map_err(internal)?;
    Ok(())
}

pub(super) async fn restore(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (mut tree, actor, group) = acquire(&app, &headers, &id).await?;
    recover(&mut tree.tx, group.id).await?;
    let result = owner(&mut tree.tx, &actor, &group.id.to_string()).await?;
    tree.tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(result.json(&app))))
}

pub(super) fn parameters<T: DeserializeOwned>(
    query: T,
    headers: &HeaderMap,
    body: &[u8],
) -> WebResult<T> {
    if body.is_empty() {
        return Ok(query);
    }
    let bad = || bad_request("Invalid group parameters");
    if headers
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|s| s.starts_with("application/x-www-form-urlencoded"))
    {
        serde_qs::Config::new()
            .use_form_encoding(true)
            .deserialize_bytes(body)
            .map_err(|_| bad())
    } else {
        crate::v4::input::json_object(body).ok_or_else(bad)
    }
}

#[derive(Deserialize)]
pub(super) struct Removal {
    #[serde(default, deserialize_with = "crate::v4::boolean")]
    pub(super) permanently_remove: bool,
    pub(super) full_path: Option<String>,
}

pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Removal>,
    body: Bytes,
) -> WebResult<(StatusCode, Json<Value>)> {
    let input = if crate::v4::input::empty_delete_body(&headers, &body) {
        q
    } else {
        parameters(q, &headers, &body)?
    };
    let (mut tree, actor, group) = acquire(&app, &headers, &id).await?;
    let (parent_pending,updated):(bool,Option<chrono::DateTime<chrono::Utc>>)=sqlx::query_as(
        "SELECT forge_group_pending_deletion(parent_id),updated_at FROM namespaces WHERE id=$1 FOR UPDATE")
        .bind(group.id).fetch_one(&mut *tree.tx).await.map_err(internal)?;
    if parent_pending && !input.permanently_remove {
        return Ok((
            StatusCode::ACCEPTED,
            Json(json!({"message":"202 Accepted"})),
        ));
    }
    if let Some(updated) = updated {
        crate::v4::require_unmodified_since(&headers, updated)?;
    }
    if input.permanently_remove {
        if group.parent_id.is_none() {
            return Err(bad_request(
                "`permanently_remove` option is only available for subgroups.",
            ));
        }
        if group.deletion_marked_at.is_none() {
            return Err(bad_request("Group must be marked for deletion first."));
        }
        if input.full_path.as_deref() != Some(&group.full_path) {
            return Err(bad_request(
                "`full_path` is incorrect. You must enter the complete path for the subgroup.",
            ));
        }
        sqlx::query("UPDATE namespaces SET purge_requested=true,deletion_marked_by=$2 WHERE id=$1")
            .bind(group.id)
            .bind(actor)
            .execute(&mut *tree.tx)
            .await
            .map_err(internal)?;
    } else {
        mark(&mut tree, &group, &actor).await?;
    }
    tree.tx.commit().await.map_err(internal)?;
    if input.permanently_remove {
        tokio::spawn(async move {
            let _ = expire(&app, group.id).await;
        });
    }
    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"message":"202 Accepted"})),
    ))
}

// CE compares the full group timestamp with UTC midnight on the cutoff
// date. Truncating the mark would delete afternoon groups one run too early.
const DUE:&str="deletion_marked_at IS NOT NULL AND (purge_requested OR
    deletion_marked_at <= (((now() AT TIME ZONE 'UTC')::date - forge_deletion_days())::timestamp AT TIME ZONE 'UTC'))";

async fn expire(app: &App, id: i64) -> WebResult<()> {
    let mut tree = lock_tree(app, id).await?;
    let allowed:Option<bool>=sqlx::query_scalar(&format!("SELECT EXISTS(
        SELECT FROM accounts u WHERE u.username=n.deletion_marked_by AND NOT u.blocked AND
        (u.instance_admin OR EXISTS(SELECT FROM namespace_membership a WHERE a.namespace_id=n.id AND a.actor=u.username AND a.access_level=50)) FOR SHARE OF u)
        FROM namespaces n WHERE n.id=$1 AND {DUE} FOR UPDATE"))
        .bind(id).fetch_optional(&mut *tree.tx).await.map_err(internal)?;
    match allowed {
        None => return Ok(()),
        Some(false) => recover(&mut tree.tx, id).await?,
        Some(true) => {
            // A failed initialization may leave a reserved route with no Git
            // directory. Lock those unpublished rows against a concurrent retry.
            let reserved: Vec<Uuid> = sqlx::query_scalar(
                "SELECT p.id FROM forge_projects p
                JOIN namespaces n ON n.id=p.namespace_id WHERE $1=ANY(n.traversal_ids)
                AND NOT p.ready ORDER BY p.id FOR UPDATE OF p",
            )
            .bind(id)
            .fetch_all(&mut *tree.tx)
            .await
            .map_err(internal)?;
            tree.projects.extend(reserved);
            project::purge_projects(&mut tree.tx, &tree.projects).await?;
            sqlx::query("DELETE FROM namespaces WHERE $1=ANY(traversal_ids)")
                .bind(id)
                .execute(&mut *tree.tx)
                .await
                .map_err(internal)?;
        }
    }
    tree.tx.commit().await.map_err(internal)
}

pub(crate) async fn purge_due(app: &App) -> WebResult<()> {
    let mut result = transfer::resume(app).await;
    let ids: Vec<i64> = sqlx::query_scalar(&format!(
        "SELECT id FROM namespaces WHERE {DUE} ORDER BY deletion_marked_at,id"
    ))
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    for id in ids {
        if let Err(err) = expire(app, id).await {
            result = Err(err);
        }
    }
    result
}
