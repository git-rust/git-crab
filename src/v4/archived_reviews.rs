use super::{Page, history, review_changes};
use crate::{
    access::{WebError, WebResult, internal},
    repository::{LIST_LIMIT, Repo},
    reviews::Revisions,
};
use anyhow::{Result, ensure};
use axum::http::StatusCode;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

#[derive(Default, Deserialize, Serialize)]
pub(crate) struct DiffRefs {
    pub base_commit_sha: Option<String>,
    pub start_commit_sha: Option<String>,
    pub head_commit_sha: Option<String>,
}
#[derive(Default, Deserialize, Serialize)]
pub(crate) struct Metrics {
    pub latest_closed_at: Option<DateTime<Utc>>,
    #[serde(skip_serializing)]
    pub latest_closed_by_id: Option<i64>,
    pub merged_at: Option<DateTime<Utc>>,
}
#[derive(Serialize)]
pub(crate) struct Source {
    pub state: String,
    pub refs: DiffRefs,
    pub merge_sha: Option<String>,
    pub squash_sha: Option<String>,
    pub metrics: Metrics,
}
impl Source {
    pub fn normalize(&mut self) -> Result<()> {
        for sha in [
            &mut self.refs.base_commit_sha,
            &mut self.refs.start_commit_sha,
            &mut self.refs.head_commit_sha,
            &mut self.merge_sha,
            &mut self.squash_sha,
        ]
        .into_iter()
        .flatten()
        {
            ensure!(
                sha.len() == 40 && sha.bytes().all(|b| b.is_ascii_hexdigit()),
                "invalid historical commit SHA"
            );
            sha.make_ascii_lowercase();
        }
        Ok(())
    }
}

#[derive(sqlx::FromRow, Serialize)]
pub(crate) struct Historical {
    pub state: String,
    #[serde(skip)]
    pub closure_event_id: Option<i64>,
    pub base_sha: Option<String>,
    pub start_sha: Option<String>,
    pub head_sha: Option<String>,
    pub merge_sha: Option<String>,
    pub squash_sha: Option<String>,
    pub closed_at: Option<DateTime<Utc>>,
    pub merged_at: Option<DateTime<Utc>>,
    pub has_patch: bool,
    pub has_commits: bool,
}
impl Historical {
    pub fn state(&self) -> &'static str {
        if self.state == "merged" {
            "merged"
        } else {
            "closed"
        }
    }
    pub fn revisions(&self) -> Option<Revisions> {
        Some(Revisions {
            base: self.start_sha.clone()?,
            head: self.head_sha.clone()?,
        })
    }
}
pub(crate) fn immutable() -> WebError {
    WebError(
        StatusCode::CONFLICT,
        "Imported historical review is read-only",
    )
}
pub(crate) async fn get(db: &PgPool, id: Uuid) -> WebResult<Option<Historical>> {
    sqlx::query_as("SELECT r.imported_state AS state,h.base_sha,h.start_sha,h.head_sha,h.merge_sha,h.squash_sha,h.closed_at,h.merged_at,
        h.patch IS NOT NULL AS has_patch,h.commits IS NOT NULL AS has_commits,
        (SELECT e.id FROM resource_events e JOIN gitlab_review_closures c ON c.event_id=e.id
         JOIN gitlab_review_imports i USING(target_project,source_project,source_review)
         WHERE e.review_id=r.api_id AND e.kind='state' AND e.action='closed'
           AND i.review_id=r.id AND i.target_project=r.project_id) AS closure_event_id
        FROM gitlab_review_history h JOIN reviews r ON r.id=h.review_id WHERE r.id=$1")
        .bind(id).fetch_optional(db).await.map_err(internal)
}
pub(crate) async fn bytes(db: &PgPool, id: Uuid) -> WebResult<Option<Vec<u8>>> {
    sqlx::query_scalar("SELECT patch FROM gitlab_review_history WHERE review_id=$1")
        .bind(id)
        .fetch_one(db)
        .await
        .map_err(internal)
}
pub(crate) fn patch_only(bytes: &[u8]) -> WebResult<&[u8]> {
    if bytes.is_empty() {
        return Ok(bytes);
    }
    bytes
        .windows(2)
        .position(|b| b == [0, 0])
        .map(|i| &bytes[i + 2..])
        .ok_or_else(|| internal("invalid historical diff"))
}
pub(super) async fn commits(db: &PgPool, id: Uuid) -> WebResult<Vec<Value>> {
    let rows: Option<sqlx::types::Json<Vec<Value>>> =
        sqlx::query_scalar("SELECT commits FROM gitlab_review_history WHERE review_id=$1")
            .bind(id)
            .fetch_one(db)
            .await
            .map_err(internal)?;
    rows.map(|v| v.0).ok_or(WebError(
        StatusCode::CONFLICT,
        "Historical commits unavailable in this snapshot",
    ))
}

pub(crate) async fn reachable(repo: &Repo, sha: &str) -> WebResult<bool> {
    if repo.output(&["cat-file", "-t", sha], 128).await?.as_deref() != Some(b"commit\n") {
        return Ok(false);
    }
    Ok(!repo
        .read(
            &[
                "for-each-ref",
                "--count=1",
                "--format=%(refname)",
                "--contains",
                sha,
                "refs/heads",
                "refs/tags",
            ],
            4096,
        )
        .await?
        .is_empty())
}

async fn snapshot(
    target: &Repo,
    source: Option<&Repo>,
    refs: &DiffRefs,
) -> WebResult<(Option<Vec<u8>>, Option<Vec<Value>>)> {
    let (Some(base), Some(start), Some(head)) = (
        &refs.base_commit_sha,
        &refs.start_commit_sha,
        &refs.head_commit_sha,
    ) else {
        return Ok((None, None));
    };
    if !reachable(target, start).await? {
        return Ok((None, None));
    }
    // Historical data is eligible only through public Git refs in the authorized projects.
    let (_stage, scratch);
    let repo = if reachable(target, head).await? {
        target
    } else if let Some(source) = source
        && reachable(source, head).await?
    {
        let (stage, path) = super::compare::comparison_view(source, target).await?;
        _stage = stage;
        scratch = Repo::for_import(target.id, path, target.actor.clone());
        &scratch
    } else {
        return Ok((None, None));
    };
    let tips = Revisions {
        base: start.clone(),
        head: head.clone(),
    };
    if review_changes::common_ancestor(repo, &tips).await?.as_ref() != Some(base) {
        return Ok((None, None));
    }
    let patch = match review_changes::file_patch(repo, Some(base), head, true).await {
        Ok(bytes) => Some(bytes),
        Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => None,
        Err(e) => return Err(e),
    };
    let mut items = Vec::new();
    let mut size = 0;
    for number in 1..=5 {
        let page = Page { number, size: 100 };
        let chunk = history::page_for(
            repo,
            &history::Revisions::Ref(format!("{start}..{head}")),
            &Default::default(),
            &page,
        )
        .await;
        let (rows, total) = match chunk {
            Ok(v) => v,
            Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => break,
            Err(e) => return Err(e),
        };
        if total > 500 {
            break;
        }
        size += serde_json::to_vec(&rows).map_err(internal)?.len();
        if size > LIST_LIMIT as usize {
            break;
        }
        items.extend(rows);
        if items.len() as u64 == total {
            return Ok((patch, Some(items)));
        }
    }
    Ok((patch, None))
}
pub(crate) async fn store(
    db: &mut PgConnection,
    repo: &Repo,
    id: Uuid,
    h: &Source,
    source: Option<&Repo>,
) -> Result<bool> {
    let (patch, commits) = snapshot(repo, source, &h.refs)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let complete = patch.is_some() && commits.is_some();
    sqlx::query("INSERT INTO gitlab_review_history(review_id,base_sha,start_sha,head_sha,merge_sha,squash_sha,closed_at,merged_at,patch,commits)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)")
        .bind(id).bind(&h.refs.base_commit_sha).bind(&h.refs.start_commit_sha).bind(&h.refs.head_commit_sha)
        .bind(&h.merge_sha).bind(&h.squash_sha).bind(h.metrics.latest_closed_at).bind(h.metrics.merged_at)
        .bind(patch).bind(commits.map(sqlx::types::Json)).execute(db).await?;
    Ok(complete)
}

pub(crate) async fn incomplete(db: &mut PgConnection, id: Uuid) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT patch IS NULL OR commits IS NULL FROM gitlab_review_history WHERE review_id=$1",
    )
    .bind(id)
    .fetch_one(db)
    .await?)
}

pub(crate) async fn backfill(
    db: &mut PgConnection,
    target: &Repo,
    id: Uuid,
    h: &Source,
    source: Option<&Repo>,
) -> Result<bool> {
    let (patch, commits) = snapshot(target, source, &h.refs)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let updated=sqlx::query(
        "UPDATE gitlab_review_history SET patch=COALESCE(patch,$2), commits=COALESCE(commits,$3)
         WHERE review_id=$1 AND ((patch IS NULL AND $2::bytea IS NOT NULL) OR (commits IS NULL AND $3::jsonb IS NOT NULL))"
    ).bind(id).bind(patch).bind(commits.map(sqlx::types::Json)).execute(db).await?;
    Ok(updated.rows_affected() != 0)
}
