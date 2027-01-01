use crate::access::{WebError, WebResult, internal};
use axum::http::StatusCode;
use sqlx::PgPool;
use std::{
    fs::{File, OpenOptions, TryLockError},
    path::Path,
    time::Duration,
};
use tokio::time::{Instant, sleep};
use uuid::Uuid;

// Comments and setting changes can commit concurrently. A merge takes the
// exclusive lock only for its final policy read and Git ref transaction.
pub async fn guard(repo: &Path, publication: bool) -> WebResult<File> {
    lock_file(
        &repo.join("forge-discussion-policy.lock"),
        publication,
        "Review policy is busy; retry",
    )
    .await
}
pub(crate) async fn lock_file(
    path: &Path,
    publication: bool,
    busy: &'static str,
) -> WebResult<File> {
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(path)
        .map_err(internal)?;
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let lock = if publication {
            file.try_lock()
        } else {
            file.try_lock_shared()
        };
        match lock {
            Ok(()) => return Ok(file),
            Err(TryLockError::WouldBlock) if Instant::now() < deadline => {
                sleep(Duration::from_millis(15)).await
            }
            Err(TryLockError::WouldBlock) => {
                return Err(WebError(StatusCode::CONFLICT, busy));
            }
            Err(TryLockError::Error(e)) => return Err(internal(e)),
        }
    }
}
pub async fn blocked(db: &PgPool, review: Uuid) -> WebResult<bool> {
    sqlx::query_scalar("SELECT p.require_resolved_discussions AND EXISTS(SELECT FROM review_threads t
        WHERE t.review_id=r.id AND t.resolved_at IS NULL AND EXISTS(SELECT FROM review_comments c
        WHERE c.review_id=t.review_id AND c.thread_id=t.id)) FROM reviews r JOIN forge_projects p ON p.id=r.project_id WHERE r.id=$1")
        .bind(review).fetch_one(db).await.map_err(internal)
}
