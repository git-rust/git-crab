//! CE fetches the actual notes over HTTP when it receives an invalidation.
use super::{ApiRequest, Update, Updates};
use crate::{
    access::{WebResult, internal},
    v4::{merge_request_access, readable_repository},
};
use futures_util::{StreamExt, stream::BoxStream};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::sync::broadcast::error::RecvError;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Notes {
    channel: String,
    project_id: i64,
    noteable_type: String,
    noteable_id: i64,
}

impl Notes {
    async fn readable(&self, request: &ApiRequest) -> WebResult<bool> {
        let (project, repo) =
            readable_repository(&request.app, &request.headers, &self.project_id.to_string())
                .await?;
        if repo.actor.is_empty() || repo.actor != request.actor {
            return Ok(false);
        }
        let mut db = request.app.db.acquire().await.map_err(internal)?;
        if !merge_request_access::existing_access(&mut db, project.id, &repo.actor).await? {
            return Ok(false);
        }
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM reviews WHERE project_id=$1 AND api_id=$2)")
            .bind(project.id)
            .bind(self.noteable_id)
            .fetch_one(&mut *db)
            .await
            .map_err(internal)
    }
}

pub(super) async fn subscribe(
    identifier: &str,
    request: &ApiRequest,
    updates: &Updates,
) -> Option<BoxStream<'static, Value>> {
    let notes: Notes = serde_json::from_str(identifier).ok()?;
    if notes.channel != "Noteable::NotesChannel"
        || notes.noteable_type != "merge_request"
        || !notes.readable(request).await.ok()?
    {
        return None;
    }
    let mut events = updates.subscribe(&request.app.db).await.ok()?.into_inner();
    let request = request.clone();
    Some(
        async_stream::stream! {
            loop {
                match events.recv().await {
                    Ok(Some(changed)) if changed != Update::Notes(notes.noteable_id) => continue,
                    Err(RecvError::Closed) => break,
                    Ok(_) | Err(RecvError::Lagged(_)) => {}
                }
                // Even an invalidation reveals activity. Recheck the session and
                // project/MR access before sending it to a long-lived tab.
                if !matches!(notes.readable(&request).await, Ok(true)) {
                    break;
                }
                yield json!({"event":"updated"});
            }
        }
        .boxed(),
    )
}
