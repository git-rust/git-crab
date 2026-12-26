use super::{Manifest, Metadata, Snapshot, hex};
use crate::{
    import_reviews::Review,
    repository::{LIST_LIMIT, Repo},
    reviews::Revisions,
    v4::{review_changes::common_ancestor, review_versions},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

#[derive(Deserialize)]
struct Record {
    latest_merge_request_diff_id: i64,
    diff_head_sha: Option<String>,
    #[serde(default, deserialize_with = "version_ids")]
    inline_diff_ids: Option<Vec<i64>>,
    inline_diffs: Vec<Version>,
}

// The original single-version export omits the inventory. An explicit null
// means the exporter found no regular versions and must fail validation.
fn version_ids<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<Vec<i64>>, D::Error> {
    Vec::deserialize(d).map(Some)
}

#[derive(Deserialize)]
struct Version {
    id: i64,
    project_id: i64,
    merge_request_id: i64,
    diff_type: i32,
    stored_externally: bool,
    state: String,
    real_size: String,
    created_at: DateTime<Utc>,
    base_commit_sha: String,
    start_commit_sha: String,
    head_commit_sha: String,
    patch_id_sha: String,
    files_count: usize,
    files: Vec<Value>,
    commits_count: usize,
    commits: Vec<String>,
}

impl Manifest {
    pub(in crate::import_reviews) fn add_inline(
        &mut self,
        line: &[u8],
        source_project: i64,
        source_review: i64,
        review: &Review,
    ) -> Result<()> {
        let Record {
            latest_merge_request_diff_id,
            diff_head_sha,
            inline_diff_ids,
            inline_diffs,
        } = serde_json::from_slice(line).context("expected complete inline diff history")?;
        let latest = inline_diffs.last().context("missing inline diff history")?;
        ensure!(
            review.source_project.is_none() && latest.id == latest_merge_request_diff_id,
            "expected the latest inline diff of a same-project merge request"
        );
        if let Some(history) = &review.archive {
            // A deleted branch has no tip to compare. Require the complete,
            // independently recorded final diff and the original inventory.
            ensure!(
                history.state == "closed"
                    && history.merge_sha.is_none()
                    && history.squash_sha.is_none()
                    && history.metrics.merged_at.is_none()
                    && history
                        .metrics
                        .latest_closed_at
                        .is_some_and(|at| at >= latest.created_at)
                    && inline_diff_ids.is_some()
                    && history.refs.base_commit_sha.as_ref() == Some(&latest.base_commit_sha)
                    && history.refs.start_commit_sha.as_ref() == Some(&latest.start_commit_sha)
                    && history.refs.head_commit_sha.as_ref() == Some(&latest.head_commit_sha)
                    && diff_head_sha
                        .as_ref()
                        .is_none_or(|sha| sha == &latest.head_commit_sha)
                    && (review.source_sha.is_empty()
                        || review.source_sha == latest.head_commit_sha)
                    && (review.target_sha.is_empty()
                        || review.target_sha == latest.start_commit_sha),
                "incomplete or conflicting closed merge request history"
            );
        } else {
            ensure!(
                latest.start_commit_sha == review.target_sha
                    && latest.head_commit_sha == review.source_sha,
                "latest inline diff does not match the open source merge request"
            );
        }
        let expected = inline_diff_ids.unwrap_or_else(|| vec![latest_merge_request_diff_id]);
        ensure!(
            expected
                .into_iter()
                .eq(inline_diffs.iter().map(|version| version.id))
                && inline_diffs.windows(2).all(|pair| {
                    pair[0].id < pair[1].id && pair[0].created_at <= pair[1].created_at
                }),
            "missing, duplicate or unordered inline diff versions"
        );
        let mut rows = Vec::with_capacity(inline_diffs.len());
        for version in inline_diffs {
            ensure!(
                version.project_id == source_project
                    && version.merge_request_id == source_review
                    && (1..i64::MAX).contains(&version.id)
                    && version.diff_type == 1
                    && !version.stored_externally
                    && version.state == "collected"
                    && version.created_at >= review.created_at
                    && version
                        .created_at
                        .timestamp_subsec_nanos()
                        .is_multiple_of(1000)
                    && hex(&version.base_commit_sha, 40)
                    && hex(&version.start_commit_sha, 40)
                    && hex(&version.head_commit_sha, 40)
                    && hex(&version.patch_id_sha, 64),
                "invalid inline diff version {} for source merge request {source_review}",
                version.id
            );
            rows.push(Snapshot::from_inline(version)?);
        }
        self.highest = self.highest.max(latest_merge_request_diff_id);
        self.snapshots.insert(source_review, rows);
        Ok(())
    }
}

impl Snapshot {
    fn from_inline(version: Version) -> Result<Self> {
        ensure!(
            !version.files.is_empty()
                && version.files.len() == version.files_count
                && version.real_size == version.files_count.to_string()
                && !version.commits.is_empty()
                && version.commits.len() == version.commits_count
                && version.commits[0] == version.head_commit_sha
                && version.commits.iter().all(|sha| hex(sha, 40)),
            "incomplete inline diff file or commit list"
        );
        let mut blob = Vec::new();
        let mut files = Vec::new();
        for mut file in version.files {
            let diff = file.get_mut("diff").context("missing inline diff")?.take();
            let bytes = diff
                .as_str()
                .context("missing inline diff bytes")?
                .as_bytes();
            file["offset"] = json!(blob.len());
            file["size"] = json!(bytes.len());
            file["binary"] = json!(false);
            files.push(serde_json::from_value(file)?);
            blob.extend_from_slice(bytes);
        }
        ensure!(
            blob.len() as u64 <= LIST_LIMIT,
            "inline diff exceeds the blob limit"
        );
        Ok(Self {
            source_project: version.project_id,
            source_review: version.merge_request_id,
            version_id: version.id,
            created_at: version.created_at,
            base_commit_sha: version.base_commit_sha,
            start_commit_sha: version.start_commit_sha,
            head_commit_sha: version.head_commit_sha,
            blob: "inline".to_owned(),
            sha256: format!("{:x}", Sha256::digest(&blob)),
            size: blob.len() as u64,
            inline_blob: Some(blob),
            metadata: Metadata {
                state: version.state,
                real_size: version.real_size,
                patch_id_sha: Some(version.patch_id_sha),
                commits: version
                    .commits
                    .into_iter()
                    .map(|id| json!({"id": id}))
                    .collect(),
                files,
            },
        })
    }

    // Validate the persisted file bodies and commit order against their exact
    // object IDs before freezing the complete API payload in the same transaction.
    pub(super) async fn inline_commits(&self, repo: &Repo, blob: &[u8]) -> Result<Vec<Value>> {
        let branches = Revisions {
            base: self.start_commit_sha.clone(),
            head: self.head_commit_sha.clone(),
        };
        let base = common_ancestor(repo, &branches)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?;
        ensure!(
            base.as_ref() == Some(&self.base_commit_sha),
            "inline diff base does not match Git"
        );
        let patch =
            review_versions::git_patch_id(repo, &self.base_commit_sha, &self.head_commit_sha)
                .await
                .map_err(|e| anyhow::anyhow!(e.1))?;
        ensure!(
            patch == self.metadata.patch_id_sha,
            "inline diff patch ID does not match Git"
        );
        let (diffs, commits) =
            review_versions::git_detail(repo, &self.base_commit_sha, &self.head_commit_sha, false)
                .await
                .map_err(|e| anyhow::anyhow!(e.1))?;
        ensure!(
            diffs == json!(self.metadata.diffs(blob, false)?)
                && commits.iter().map(|c| &c["id"]).eq(self
                    .metadata
                    .commits
                    .iter()
                    .map(|c| &c["id"])),
            "inline diff files or commits do not match Git"
        );
        Ok(commits)
    }
}
