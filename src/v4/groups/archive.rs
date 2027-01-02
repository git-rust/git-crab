use super::lifecycle::{acquire, owner};
use crate::{
    App,
    access::{WebError, WebResult, internal},
};
use axum::{
    Extension, Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use serde_json::Value;

pub(super) async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Extension(archive): Extension<bool>,
) -> WebResult<Json<Value>> {
    let (tree, actor, group) = acquire(&app, &headers, &id).await?;
    let mut tx = tree.tx;
    if archive && group.pending_deletion {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Cannot archive group since it is scheduled for deletion.",
        ));
    }
    // External settings writes need not take the namespace tree lock.
    sqlx::query(
        "WITH affected AS (
            SELECT id FROM namespaces WHERE kind='group' AND $1=ANY(traversal_ids)
            UNION
            SELECT unnest(traversal_ids) FROM namespaces WHERE id=$1
        ), locked AS (
            SELECT s.namespace_id FROM namespace_settings s JOIN affected a ON a.id=s.namespace_id
            ORDER BY s.namespace_id FOR UPDATE OF s
        )
        SELECT 1 WHERE (SELECT count(*) FROM locked)=(SELECT count(*) FROM affected)",
    )
    .bind(group.id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let (ancestor, archived): (bool, bool) = sqlx::query_as(
        "SELECT coalesce(forge_group_archived(n.parent_id),false),s.archived
         FROM namespaces n JOIN namespace_settings s ON s.namespace_id=n.id WHERE n.id=$1",
    )
    .bind(group.id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let message = if ancestor {
        Some(if archive {
            "Cannot archive group since one of the ancestor groups is already archived!"
        } else {
            "Cannot unarchive group since one of the ancestor groups is archived!"
        })
    } else if archived == archive {
        Some(if archive {
            "Group is already archived!"
        } else {
            "Group is already unarchived!"
        })
    } else {
        None
    };
    if let Some(message) = message {
        return Err(WebError(StatusCode::UNPROCESSABLE_ENTITY, message));
    }
    // CE clears independent descendant archive flags when changing the parent.
    sqlx::query(
        "UPDATE namespaces SET archived=(id=$1 AND $2),updated_at=statement_timestamp()
         WHERE kind='group' AND $1=ANY(traversal_ids) AND archived IS DISTINCT FROM (id=$1 AND $2)",
    )
    .bind(group.id)
    .bind(archive)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    // The namespace trigger skips flags changed only in namespace_settings.
    sqlx::query(
        "UPDATE namespace_settings s SET archived=n.archived,updated_at=statement_timestamp()
         FROM namespaces n WHERE s.namespace_id=n.id AND n.kind='group' AND $1=ANY(n.traversal_ids)
         AND s.archived IS DISTINCT FROM n.archived",
    )
    .bind(group.id)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    sqlx::query("UPDATE forge_projects p SET archived=$2 FROM namespaces n WHERE n.id=p.namespace_id AND $1=ANY(n.traversal_ids) AND p.archived<>$2")
            .bind(group.id).bind(archive).execute(&mut *tx).await.map_err(internal)?;
    let group = owner(&mut tx, &actor, &id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(group.json(&app)))
}
