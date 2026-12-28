//! A CE lock is per artifact. GitCrab evaluates expiry against the root
//! pipeline, so all expiring payloads in the family must agree.

use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ArtifactLocks {
    revision: String,
    locked: i64,
    unlocked: i64,
}

impl ArtifactLocks {
    fn read(directory: &File) -> Result<Self> {
        let fd = openat(
            directory,
            "artifact-locks.json",
            OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK,
            Mode::empty(),
        )?;
        let file = File::from(fd);
        let meta = file.metadata()?;
        ensure!(meta.is_file() && meta.len() <= 1024, "invalid lock map");
        let mut bytes = Vec::new();
        file.take(1025).read_to_end(&mut bytes)?;
        ensure!(meta.len() == bytes.len() as u64, "changed lock map");
        let map: Self = serde_json::from_slice(&bytes)?;
        ensure!(
            map.revision == "1d622aeef067af01274e9569ac3760c8c15c7e1d"
                && map.locked != map.unlocked,
            "invalid CE artifact lock map"
        );
        Ok(map)
    }
}

impl Check {
    fn block_artifact_lock(&mut self, reason: &'static str, file: &Artifact) {
        let first = self.examples.len();
        self.block(reason, Some(file.id));
        ArtifactDimensions::from(file).annotate(&mut self.examples[first..]);
    }

    pub(super) fn retention(&mut self, batch: &mut Batch) {
        let map = std::cell::OnceCell::new();
        for pipeline in batch.pipelines.values() {
            let root = match &pipeline.parent {
                None => Some(pipeline.key()),
                Some(parent) => batch
                    .identities
                    .get(&(parent.partition_id, parent.id))
                    .copied()
                    .filter(|key| batch.pipelines.contains_key(key)),
            };
            for file in pipeline
                .jobs
                .iter()
                .flat_map(|job| &job.artifacts)
                .filter(|file| file.file_type().is_some() && file.expires_at.is_some())
            {
                let Some(codes) = map
                    .get_or_init(|| {
                        let parsed = batch
                            .directory
                            .as_ref()
                            .and_then(|dir| ArtifactLocks::read(dir).ok());
                        if parsed.is_none() {
                            self.block("missing_or_invalid_artifact_locks", None);
                        }
                        parsed
                    })
                    .as_ref()
                else {
                    continue;
                };
                let locked = if file.locked == Some(codes.locked) {
                    self.count("locked_artifacts");
                    true
                } else if file.locked == Some(codes.unlocked) {
                    self.count("unlocked_artifacts");
                    false
                } else {
                    self.block_artifact_lock("unverified_artifact_lock", file);
                    continue;
                };
                if let Some(key) = root
                    && *batch.locks.entry(key).or_insert(locked) != locked
                {
                    self.block_artifact_lock("conflicting_artifact_locks", file);
                }
            }
        }
    }

    pub(super) async fn check_locks(
        &mut self,
        tx: &mut PgConnection,
        project: Uuid,
        batch: &Batch,
        previous: &BTreeMap<(i64, i64), Prior>,
        preserve: bool,
    ) -> Result<()> {
        if batch.locks.is_empty() {
            return Ok(());
        }
        let order = |row: &Pipeline| if preserve { row.id } else { row.iid };
        // Mirror forge_ci_artifacts_released for incoming roots. Generated
        // IDs follow source IID order. Existing rows are checked in SQL.
        let mut newest = BTreeMap::<_, (i64, i64)>::new();
        for row in batch.pipelines.values().filter(|row| row.parent.is_none()) {
            if previous.contains_key(&(row.partition_id, row.id)) {
                continue;
            }
            let (last, success) = newest.entry((&row.reference, row.tag)).or_default();
            *last = (*last).max(order(row));
            if row.status == "success" {
                *success = (*success).max(order(row));
            }
        }
        for (&key, &locked) in &batch.locks {
            let row = &batch.pipelines[&key];
            if let Some(prior) = previous.get(&(row.partition_id, row.id)) {
                // A later local pipeline may have legitimately released it.
                if prior.receipt.pipeline_id.is_some() && prior.stored_lock != Some(locked) {
                    self.block("artifact_lock_receipt_mismatch", Some(row.id));
                }
                continue;
            }
            if !locked || !label(&row.reference) {
                continue;
            }
            let superseded =
                newest
                    .get(&(&row.reference, row.tag))
                    .is_some_and(|&(last, success)| {
                        let next = if row.status == "success" {
                            success
                        } else {
                            last
                        };
                        next > order(row)
                    });
            if superseded || sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM push_events WHERE project_id=$1 AND branch=$2 AND tag=$3
                    AND new_oid IS NULL AND old_oid IS NOT NULL AND created_at >= $4)
                 OR EXISTS(SELECT FROM ci_pipelines WHERE project_id=$1 AND branch=$2 AND tag=$3
                    AND coalesce(merge_request_ref,branch)=branch AND id>$5 AND child_depth=0
                    AND status IN ('success','failed','canceled','skipped','manual')
                    AND ($6 OR status='success'))"
            ).bind(project).bind(&row.reference).bind(row.tag).bind(row.created_at)
                .bind(preserve.then_some(row.id)).bind(row.status != "success")
                .fetch_one(&mut *tx).await? {
                self.block("superseded_artifact_lock", Some(row.id));
            }
        }
        Ok(())
    }
}

#[test]
fn artifact_lock_map_requires_a_bounded_regular_file() {
    use std::{fs, os::unix::fs::symlink};
    let temp = tempfile::tempdir().unwrap();
    let dir = File::open(temp.path()).unwrap();
    let target = temp.path().join("artifact-locks.json");
    let source = temp.path().join("source");
    let map =
        br#"{"revision":"1d622aeef067af01274e9569ac3760c8c15c7e1d","locked":77,"unlocked":1}"#;
    fs::write(&source, map).unwrap();
    symlink(&source, &target).unwrap();
    assert!(ArtifactLocks::read(&dir).is_err());
    fs::remove_file(&target).unwrap();
    let mut padded = map.to_vec();
    padded.resize(1024, b' ');
    fs::write(&target, &padded).unwrap();
    assert_eq!(ArtifactLocks::read(&dir).unwrap().locked, 77);
    padded.push(b' ');
    fs::write(&target, &padded).unwrap();
    assert!(ArtifactLocks::read(&dir).is_err());
}
