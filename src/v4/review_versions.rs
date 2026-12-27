use super::{
    Page, Pagination, merge_requests::revision_context_for_project, readable_repository,
    review_changes,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
    import_reviews::external_diffs::Metadata,
    repository::{LIST_LIMIT, Repo},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::types::Json as SqlJson;
use uuid::Uuid;

#[derive(sqlx::FromRow)]
struct Version {
    id: i64,
    created_at: DateTime<Utc>,
    base_commit_sha: String,
    start_commit_sha: String,
    head_commit_sha: String,
    external_metadata: Option<SqlJson<Metadata>>,
}

const VERSION: &str =
    "SELECT v.id,v.created_at,v.base_commit_sha,v.start_commit_sha,v.head_commit_sha,
    d.metadata AS external_metadata FROM review_diff_versions v
    LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id WHERE v.review_id=$1";

impl Version {
    async fn summary(&self, repo: &Repo, merge_request_id: i64) -> WebResult<Value> {
        if let Some(SqlJson(source)) = &self.external_metadata {
            return Ok(self.summary_value(
                merge_request_id,
                source.patch_id_sha.as_deref(),
                &source.real_size,
                &source.state,
            ));
        }
        let paths = repo
            .read(
                &[
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--find-renames",
                    "--name-only",
                    "-z",
                    &self.base_commit_sha,
                    &self.head_commit_sha,
                    "--",
                ],
                LIST_LIMIT,
            )
            .await?;
        let patch_id = match git_patch_id(repo, &self.base_commit_sha, &self.head_commit_sha).await
        {
            Ok(id) => id,
            Err(error) if error.0 == axum::http::StatusCode::PAYLOAD_TOO_LARGE => None,
            Err(error) => return Err(error),
        };
        let size = paths.iter().filter(|byte| **byte == 0).count().to_string();
        Ok(self.summary_value(merge_request_id, patch_id.as_deref(), &size, "collected"))
    }

    fn summary_value(
        &self,
        merge_request_id: i64,
        patch_id: Option<&str>,
        size: &str,
        state: &str,
    ) -> Value {
        json!({
            "id": self.id,
            "created_at": self.created_at,
            "merge_request_id": merge_request_id,
            "base_commit_sha": self.base_commit_sha,
            "start_commit_sha": self.start_commit_sha,
            "head_commit_sha": self.head_commit_sha,
            "patch_id_sha": patch_id,
            "real_size": size,
            "state": state,
        })
    }
}

// Gitaly's whole-diff ID hashes the normalized patch in path order.
fn patch_id(patch: &[u8]) -> WebResult<Option<String>> {
    let mut hash = Sha256::new();
    let mut index = None;
    let mut binary = false;
    for line in patch.split_inclusive(|byte| *byte == b'\n') {
        if line.starts_with(b"diff ") {
            index = None;
            binary = false;
        }
        if binary || line.starts_with(b"@@ -") {
            continue;
        }
        if let Some(oids) = line.strip_prefix(b"index ") {
            index = oids.split(|byte| byte.is_ascii_whitespace()).next();
        } else if line.starts_with(b"Binary files") || line.starts_with(b"GIT binary patch") {
            let oids = index.ok_or_else(|| internal("missing binary diff index"))?;
            let mut fields = oids.splitn(2, |byte| *byte == b'.');
            let before = fields.next().unwrap_or_default();
            let after = fields
                .next()
                .and_then(|value| value.strip_prefix(b"."))
                .ok_or_else(|| internal("invalid binary diff index"))?;
            hash.update(before);
            hash.update(after);
            binary = true;
        } else {
            hash.update(line);
        }
    }
    Ok((!patch.is_empty()).then(|| format!("{:x}", hash.finalize())))
}

async fn context(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    iid: i64,
) -> WebResult<(Repo, Uuid, i64)> {
    super::identify_v4(&app.db, headers).await?;
    let (project, repo) = readable_repository(app, headers, id).await?;
    let (repo, review, _) = revision_context_for_project(app, project.id, repo, iid).await?;
    let api_id = sqlx::query_scalar("SELECT api_id FROM reviews WHERE id=$1")
        .bind(review)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    Ok((repo, review, api_id))
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let (repo, review, api_id) = context(&app, &headers, &id, iid).await?;
    let page = pagination.validate()?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let total: i64 =
        sqlx::query_scalar("SELECT count(*) FROM review_diff_versions WHERE review_id=$1")
            .bind(review)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    const ORDER: &str = include_str!("../reviews/version_order.sql");
    let rows: Vec<Version> = sqlx::query_as(&format!("{VERSION} {ORDER} LIMIT $2 OFFSET $3"))
        .bind(review)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut versions = Vec::with_capacity(rows.len());
    for row in rows {
        versions.push(row.summary(&repo, api_id).await?);
    }
    page.response(&app.origin, &uri, versions, total as u64)
}

#[derive(Deserialize)]
pub(super) struct DetailQuery {
    #[serde(default, deserialize_with = "super::boolean")]
    unidiff: bool,
}

pub(super) async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, version)): Path<(String, i64, i64)>,
    Query(query): Query<DetailQuery>,
) -> WebResult<Json<Value>> {
    let (repo, review, api_id) = context(&app, &headers, &id, iid).await?;
    let row: Version = sqlx::query_as(&format!("{VERSION} AND v.id=$2"))
        .bind(review)
        .bind(version)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if let Some(SqlJson(source)) = &row.external_metadata {
        let blob: Vec<u8> =
            sqlx::query_scalar("SELECT blob FROM gitlab_review_external_diffs WHERE version_id=$1")
                .bind(row.id)
                .fetch_optional(&app.db)
                .await
                .map_err(internal)?
                .ok_or_else(missing)?;
        let mut commits = source.commits.clone();
        if let Some(url) = &repo.project_url {
            for commit in &mut commits {
                let sha = commit["id"]
                    .as_str()
                    .ok_or_else(|| internal("missing imported diff commit ID"))?;
                commit["web_url"] = json!(format!("{url}/-/commit/{sha}"));
            }
        }
        let mut result = row.summary(&repo, api_id).await?;
        result["commits"] = Value::Array(commits);
        result["diffs"] = json!(source.diffs(&blob, query.unidiff).map_err(internal)?);
        return Ok(Json(result));
    }
    let (diffs, commits) = git_detail(
        &repo,
        &row.base_commit_sha,
        &row.head_commit_sha,
        query.unidiff,
    )
    .await?;
    let mut result = row.summary(&repo, api_id).await?;
    result["commits"] = Value::Array(commits);
    result["diffs"] = diffs;
    Ok(Json(result))
}

pub(crate) async fn git_detail(
    repo: &Repo,
    base: &str,
    head: &str,
    unidiff: bool,
) -> WebResult<(Value, Vec<Value>)> {
    let bytes = review_changes::file_patch(repo, Some(base), head, true).await?;
    let (diffs, _) = review_changes::diff_page(
        &bytes,
        &Page {
            number: 1,
            size: u32::MAX,
        },
        unidiff,
    )?;
    let mut commits = super::refs::range_commits(repo, base, head).await?;
    commits.reverse();
    Ok((json!(diffs), commits))
}

pub(crate) async fn git_patch_id(repo: &Repo, base: &str, head: &str) -> WebResult<Option<String>> {
    patch_id(&review_changes::file_patch(repo, Some(base), head, false).await?)
}
