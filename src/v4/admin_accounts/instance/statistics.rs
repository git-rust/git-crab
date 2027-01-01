//! Data for GitLab CE's StatisticsPanelApp and instance overview.
use super::admin_transaction;
use crate::{
    App,
    access::{WebResult, internal},
};
use axum::{
    Json,
    extract::State,
    http::{HeaderMap, header},
    response::{IntoResponse, Response},
};
use serde_json::Value;
use sqlx::PgConnection;
use std::collections::BTreeMap;

// CE returns delimited strings, including "0" for an empty counter.
fn delimited(n: i64) -> String {
    if n < 1000 {
        return n.to_string();
    }
    format!("{},{:03}", delimited(n / 1000), n % 1000)
}

pub(in crate::v4::admin_accounts) async fn counts(
    conn: &mut PgConnection,
    details: bool,
) -> WebResult<BTreeMap<String, String>> {
    let mut sql = String::from(
        "SELECT 'projects', count(*) FROM forge_projects WHERE ready
         UNION ALL SELECT 'users', count(*) FROM accounts
         UNION ALL SELECT 'groups', count(*) FROM namespaces WHERE kind='group'",
    );
    if details {
        sql.push_str(
            " UNION ALL SELECT 'active_users', count(*) FROM accounts WHERE NOT blocked
              UNION ALL SELECT 'forks', count(*) FROM project_forks
              UNION ALL SELECT 'issues', count(*) FROM issues
              UNION ALL SELECT 'merge_requests', count(*) FROM reviews
              UNION ALL SELECT 'notes', (SELECT count(*) FROM issue_notes)
                + (SELECT count(*) FROM review_comments) + (SELECT count(*) FROM commit_comments)
                + (SELECT count(*) FROM wiki_notes)
              UNION ALL SELECT 'snippets', count(*) FROM snippets
              UNION ALL SELECT 'ssh_keys', count(*) FROM ssh_keys
              UNION ALL SELECT 'milestones', count(*) FROM project_milestones",
        );
    }
    let rows: Vec<(String, i64)> = sqlx::query_as(&sql)
        .fetch_all(conn)
        .await
        .map_err(internal)?;
    Ok(rows
        .into_iter()
        .map(|(name, n)| (name, delimited(n)))
        .collect())
}

pub(super) async fn application(State(app): State<App>, headers: HeaderMap) -> WebResult<Response> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let result = counts(&mut tx, true).await?;
    tx.commit().await.map_err(internal)?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(result)).into_response())
}

// Preserve access to the recent changes formerly embedded in the dashboard.
// Only immutable actor IDs, field names and action metadata are recorded.
pub(super) async fn audit_events(
    State(app): State<App>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let events: Vec<Value> = sqlx::query_scalar(
        "SELECT jsonb_build_object(
            'id', id, 'author_id', actor_id, 'author_name', actor,
            'entity_type', CASE WHEN subject_id IS NULL THEN 'Gitlab::CurrentSettings' ELSE 'User' END,
            'entity_id', subject_id, 'created_at', created_at,
            'details', jsonb_build_object('custom_message', action, 'fields', fields))
         FROM instance_admin_events ORDER BY id DESC LIMIT 25",
    )
    .fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(events)).into_response())
}
