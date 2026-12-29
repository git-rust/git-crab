//! Compare the nested batch with independent per-table identities from a frozen CE project.
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Inventory {
    version: u8,
    project_id: i64,
    groups: Groups,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Groups {
    pipelines: Option<Group>,
    builds: Option<Group>,
    bridges: Option<Group>,
    artifacts: Option<Group>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Group {
    records: usize,
    sha256: String,
}

impl Inventory {
    fn read(path: &Path, project: i64) -> Result<Self> {
        let file = File::options()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let metadata = file.metadata()?;
        ensure!(
            metadata.is_file() && metadata.len() <= 4096,
            "invalid CI inventory"
        );
        let mut bytes = Vec::new();
        file.take(4097).read_to_end(&mut bytes)?;
        ensure!(bytes.len() <= 4096, "oversized CI inventory");
        let inventory: Self = serde_json::from_slice(&bytes)?;
        ensure!(
            inventory.version == 1 && inventory.project_id == project,
            "wrong CI inventory"
        );
        Ok(inventory)
    }
}

fn matches(group: Option<Group>, mut rows: Vec<String>) -> bool {
    let Some(group) = group else {
        return rows.is_empty();
    };
    if rows.is_empty() || group.records != rows.len() {
        return false;
    }
    // Same bytewise ordering and trailing newline as export-ci-inventory.sql.
    rows.sort_unstable();
    let mut digest = Sha256::new();
    for row in rows {
        digest.update(row.as_bytes());
        digest.update(b"\n");
    }
    format!("{:x}", digest.finalize()) == group.sha256
}

impl Check {
    pub(super) fn project_inventory(&mut self, path: &Path, project: i64, batch: &Batch) {
        for &(partition, id) in batch.identities.keys() {
            if !batch.variable_snapshots.contains_key(&(partition, id)) {
                self.block("missing_variable_snapshot", Some(id));
            }
        }
        let Ok(Inventory { groups, .. }) = Inventory::read(path, project) else {
            self.block("invalid_project_inventory", None);
            return;
        };
        let mut pipelines = Vec::new();
        let mut builds = Vec::new();
        let mut bridges = Vec::new();
        let mut artifacts = Vec::new();
        for pipeline in batch.pipelines.values() {
            let partition = pipeline.partition_id;
            let id = pipeline.id;
            pipelines.push(format!(
                "{partition}:{id}:{}:{}",
                pipeline.iid, pipeline.sha
            ));
            for job in &pipeline.jobs {
                let jobs = if job.kind == "Ci::Bridge" {
                    &mut bridges
                } else {
                    &mut builds
                };
                jobs.push(format!("{partition}:{id}:{}:{}", job.id, job.kind));
                for file in &job.artifacts {
                    artifacts.push(format!("{partition}:{}:{}:{}", job.id, file.id, file.kind));
                }
            }
        }
        for (group, rows, reason) in [
            (groups.pipelines, pipelines, "pipeline_inventory_mismatch"),
            (groups.builds, builds, "build_inventory_mismatch"),
            (groups.bridges, bridges, "bridge_inventory_mismatch"),
            (groups.artifacts, artifacts, "artifact_inventory_mismatch"),
        ] {
            if !matches(group, rows) {
                self.block(reason, None);
            }
        }
    }
}
