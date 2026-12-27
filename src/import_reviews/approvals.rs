use crate::import_outcomes::{Object, Skips, UNMAPPED_USER};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use sqlx::PgConnection;
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

#[derive(Deserialize)]
pub(super) struct Exported {
    user_id: i64,
    created_at: DateTime<Utc>,
    merge_request_id: Option<i64>,
}

pub(super) struct Vote {
    pub(super) source_user: i64,
    pub(super) username: String,
    pub(super) date: DateTime<Utc>,
}

/// GitLab approvals have no exported ID. The review and the voter identify them.
pub(super) fn source_id(review: i64, user: i64) -> String {
    format!("{review}:user:{user}")
}

pub(super) fn read(
    votes: Vec<Exported>,
    review: i64,
    users: &BTreeMap<i64, String>,
    skips: &mut Skips,
) -> Result<(Vec<Vote>, Vec<i64>)> {
    let mut ids = BTreeSet::new();
    let mut names = BTreeSet::new();
    let mut mapped = Vec::new();
    let mut unmapped = Vec::new();
    for vote in votes {
        ensure!(
            vote.user_id > 0
                && vote.merge_request_id.is_none_or(|r| r == review)
                && ids.insert(vote.user_id),
            "invalid or duplicate GitLab approval identity"
        );
        let Some(username) = users.get(&vote.user_id) else {
            unmapped.push(vote.user_id);
            let source_id = source_id(review, vote.user_id);
            skips.unsupported(
                Object::MergeRequestApprovals,
                Some(source_id),
                UNMAPPED_USER,
            );
            continue;
        };
        ensure!(
            names.insert(username),
            "two approving GitLab users map to the same local identity"
        );
        mapped.push(Vote {
            source_user: vote.user_id,
            username: username.clone(),
            date: vote.created_at,
        });
    }
    Ok((mapped, unmapped))
}

// Only supplied votes that already have a receipt require their previous mapping.
pub(super) async fn check_replay(
    db: &mut PgConnection,
    review: Uuid,
    unmapped: &[i64],
) -> Result<()> {
    if unmapped.is_empty() {
        return Ok(());
    }
    let missing: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM gitlab_review_approvals
         WHERE review_id=$1 AND source_user=ANY($2))",
    )
    .bind(review)
    .bind(unmapped)
    .fetch_one(db)
    .await?;
    ensure!(
        !missing,
        "missing user mapping for a previously imported approval"
    );
    Ok(())
}

pub(super) async fn store(db: &mut PgConnection, review: Uuid, votes: &[Vote]) -> Result<u64> {
    let mut inserted = 0;
    for v in votes {
        let result = sqlx::query(
            "INSERT INTO gitlab_review_approvals(review_id,source_user,username,approved_at)
            VALUES($1,$2,$3,$4) ON CONFLICT(review_id,source_user) DO NOTHING",
        )
        .bind(review)
        .bind(v.source_user)
        .bind(&v.username)
        .bind(v.date)
        .execute(&mut *db)
        .await
        .context("store GitLab approval with its mapped user")?;
        if result.rows_affected() == 0 {
            let unchanged: bool = sqlx::query_scalar(
                "SELECT username=$3 AND approved_at=$4 FROM gitlab_review_approvals
                WHERE review_id=$1 AND source_user=$2",
            )
            .bind(review)
            .bind(v.source_user)
            .bind(&v.username)
            .bind(v.date)
            .fetch_one(&mut *db)
            .await?;
            ensure!(
                unchanged,
                "GitLab approval or user mapping changed since import"
            );
        }
        inserted += result.rows_affected();
    }
    Ok(inserted)
}
