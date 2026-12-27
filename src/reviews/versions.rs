use super::{Revisions, object, ref_transaction};
use crate::{
    access::{WebResult, internal},
    repository::Repo,
    v4::review_changes::common_ancestor,
};
use chrono::{DateTime, Utc};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

#[derive(sqlx::FromRow, serde::Serialize)]
pub(crate) struct Snapshot {
    pub base_sha: String,
    pub start_sha: String,
    pub head_sha: String,
}

pub(crate) async fn current(
    db: &PgPool,
    review: Uuid,
    status: &super::Status,
) -> WebResult<Option<Snapshot>> {
    let head = status.revisions.as_ref().map(|tips| tips.head.as_str());
    let snapshot: Option<Snapshot> = sqlx::query_as(concat!(
        "SELECT v.base_commit_sha AS base_sha,v.start_commit_sha AS start_sha,v.head_commit_sha AS head_sha
         FROM review_diff_versions v LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id
         WHERE v.review_id=$1 ",
        include_str!("version_order.sql"),
        " LIMIT 1"
    ))
    .bind(review)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    Ok(snapshot.filter(|snapshot| {
        status.state == "closed" || head.is_none_or(|head| head == snapshot.head_sha)
    }))
}

pub(crate) async fn publish(
    conn: &mut PgConnection,
    repo: &Repo,
    review: Uuid,
    branches: &Revisions,
) -> WebResult<()> {
    record(conn, repo, review, branches, Uuid::new_v4(), Utc::now()).await
}

pub(crate) fn retained_head(review: Uuid, event: Uuid) -> String {
    format!("refs/forge/review-diffs/{review}/{event}/head")
}

pub(crate) async fn record(
    conn: &mut PgConnection,
    repo: &Repo,
    review: Uuid,
    branches: &Revisions,
    event: Uuid,
    at: DateTime<Utc>,
) -> WebResult<()> {
    let Some(base) = common_ancestor(repo, branches).await? else {
        return Ok(());
    };
    let inserted = sqlx::query(
        "INSERT INTO review_diff_versions
            (review_id,event_id,base_commit_sha,start_commit_sha,head_commit_sha,created_at)
         VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT(review_id,event_id) DO NOTHING",
    )
    .bind(review)
    .bind(event)
    .bind(&base)
    .bind(&branches.base)
    .bind(&branches.head)
    .bind(at)
    .execute(conn)
    .await
    .map_err(internal)?;
    if inserted.rows_affected() != 0 {
        // Keep both sides reachable across force-pushes, backups and Git pruning.
        let prefix = format!("refs/forge/review-diffs/{review}/{event}");
        let ops = format!(
            "start\nupdate {prefix}/start {}\nupdate {prefix}/head {}\nprepare\ncommit\n",
            branches.base, branches.head,
        );
        if !ref_transaction(repo, &ops).await? {
            return Err(internal("could not preserve merge request diff objects"));
        }
    }
    Ok(())
}

pub(crate) async fn source_pushed(
    conn: &mut PgConnection,
    repo: &Repo,
    branch: &str,
    head: &str,
    event: Uuid,
    at: DateTime<Utc>,
) -> WebResult<Vec<Uuid>> {
    let rows: Vec<(Uuid, String)> = sqlx::query_as(
        "SELECT id,target_branch FROM reviews r
         WHERE r.project_id=$1 AND r.source_branch=$2 AND r.created_at<=$3
           AND r.imported_state IS NULL AND NOT EXISTS
                 (SELECT FROM review_sources s WHERE s.review_id=r.id)
         ORDER BY r.id FOR UPDATE",
    )
    .bind(repo.id)
    .bind(branch)
    .bind(at)
    .fetch_all(&mut *conn)
    .await
    .map_err(internal)?;
    let mut targets = Vec::new();
    for (review, target) in rows {
        if object(repo, &format!("refs/forge/closed/{review}"))
            .await?
            .is_some()
            || object(repo, &format!("refs/forge/merged/{review}/head"))
                .await?
                .is_some()
        {
            continue;
        }
        if let Some(base) = object(repo, &format!("refs/heads/{target}")).await? {
            record(
                conn,
                repo,
                review,
                &Revisions {
                    base,
                    head: head.into(),
                },
                event,
                at,
            )
            .await?;
        }
        targets.push(review);
    }
    Ok(targets)
}
