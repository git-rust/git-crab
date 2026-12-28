//! Preserve one manual close attested by both the CE state event and MR metrics.
use super::{Exported, Status};
use crate::import_export::{
    fingerprint,
    records::{self, Actor},
};
use crate::import_outcomes::{HistoryError, Object, Skips};
use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, Utc};
use serde::Serialize;
use serde_json::Value;
use sqlx::PgConnection;
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

#[derive(Serialize)]
pub(super) struct Closure {
    pub id: i64,
    pub author: Actor,
    pub created_at: DateTime<Utc>,
    closed_at: DateTime<Utc>,
}

// CE 19.6.2 project/import_export.yml omits the event ID, parent and
// source MR. Never downgrade a partial or malformed enriched record.
fn project_export(event: &Value) -> bool {
    event.as_object().is_some_and(|fields| fields.len() == 6)
        && event
            .get("user_id")
            .is_some_and(|user| user.is_null() || user.is_i64())
        && event["created_at"].is_string()
        && event["state"].is_string()
        && event
            .get("source_commit")
            .is_some_and(|sha| sha.is_null() || sha.is_string())
        && event["close_after_error_tracking_resolve"].is_boolean()
        && event["close_auto_resolve_prometheus_alert"].is_boolean()
}

pub(super) fn read(
    row: &Exported,
    status: &Status,
    project: i64,
    inline_audit: bool,
    users: &BTreeMap<i64, String>,
    ids: &mut BTreeSet<i64>,
    skips: &mut Skips,
) -> Result<Option<Closure>> {
    let metrics = row.metrics.as_ref();
    if metrics.is_none_or(|m| m.latest_closed_by_id.is_none())
        && row.resource_state_events.is_empty()
    {
        return Ok(None);
    }
    if !row.resource_state_events.is_empty() && row.resource_state_events.iter().all(project_export)
    {
        for _ in &row.resource_state_events {
            skips.unsupported(
                Object::MergeRequestStateEvents,
                None,
                "incomplete_provenance",
            );
        }
        return Ok(None);
    }
    let [event] = row.resource_state_events.as_slice() else {
        bail!(HistoryError::ManualClosureCount {
            review: row.id,
            count: row.resource_state_events.len(),
        });
    };
    let id = event["id"]
        .as_i64()
        .context("missing manual closure event ID")?;
    let metrics = metrics.context("missing manual closure metrics")?;
    let actor = metrics
        .latest_closed_by_id
        .context("missing manual closure actor in merge request metrics")?;
    let closed_at = metrics
        .latest_closed_at
        .context("missing manual closure timestamp")?;
    let created_at: DateTime<Utc> = serde_json::from_value(event["created_at"].clone())
        .context("invalid manual closure event time")?;
    let fork = status.source_project_id != Some(project);
    ensure!(
        status.state == "closed"
            && (!fork || inline_audit)
            && metrics.merged_at.is_none()
            && row.merge_commit_sha.is_none()
            && row.squash_commit_sha.is_none()
            && event["merge_request_id"] == row.id
            && event["state"] == "closed"
            && event["user_id"] == actor
            && actor > 0
            && event.get("issue_id") == Some(&Value::Null)
            && event["epic_id"].is_null()
            && event.get("source_commit") == Some(&Value::Null)
            && event.get("source_merge_request_id") == Some(&Value::Null)
            && event["close_after_error_tracking_resolve"] == false
            && event["close_auto_resolve_prometheus_alert"] == false
            && created_at >= row.created_at
            && closed_at >= row.created_at
            && created_at.timestamp_subsec_nanos().is_multiple_of(1000)
            && closed_at.timestamp_subsec_nanos().is_multiple_of(1000),
        "unsupported or conflicting manual closure for source merge request {}",
        row.id
    );
    ensure!(
        id > 0 && ids.insert(id),
        "invalid or duplicate manual closure event ID"
    );
    let author = records::actor(users, actor)?;
    if fork {
        // Only a strict audit can reach this point. Account for the valid event
        // without dropping the other records or staging a closure for import.
        skips.unsupported(
            Object::MergeRequestStateEvents,
            Some(id.to_string()),
            super::FORK_HISTORY,
        );
        return Ok(None);
    }
    Ok(Some(Closure {
        id,
        author,
        created_at,
        closed_at,
    }))
}

// The parent receipt is locked by the project import. Older archives can gain
// a verified event once. A replay may neither replace it nor revive a deletion.
pub(super) async fn apply(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
    review: i64,
    closure: Option<&Closure>,
) -> Result<()> {
    let prior: Option<(i64, Vec<u8>, Option<i64>)> = sqlx::query_as(
        "SELECT source_event,fingerprint,event_id FROM gitlab_review_closures
         WHERE target_project=$1 AND source_project=$2 AND source_review=$3 FOR UPDATE",
    )
    .bind(target)
    .bind(project)
    .bind(review)
    .fetch_optional(&mut *db)
    .await?;
    let Some(event) = closure else {
        ensure!(
            prior.is_none(),
            "previously imported manual closure omitted for source merge request {review}"
        );
        return Ok(());
    };
    let digest = fingerprint(event)?;
    let parent: i64 = sqlx::query_scalar(
        "SELECT r.api_id FROM gitlab_review_imports i JOIN reviews r ON r.id=i.review_id
         JOIN gitlab_review_history h ON h.review_id=r.id
         WHERE i.target_project=$1 AND i.source_project=$2 AND i.source_review=$3
           AND r.project_id=$1 AND r.imported_state='closed' AND h.closed_at=$4
         FOR UPDATE OF r",
    )
    .bind(target)
    .bind(project)
    .bind(review)
    .bind(event.closed_at)
    .fetch_optional(&mut *db)
    .await?
    .context("manual closure does not match the archived merge request")?;
    if let Some((id, previous, local)) = prior {
        ensure!(
            id == event.id && previous == digest,
            "source manual closure or mapped actor changed"
        );
        let local = local.context("imported manual closure removed locally")?;
        sqlx::query(
            "SELECT FROM resource_events e WHERE e.id=$1 AND e.review_id=$2 AND e.kind='state'
             AND e.action='closed' AND e.author=$3 AND e.created_at=$4
             AND NOT EXISTS (SELECT FROM resource_events other
                             WHERE other.review_id=$2 AND other.kind='state' AND other.id<>$1)
             FOR SHARE OF e",
        )
        .bind(local)
        .bind(parent)
        .bind(&event.author.username)
        .bind(event.created_at)
        .fetch_optional(db)
        .await?
        .context("imported manual closure changed locally")?;
        return Ok(());
    }
    let local: i64 = sqlx::query_scalar(
        "INSERT INTO resource_events(review_id,kind,action,author,created_at)
         SELECT $1,'state','closed',$2,$3
         WHERE NOT EXISTS (SELECT FROM resource_events WHERE review_id=$1 AND kind='state')
         RETURNING id",
    )
    .bind(parent)
    .bind(&event.author.username)
    .bind(event.created_at)
    .fetch_optional(&mut *db)
    .await?
    .context("manual closure conflicts with existing state history")?;
    sqlx::query("INSERT INTO gitlab_review_closures(target_project,source_project,source_review,source_event,fingerprint,event_id)
                 VALUES($1,$2,$3,$4,$5,$6)")
        .bind(target).bind(project).bind(review).bind(event.id).bind(digest).bind(local)
        .execute(db).await.context("store unique manual closure receipt")?;
    Ok(())
}
