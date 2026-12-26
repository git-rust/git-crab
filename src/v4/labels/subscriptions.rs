use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
    v4::{
        VISIBLE_PROJECTS, find_from_connection,
        group_planning::{self, Scope},
        groups,
    },
};
use axum::{
    Extension, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
};

#[derive(Clone, Copy)]
enum Parent {
    Project,
    Group,
}

pub(in crate::v4) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/labels/{label}/subscribe",
            post(change).layer(Extension((Parent::Project, true))),
        )
        .route(
            "/projects/{id}/labels/{label}/unsubscribe",
            post(change).layer(Extension((Parent::Project, false))),
        )
        .route(
            "/groups/{id}/labels/{label}/subscribe",
            post(change).layer(Extension((Parent::Group, true))),
        )
        .route(
            "/groups/{id}/labels/{label}/unsubscribe",
            post(change).layer(Extension((Parent::Group, false))),
        )
}

async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
    Extension((parent, want)): Extension<(Parent, bool)>,
) -> WebResult<Response> {
    let (actor, digest) = authenticated_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let scope = match parent {
        Parent::Group => Scope::Group(groups::planning(&mut tx, &actor, &id).await?.id),
        Parent::Project => {
            let project = find_from_connection(&mut *tx, &actor, &id, VISIBLE_PROJECTS).await?;
            Scope::Project(project.id)
        }
    };
    lock_token(&mut tx, &actor, &digest).await?;
    // Serialize changes to subscriptions at either level and guard against
    // concurrent label deletion or promotion.
    let label:i64=sqlx::query_scalar(
        "SELECT l.id FROM project_labels l WHERE (l.id=$3 OR l.name=$4)
         AND (($1::uuid IS NOT NULL AND forge_planning_scope($1,l.project_id,l.group_id))
          OR EXISTS(SELECT FROM namespaces n WHERE n.id=$2 AND n.traversal_ids @> ARRAY[l.group_id]))
         ORDER BY (l.id=$3) DESC NULLS LAST,l.project_id IS NOT NULL DESC,(l.group_id=$2) DESC NULLS LAST,l.id
         LIMIT 1 FOR UPDATE")
        .bind(scope.project()).bind(scope.group()).bind(key.parse::<i64>().ok()).bind(key)
        .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    let statement = if want {
        "INSERT INTO label_subscriptions(label_id,username,project_id) VALUES($1,$2,$3) ON CONFLICT DO NOTHING"
    } else {
        "DELETE FROM label_subscriptions WHERE label_id=$1 AND username=$2 AND project_id IS NOT DISTINCT FROM $3"
    };
    let changed = sqlx::query(statement)
        .bind(label)
        .bind(&actor)
        .bind(scope.project())
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if changed.rows_affected() == 0 {
        return Ok(StatusCode::NOT_MODIFIED.into_response());
    }
    if want {
        sqlx::query("DELETE FROM label_subscriptions WHERE label_id=$1 AND username=$2 AND (project_id IS NULL)<>($3::uuid IS NULL)")
            .bind(label).bind(&actor).bind(scope.project()).execute(&mut *tx).await.map_err(internal)?;
    }
    tx.commit().await.map_err(internal)?;
    let path = Path((id, label.to_string()));
    let detail = match parent {
        Parent::Group => group_planning::get_label(State(app), headers, path).await?,
        Parent::Project => {
            super::get(
                State(app),
                headers,
                path,
                axum::extract::Query(super::Counts { with_counts: false }),
            )
            .await?
        }
    };
    Ok((StatusCode::CREATED, detail).into_response())
}
