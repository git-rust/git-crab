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
    let ancestor: bool = sqlx::query_scalar(
        "SELECT coalesce(forge_group_archived(parent_id),false) FROM namespaces WHERE id=$1",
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
    } else if group.archived == archive {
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
    sqlx::query("UPDATE namespaces SET archived=(id=$1 AND $2) WHERE $1=ANY(traversal_ids) AND archived IS DISTINCT FROM (id=$1 AND $2)")
            .bind(group.id).bind(archive).execute(&mut *tx).await.map_err(internal)?;
    sqlx::query("UPDATE forge_projects p SET archived=$2 FROM namespaces n WHERE n.id=p.namespace_id AND $1=ANY(n.traversal_ids) AND p.archived<>$2")
            .bind(group.id).bind(archive).execute(&mut *tx).await.map_err(internal)?;
    let group = owner(&mut tx, &actor, &id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(group.json(&app)))
}
