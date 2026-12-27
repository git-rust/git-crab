mod inline;

use crate::{import_export, repository::LIST_LIMIT, v4::archived_reviews};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, types::Json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::OpenOptions,
    io::Read,
    os::unix::fs::OpenOptionsExt,
    path::{Component, Path, PathBuf},
};
use uuid::Uuid;

#[derive(Deserialize, Serialize)]
pub(crate) struct Metadata {
    pub(crate) state: String,
    pub(crate) real_size: String,
    pub(crate) patch_id_sha: Option<String>,
    pub(crate) commits: Vec<Value>,
    files: Vec<Slice>,
}

#[derive(Deserialize, Serialize)]
struct Slice {
    offset: usize,
    size: usize,
    binary: bool,
    old_path: String,
    new_path: String,
    a_mode: String,
    b_mode: String,
    new_file: bool,
    renamed_file: bool,
    deleted_file: bool,
    collapsed: bool,
    too_large: bool,
    generated_file: Option<bool>,
}

impl Metadata {
    pub(crate) fn diffs(&self, blob: &[u8], unidiff: bool) -> Result<Vec<Value>> {
        self.files
            .iter()
            .map(|file| file.render(blob, unidiff))
            .collect()
    }
}

impl Slice {
    fn render(&self, blob: &[u8], unidiff: bool) -> Result<Value> {
        let end = self
            .offset
            .checked_add(self.size)
            .context("invalid diff slice")?;
        let mut bytes = blob
            .get(self.offset..end)
            .context("diff slice outside its blob")?;
        let decoded;
        if self.too_large {
            bytes = &[];
        } else if self.binary
            && let Ok(value) = STANDARD.decode(bytes)
        {
            decoded = value;
            bytes = &decoded;
        }
        let diff = String::from_utf8_lossy(bytes);
        let diff = if unidiff
            && !self.binary
            && !diff.starts_with("Binary files ")
            && !diff.trim().is_empty()
        {
            let old = if self.new_file {
                "/dev/null".to_owned()
            } else {
                format!("a/{}", self.old_path)
            };
            let new = if self.deleted_file {
                "/dev/null".to_owned()
            } else {
                format!("b/{}", self.new_path)
            };
            format!("--- {old}\n+++ {new}\n{diff}")
        } else {
            diff.into_owned()
        };
        Ok(json!({
            "diff": diff, "old_path": self.old_path, "new_path": self.new_path,
            "a_mode": self.a_mode, "b_mode": self.b_mode, "new_file": self.new_file,
            "renamed_file": self.renamed_file, "deleted_file": self.deleted_file,
            "collapsed": self.collapsed, "too_large": self.too_large,
            "generated_file": self.generated_file,
        }))
    }
}

#[derive(Deserialize, Serialize)]
pub(super) struct Snapshot {
    source_project: i64,
    source_review: i64,
    version_id: i64,
    created_at: DateTime<Utc>,
    base_commit_sha: String,
    start_commit_sha: String,
    head_commit_sha: String,
    blob: String,
    #[serde(skip)]
    inline_blob: Option<Vec<u8>>,
    sha256: String,
    size: u64,
    metadata: Metadata,
}

impl Snapshot {
    fn take_blob(&mut self, directory: &Path) -> Result<Vec<u8>> {
        let blob = if let Some(bytes) = self.inline_blob.take() {
            bytes
        } else {
            let path = directory.join(&self.blob);
            let file = OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
                .open(&path)
                .with_context(|| format!("open external diff blob {}", path.display()))?;
            let info = file.metadata()?;
            ensure!(
                info.is_file() && info.len() == self.size,
                "external diff blob size or file type changed"
            );
            let mut blob = Vec::new();
            file.take(self.size + 1).read_to_end(&mut blob)?;
            blob
        };
        let digest = Sha256::digest(&blob);
        ensure!(
            blob.len() as u64 == self.size
                && format!("{digest:x}").eq_ignore_ascii_case(&self.sha256),
            "external diff blob checksum mismatch"
        );
        Ok(blob)
    }
}

#[derive(Default)]
pub(super) struct Manifest {
    directory: PathBuf,
    snapshots: BTreeMap<i64, Vec<Snapshot>>,
    highest: i64,
}

fn hex(value: &str, len: usize) -> bool {
    value.len() == len && value.bytes().all(|b| b.is_ascii_hexdigit())
}

impl Manifest {
    pub(super) fn read(path: &Path, source: i64) -> Result<Self> {
        let mut manifest = Self {
            directory: path
                .parent()
                .context("external diff manifest has no parent directory")?
                .to_path_buf(),
            snapshots: BTreeMap::new(),
            highest: 0,
        };
        let mut ids = BTreeSet::new();
        import_export::read_rows(path, |line, _| {
            let row: Snapshot = serde_json::from_slice(line)?;
            ensure!(
                row.source_project == source && row.source_review > 0,
                "external diff belongs to a different source project or invalid review"
            );
            ensure!(
                (1..i64::MAX).contains(&row.version_id) && ids.insert(row.version_id),
                "invalid or duplicate external diff version ID"
            );
            ensure!(
                [
                    &row.base_commit_sha,
                    &row.start_commit_sha,
                    &row.head_commit_sha
                ]
                .into_iter()
                .all(|sha| hex(sha, 40)),
                "invalid external diff commit SHA"
            );
            let mut filename = Path::new(&row.blob).components();
            ensure!(
                matches!(filename.next(), Some(Component::Normal(_))) && filename.next().is_none(),
                "external diff blob must name a sibling file"
            );
            ensure!(
                hex(&row.sha256, 64) && row.size <= LIST_LIMIT,
                "invalid external diff blob digest or size"
            );
            ensure!(
                row.metadata
                    .patch_id_sha
                    .as_ref()
                    .is_none_or(|sha| hex(sha, 64)),
                "invalid external patch ID"
            );
            ensure!(
                row.metadata
                    .commits
                    .iter()
                    .all(|commit| commit["id"].as_str().is_some_and(|sha| hex(sha, 40))),
                "invalid external diff commit list"
            );
            let mut offset = 0;
            for file in &row.metadata.files {
                ensure!(
                    file.offset == offset,
                    "external diff file slices are not contiguous"
                );
                offset = offset
                    .checked_add(file.size)
                    .context("external diff slice overflow")?;
            }
            ensure!(
                offset as u64 == row.size,
                "external diff slices do not cover the blob"
            );
            manifest.highest = manifest.highest.max(row.version_id);
            manifest
                .snapshots
                .entry(row.source_review)
                .or_default()
                .push(row);
            Ok(())
        })?;
        Ok(manifest)
    }

    pub(super) fn check_external_reviews(&self, rows: &BTreeMap<i64, super::Review>) -> Result<()> {
        for (id, versions) in &self.snapshots {
            let review = rows
                .get(id)
                .context("external diff references a merge request missing from this import")?;
            if let Some(latest) = review.latest_diff {
                ensure!(
                    versions.iter().map(|v| v.version_id).max() == Some(latest),
                    "external diff manifest does not match the declared latest version for merge request {id}"
                );
            }
        }
        Ok(())
    }

    pub(super) fn reviews(&self) -> impl Iterator<Item = &i64> {
        self.snapshots.keys()
    }

    pub(super) fn version_ids(&self, review: i64) -> Vec<i64> {
        self.snapshots
            .get(&review)
            .into_iter()
            .flatten()
            .map(|v| v.version_id)
            .collect()
    }

    pub(super) fn has_inline(&self, source_review: i64) -> bool {
        self.snapshots
            .get(&source_review)
            .and_then(|rows| rows.first())
            .is_some_and(|row| row.inline_blob.is_some())
    }

    pub(super) async fn store(
        &mut self,
        db: &mut PgConnection,
        source_review: i64,
        review: Uuid,
        repo: &crate::repository::Repo,
        archived: bool,
    ) -> Result<usize> {
        let mut imported = 0;
        let inline = self.has_inline(source_review);
        let rows = self.snapshots.remove(&source_review).unwrap_or_default();
        if inline && archived {
            // Apply the archive visibility boundary to every version. A dangling
            // object or a private review ref cannot authorize a historical patch.
            let mut verified = BTreeSet::new();
            for row in &rows {
                for sha in [&row.start_commit_sha, &row.head_commit_sha] {
                    if verified.insert(sha) {
                        ensure!(
                            archived_reviews::reachable(repo, sha)
                                .await
                                .map_err(|e| anyhow::anyhow!(e.1))?,
                            "closed review diff version {} is not reachable through project branches or tags",
                            row.version_id
                        );
                    }
                }
            }
            ensure!(
                !archived_reviews::incomplete(db, review).await?,
                "closed review requires a complete archived patch and commit list"
            );
        }
        if inline {
            // Compare the entire imported set under the version table lock.
            // New pushes on GitCrab have no import receipt and remain independent.
            let previous: Vec<i64> = sqlx::query_scalar(
                "SELECT v.id FROM review_diff_versions v
                 JOIN gitlab_review_external_diffs d ON d.version_id=v.id
                 WHERE v.review_id=$1 ORDER BY v.id",
            )
            .bind(review)
            .fetch_all(&mut *db)
            .await?;
            ensure!(
                previous.is_empty()
                    || previous
                        .into_iter()
                        .eq(rows.iter().map(|row| row.version_id)),
                "the imported inline diff version set changed"
            );
        }
        for mut row in rows {
            let blob = row.take_blob(&self.directory)?;
            let digest = Sha256::digest(&blob);
            let fingerprint = import_export::fingerprint(&row)?;
            if inline {
                row.metadata.commits = row
                    .inline_commits(repo, &blob)
                    .await
                    .with_context(|| format!("verify inline diff version {}", row.version_id))?;
            }
            let prior: Option<(Uuid, Option<Vec<u8>>)> = sqlx::query_as(
                "SELECT v.review_id,d.fingerprint FROM review_diff_versions v
                 LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id WHERE v.id=$1",
            )
            .bind(row.version_id)
            .fetch_optional(&mut *db)
            .await?;
            if let Some((owner, previous)) = prior {
                ensure!(
                    owner == review && previous.as_ref() == Some(&fingerprint),
                    "diff version {} changed or its ID is already used",
                    row.version_id
                );
                continue;
            }
            sqlx::query(
                "INSERT INTO review_diff_versions
                (id,review_id,event_id,base_commit_sha,start_commit_sha,head_commit_sha,created_at)
                OVERRIDING SYSTEM VALUE VALUES($1,$2,$3,$4,$5,$6,$7)",
            )
            .bind(row.version_id)
            .bind(review)
            .bind(Uuid::new_v4())
            .bind(&row.base_commit_sha)
            .bind(&row.start_commit_sha)
            .bind(&row.head_commit_sha)
            .bind(row.created_at)
            .execute(&mut *db)
            .await?;
            sqlx::query("INSERT INTO gitlab_review_external_diffs(version_id,fingerprint,sha256,blob,metadata) VALUES($1,$2,$3,$4,$5)")
                .bind(row.version_id).bind(fingerprint).bind(digest.as_slice()).bind(blob).bind(Json(&row.metadata))
                .execute(&mut *db).await?;
            imported += 1;
        }
        Ok(imported)
    }

    pub(super) async fn lock_versions(&self, db: &mut PgConnection) -> Result<()> {
        if self.highest > 0 {
            // Take the normal insert locks in preview order before excluding version writers.
            sqlx::query("LOCK TABLE reviews, review_comments IN ROW EXCLUSIVE MODE")
                .execute(&mut *db)
                .await?;
            // Version creation obtains its table lock before taking an identity value.
            sqlx::query("LOCK TABLE review_diff_versions IN SHARE ROW EXCLUSIVE MODE")
                .execute(db)
                .await?;
        }
        Ok(())
    }

    pub(super) async fn advance_sequence(&self, db: &mut PgConnection) -> Result<()> {
        if self.highest > 0 {
            let (last, called): (i64, bool) =
                sqlx::query_as("SELECT last_value,is_called FROM review_diff_versions_id_seq")
                    .fetch_one(&mut *db)
                    .await?;
            let next = last
                .checked_add(i64::from(called))
                .context("review diff version ID sequence exhausted")?;
            if next <= self.highest {
                let restart = self.highest + 1;
                sqlx::query(&format!(
                    "ALTER SEQUENCE review_diff_versions_id_seq RESTART WITH {restart}"
                ))
                .execute(db)
                .await?;
            }
        }
        Ok(())
    }
}

#[derive(sqlx::FromRow)]
struct StoredVersion {
    fingerprint: Vec<u8>,
    sha256: Vec<u8>,
    blob: Vec<u8>,
    metadata: Value,
    base_commit_sha: String,
    start_commit_sha: String,
    head_commit_sha: String,
    created_at: DateTime<Utc>,
}

impl Manifest {
    pub(super) fn include_external(&mut self, path: &Path, project: i64) -> Result<()> {
        let other = Self::read(path, project)?;
        self.directory = other.directory;
        for (review, versions) in other.snapshots {
            ensure!(
                self.snapshots.insert(review, versions).is_none(),
                "multiple diff sources for the same merge request"
            );
        }
        Ok(())
    }

    /// Check the source inventory and blobs even before the first receipt.
    /// Only imported versions count when comparing with a live review.
    pub(super) async fn problem(
        &mut self,
        db: &mut PgConnection,
        source: i64,
        latest: Option<i64>,
        imported: Option<(Uuid, &[i64])>,
    ) -> Result<Option<&'static str>> {
        let mut versions = self.snapshots.remove(&source).unwrap_or_default();
        versions.sort_by_key(|v| v.version_id);
        if versions.is_empty()
            && (latest.is_some() || imported.is_some_and(|(_, ids)| !ids.is_empty()))
        {
            return Ok(Some("missing_diff_manifest"));
        }
        if imported.is_some_and(|(_, ids)| {
            !versions
                .iter()
                .map(|v| v.version_id)
                .eq(ids.iter().copied())
        }) || latest.is_some_and(|id| versions.last().is_none_or(|v| v.version_id != id))
        {
            return Ok(Some("diff_version_set_differs"));
        }
        for mut version in versions {
            let inline = version.inline_blob.is_some();
            let Ok(bytes) = version.take_blob(&self.directory) else {
                return Ok(Some("missing_or_invalid_external_diff_blob"));
            };
            let Some((review, _)) = imported else {
                continue;
            };
            // Keep at most one external blob in memory, even for long-lived reviews.
            let stored: Option<StoredVersion> = sqlx::query_as(
                "SELECT d.fingerprint,d.sha256,d.blob,d.metadata,v.base_commit_sha,
                        v.start_commit_sha,v.head_commit_sha,v.created_at
                 FROM review_diff_versions v JOIN gitlab_review_external_diffs d ON d.version_id=v.id
                 WHERE v.review_id=$1 AND v.id=$2",
            ).bind(review).bind(version.version_id).fetch_optional(&mut *db).await?;
            let Some(mut stored) = stored else {
                return Ok(Some("missing_diff_version"));
            };
            if inline {
                // Inline Git commits are enriched on import. The exported IDs and
                // their order remain authoritative.
                if let Some(commits) = stored.metadata["commits"].as_array_mut() {
                    for commit in commits {
                        *commit = json!({"id":commit["id"]});
                    }
                }
            }
            if stored.fingerprint != import_export::fingerprint(&version)?
                || stored.created_at != version.created_at
                || stored.base_commit_sha != version.base_commit_sha
                || stored.start_commit_sha != version.start_commit_sha
                || stored.head_commit_sha != version.head_commit_sha
                || stored.sha256 != Sha256::digest(&bytes).as_slice()
                || stored.blob != bytes
                || stored.metadata != serde_json::to_value(&version.metadata)?
            {
                return Ok(Some("diff_version_content_differs"));
            }
        }
        Ok(None)
    }
}

#[test]
fn empty_external_diff_preserves_rename_without_a_patch() -> Result<()> {
    use std::fs;

    let dir = tempfile::tempdir()?;
    let path = dir.path().join("external-diffs.ndjson");
    let row = json!({
        "source_project": 8, "source_review": 62, "version_id": 99,
        "created_at": "2026-01-02T03:04:05Z", "base_commit_sha": "a".repeat(40),
        "start_commit_sha": "a".repeat(40), "head_commit_sha": "b".repeat(40),
        "blob": "external-diff-99.bin", "size": 0, "sha256": format!("{:x}", Sha256::digest(b"")),
        "metadata": {
            "state": "collected", "real_size": "1", "commits": [{"id": "b".repeat(40)}],
            "files": [{
                "offset": 0, "size": 0, "binary": false,
                "old_path": "old.txt", "new_path": "new.txt",
                "a_mode": "100644", "b_mode": "100644", "new_file": false, "renamed_file": true,
                "deleted_file": false, "collapsed": false, "too_large": false,
                "generated_file": false
            }]
        }
    });
    fs::write(&path, format!("{row}\n"))?;
    let mut manifest = Manifest::read(&path, 8)?;
    let snapshot = &mut manifest.snapshots.get_mut(&62).unwrap()[0];
    assert!(snapshot.take_blob(&manifest.directory).is_err());
    fs::write(dir.path().join("external-diff-99.bin"), b"")?;
    let blob = snapshot.take_blob(&manifest.directory)?;
    assert!(blob.is_empty());
    for unidiff in [false, true] {
        let files = snapshot.metadata.diffs(&blob, unidiff)?;
        assert_eq!(files.len(), 1);
        assert_eq!(files[0]["diff"], "");
        assert_eq!(files[0]["renamed_file"], true);
        assert_eq!(files[0]["old_path"], "old.txt");
        assert_eq!(files[0]["new_path"], "new.txt");
    }
    Ok(())
}
