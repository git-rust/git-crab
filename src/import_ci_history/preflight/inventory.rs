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

// A pending CE job has no completion time. Its pipeline cannot enter the
// importable batch, but its source identities still belong to the inventory.
#[derive(Deserialize)]
struct SourcePipeline {
    project_id: i64,
    partition_id: i64,
    id: i64,
    iid: i64,
    sha: String,
    jobs: Vec<SourceJob>,
}

#[derive(Deserialize)]
struct SourceJob {
    id: i64,
    #[serde(rename = "type")]
    kind: String,
    artifacts: Vec<SourceArtifact>,
}

#[derive(Deserialize)]
struct SourceArtifact {
    id: i64,
    #[serde(rename = "type")]
    kind: i64,
}

#[derive(Default)]
pub(super) struct SourceRows {
    pub(super) identities: BTreeMap<(i64, i64), (i64, String)>,
    pipelines: Vec<String>,
    builds: Vec<String>,
    bridges: Vec<String>,
    artifacts: Vec<String>,
}

impl SourceRows {
    pub(super) fn observe(&mut self, line: &[u8]) {
        let Ok(source) = serde_json::from_slice::<SourcePipeline>(line) else {
            return;
        };
        let partition = source.partition_id;
        let id = source.id;
        self.pipelines
            .push(format!("{partition}:{id}:{}:{}", source.iid, source.sha));
        self.identities
            .insert((partition, id), (source.project_id, source.sha));
        for job in source.jobs {
            let jobs = if job.kind == "Ci::Bridge" {
                &mut self.bridges
            } else {
                &mut self.builds
            };
            jobs.push(format!("{partition}:{id}:{}:{}", job.id, job.kind));
            for file in job.artifacts {
                self.artifacts
                    .push(format!("{partition}:{}:{}:{}", job.id, file.id, file.kind));
            }
        }
    }
}

impl Check {
    pub(super) fn project_inventory(&mut self, path: &Path, project: i64, batch: &Batch) {
        let rows = std::mem::take(&mut self.inventory);
        for &(partition, id) in rows.identities.keys() {
            if !batch.variable_snapshots.contains_key(&(partition, id)) {
                self.block("missing_variable_snapshot", Some(id));
            }
        }
        let Ok(Inventory { groups, .. }) = Inventory::read(path, project) else {
            self.block("invalid_project_inventory", None);
            return;
        };
        for (group, rows, reason) in [
            (
                groups.pipelines,
                rows.pipelines,
                "pipeline_inventory_mismatch",
            ),
            (groups.builds, rows.builds, "build_inventory_mismatch"),
            (groups.bridges, rows.bridges, "bridge_inventory_mismatch"),
            (
                groups.artifacts,
                rows.artifacts,
                "artifact_inventory_mismatch",
            ),
        ] {
            if !matches(group, rows) {
                self.block(reason, None);
            }
        }
    }
}
