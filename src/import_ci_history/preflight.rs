//! Classify the whole snapshot before reserving IDs or loading encryption keys
//! for writes. Only numeric identities and fixed reason codes leave this module.

mod inventory;
mod retention;

use super::*;
use serde_json::{Value, json};

#[derive(Default)]
pub(super) struct Batch {
    pub pipelines: BTreeMap<PipelineKey, Pipeline>,
    pub identities: BTreeMap<(i64, i64), PipelineKey>,
    pub pipeline_ids: BTreeSet<i64>,
    pub job_ids: BTreeSet<i64>,
    pub edges: Vec<ChildEdge>,
    pub locks: BTreeMap<PipelineKey, bool>,
    pub variable_snapshots: BTreeMap<(i64, i64), variables::Snapshot>,
    pub directory: Option<File>,
    pub skipped_metadata: usize,
}

// A nullable CE field can prevent decoding an entire artifact. Keep only the
// independently readable numbers in the report, never the original JSON.
struct ArtifactDimensions {
    kind: Option<i64>,
    store: Option<i64>,
    access: Option<i64>,
    size: Option<u64>,
}

impl From<&Artifact> for ArtifactDimensions {
    fn from(file: &Artifact) -> Self {
        Self {
            kind: Some(file.kind),
            store: Some(file.store),
            access: Some(file.accessibility),
            size: Some(file.size as u64),
        }
    }
}

impl ArtifactDimensions {
    fn annotate(self, examples: &mut [Value]) {
        for entry in examples {
            entry["artifact_type"] = json!(self.kind);
            entry["store"] = json!(self.store);
            entry["access"] = json!(self.access);
            entry["size"] = json!(self.size);
        }
    }
}

// Only open a staged log when all four identities agree with the enclosing row.
struct TraceSource<'a> {
    project_id: Option<i64>,
    partition_id: Option<i64>,
    pipeline_id: Option<i64>,
    job_id: Option<i64>,
    kind: Option<&'a str>,
    archived: bool,
}

// Project, parent partition, parent pipeline and bridge job. Keep only numeric
// links from incomplete rows, separate from the importable batch and report.
type BridgeLink = (i64, i64, i64, i64);

#[derive(Default, Serialize)]
struct Check {
    counts: BTreeMap<&'static str, usize>,
    blockers: BTreeMap<&'static str, usize>,
    examples: Vec<Value>,
    #[serde(skip)]
    incomplete_bridges: BTreeSet<BridgeLink>,
    #[serde(skip)]
    incomplete_children: BTreeSet<BridgeLink>,
    #[serde(skip)]
    ambiguous_children: BTreeSet<BridgeLink>,
    #[serde(skip)]
    staged_files: BTreeSet<i64>,
    #[serde(skip)]
    partition_jobs: BTreeSet<(i64, i64)>,
    #[serde(skip)]
    staged_logs: BTreeSet<i64>,
    #[serde(skip)]
    inventory: inventory::SourceRows,
}

// A null stage or malformed artifact can hide an otherwise readable job.
// The enclosing record stays blocked. Only classify state fields we can decode.
fn supported_job_state(
    status: Option<&str>,
    when: Option<&str>,
    retried: bool,
    erased_at: Option<DateTime<Utc>>,
    failure_reason: Option<i64>,
) -> bool {
    status.is_some_and(terminal)
        && !retried
        && erased_at.is_none()
        && failure_reason.is_none()
        && when.is_none_or(|value| matches!(value, "on_success" | "on_failure" | "always"))
}

fn supported_artifact_format(kind: i64, format: Option<i64>, expires: bool) -> bool {
    match kind {
        1 => format == Some(2),
        2 | 4 => format == Some(3),
        3 => matches!(format, None | Some(1)) && !expires,
        _ => true,
    }
}

impl Check {
    fn count(&mut self, kind: &'static str) {
        *self.counts.entry(kind).or_default() += 1;
    }

    fn block(&mut self, reason: &'static str, id: Option<i64>) {
        *self.blockers.entry(reason).or_default() += 1;
        if self.examples.len() < 100 {
            self.examples.push(json!({"reason":reason,"source_id":id}));
        }
    }

    fn artifact_dimensions(&mut self, id: Option<i64>, fields: &ArtifactDimensions) -> bool {
        let mut supported = true;
        let limit = match fields.kind {
            Some(1 | 4) => Some(ZIP_LIMIT as u64),
            Some(3) => Some(TRACE_LIMIT as u64),
            _ => None,
        };
        for (blocked, reason) in [
            (
                fields.store.is_some_and(|store| store != 1),
                "unsupported_artifact_storage",
            ),
            (
                fields.access.is_some_and(|access| access != 0),
                "unsupported_artifact_access",
            ),
            (
                fields.kind.is_some_and(|kind| !(1..=4).contains(&kind)),
                "unsupported_artifact_type",
            ),
            (
                fields.size.zip(limit).is_some_and(|(size, max)| size > max),
                "artifact_too_large",
            ),
        ] {
            if blocked {
                supported = false;
                self.block(reason, id);
            }
        }
        supported
    }

    // These identities do not need a usable pipeline graph or reserve destination IDs.
    fn job_identity(&mut self, partition: Option<i64>, job: Option<i64>) {
        if let (Some(partition), Some(job)) = (partition, job)
            && partition > 0
            && job > 0
            && !self.partition_jobs.insert((partition, job))
        {
            self.block("duplicate_partition_job", Some(job));
        }
    }

    fn artifact_identity(&mut self, types: &mut BTreeSet<i64>, id: Option<i64>, kind: Option<i64>) {
        if let Some(id) = id
            && id > 0
            && !self.staged_files.insert(id)
        {
            self.block("duplicate_staged_artifact", Some(id));
        }
        if id.is_some_and(|n| n <= 0) || kind.is_some_and(|n| !types.insert(n)) {
            self.block("invalid_or_duplicate_artifact", id);
        }
    }

    fn artifact(&mut self, types: &mut BTreeSet<i64>, file: &Artifact, directory: Option<&File>) {
        self.count("artifacts");
        let id = Some(file.id);
        let first = self.examples.len();
        self.artifact_identity(types, id, Some(file.kind));
        let valid = label(&file.filename)
            && !file.filename.contains(['/', '\\'])
            && !matches!(file.filename.as_str(), "." | "..")
            && lower_hex(&file.sha256, 64);
        if !valid {
            self.block("invalid_artifact_metadata", id);
        }
        let format = supported_artifact_format(file.kind, file.format, file.expires_at.is_some());
        if !format {
            self.block("unsupported_artifact_format_or_expiry", id);
        }
        let fields = ArtifactDimensions::from(file);
        let supported = self.artifact_dimensions(id, &fields);
        if file.kind == 2 {
            self.count("skipped_metadata");
        } else if supported && valid && format {
            match directory.map(|dir| file.bytes(dir)) {
                None => self.block("missing_artifact", id),
                Some(Err(error)) => {
                    let reason = if error.downcast_ref::<rustix::io::Errno>()
                        == Some(&rustix::io::Errno::NOENT)
                    {
                        "missing_artifact"
                    } else {
                        "invalid_artifact_bytes"
                    };
                    self.block(reason, id);
                }
                Some(Ok(_)) => {}
            }
        }
        fields.annotate(&mut self.examples[first..]);
    }

    fn trace(&mut self, pipeline: &Pipeline, job: &Job, directory: Option<&File>) {
        let source = TraceSource {
            project_id: Some(pipeline.project_id),
            partition_id: Some(pipeline.partition_id),
            pipeline_id: Some(pipeline.id),
            job_id: Some(job.id),
            kind: Some(&job.kind),
            archived: job.artifacts.iter().any(|file| file.kind == 3),
        };
        if let Some(trace) = &job.unarchived_trace {
            self.unarchived_trace(source, trace, directory);
        } else {
            self.trace_without_live_log(
                source,
                &job.status,
                job.started_at.is_none() && job.runner_id.is_none(),
            );
        }
    }

    fn trace_without_live_log(&mut self, source: TraceSource<'_>, status: &str, unassigned: bool) {
        if source.archived {
            self.count("archived_traces");
        } else if source.kind == Some("Ci::Build") {
            if matches!(status, "skipped" | "canceled") && unassigned {
                self.count("never_started_without_trace");
            } else {
                self.block("missing_job_trace", source.job_id);
            }
        }
    }

    fn trace_identity(
        &mut self,
        source: TraceSource<'_>,
        project: i64,
        partition: i64,
        pipeline: i64,
        job: i64,
    ) -> bool {
        let id = source.job_id;
        if source.archived || source.kind != Some("Ci::Build") {
            self.block("unexpected_unarchived_trace", id);
            return false;
        }
        if source.project_id != Some(project)
            || source.partition_id != Some(partition)
            || source.pipeline_id != Some(pipeline)
            || id != Some(job)
        {
            self.block("unarchived_trace_mismatch", id);
            return false;
        }
        // A verified job ID names the same file across source partitions.
        if job > 0 && !self.staged_logs.insert(job) {
            self.block("duplicate_staged_trace", id);
        }
        true
    }

    fn unarchived_trace(
        &mut self,
        source: TraceSource<'_>,
        trace: &UnarchivedTrace,
        directory: Option<&File>,
    ) {
        let id = source.job_id;
        self.count("unarchived_traces");
        if !self.trace_identity(
            source,
            trace.project_id,
            trace.partition_id,
            trace.pipeline_id,
            trace.job_id,
        ) {
            return;
        }
        let valid_digest = lower_hex(&trace.sha256, 64);
        if !valid_digest {
            self.block("unarchived_trace_mismatch", id);
        }
        if trace.size > TRACE_LIMIT {
            self.block("unarchived_trace_too_large", id);
            return;
        }
        if !valid_digest {
            return;
        }
        if let Some(directory) = directory {
            if let Err(error) = trace.bytes(directory) {
                let reason = if error.downcast_ref::<rustix::io::Errno>()
                    == Some(&rustix::io::Errno::NOENT)
                {
                    "missing_unarchived_trace"
                } else {
                    "invalid_unarchived_trace_bytes"
                };
                self.block(reason, id);
            }
        } else {
            self.block("missing_unarchived_trace", id);
        }
    }

    fn job_kind(&mut self, id: Option<i64>, kind: &str, trigger: bool) {
        if !matches!(kind, "Ci::Build" | "Ci::Bridge") {
            self.block("unsupported_job_type", id);
        }
        if kind == "Ci::Bridge" {
            self.count("bridges");
        }
        if (kind == "Ci::Bridge") != trigger {
            self.block("missing_or_unexpected_bridge_definition", id);
        }
    }

    fn bridge(
        &mut self,
        id: Option<i64>,
        trigger: &SourceTrigger,
        parent: Option<&SourceParent>,
        runner: Option<i64>,
        has_artifacts: bool,
    ) {
        if parent.is_some()
            || runner.is_some()
            || has_artifacts
            || crate::ci::historical_child_include(&trigger.include.local).is_err()
        {
            self.block("unsupported_bridge", id);
        }
    }

    fn jobs(&mut self, pipeline: &Pipeline, batch: &mut Batch, preserve: bool) {
        let mut names = BTreeSet::new();
        let mut job_ids = BTreeSet::new();
        for job in &pipeline.jobs {
            self.count("jobs");
            let id = Some(job.id);
            self.job_identity(Some(pipeline.partition_id), id);
            if job.id <= 0
                || !job_ids.insert(job.id)
                || !names.insert(&job.name)
                || !label(&job.name)
                || !label(&job.stage)
                || job.stage_index < 0
                || (preserve && (job.id == i64::MAX || !batch.job_ids.insert(job.id)))
            {
                self.block("invalid_or_duplicate_job", id);
            }
            self.job_kind(id, &job.kind, job.trigger.is_some());
            if runner_tags(Some(&job.kind), &job.tag_list).is_none() {
                self.block("unsupported_job_tags", id);
            }
            if let Some(trigger) = &job.trigger {
                self.bridge(
                    id,
                    trigger,
                    pipeline.parent.as_ref(),
                    job.runner_id,
                    !job.artifacts.is_empty(),
                );
            }
            if job.user_id != pipeline.user_id
                || job.reference != pipeline.reference
                || job.tag != pipeline.tag
            {
                self.block("job_actor_or_ref_mismatch", id);
            }
            if !supported_job_state(
                Some(&job.status),
                Some(&job.when),
                job.retried,
                job.erased_at,
                job.failure_reason,
            ) {
                self.block("unsupported_job_state", id);
            }
            if job.finished_at < job.created_at
                || [job.queued_at, job.started_at]
                    .into_iter()
                    .flatten()
                    .any(|time| time < job.created_at || time > job.finished_at)
            {
                self.block("invalid_job_dates", id);
            }
            self.trace(pipeline, job, batch.directory.as_ref());
            let mut types = BTreeSet::new();
            for file in &job.artifacts {
                self.artifact(&mut types, file, batch.directory.as_ref());
            }
        }
    }

    fn origin(
        &mut self,
        id: Option<i64>,
        source: Option<i64>,
        has_mr_or_trigger: bool,
        has_parent: bool,
        schedule: Option<i64>,
    ) {
        if has_mr_or_trigger || source.is_some_and(|s| Pipeline::source_name(s).is_err()) {
            self.block("unsupported_pipeline_source", id);
        }
        let Some(source) = source else { return };
        if has_parent != (source == 12) {
            self.block("missing_or_unexpected_parent", id);
        }
        if schedule.is_some() != (source == 4) || schedule.is_some_and(|id| id <= 0) {
            self.block("missing_or_unexpected_schedule", id);
        }
    }

    // CE can supply null completion times or unfamiliar job shapes. The row
    // remains blocked, but its source, jobs and artifacts can still be classified.
    fn malformed(&mut self, line: &[u8], directory: Option<&File>, expected_project: i64) {
        fn differs<T: Eq>(job: Option<T>, pipeline: Option<T>) -> bool {
            job.zip(pipeline).is_some_and(|(a, b)| a != b)
        }

        let Ok(raw) = serde_json::from_slice::<Value>(line) else {
            self.block("invalid_pipeline_json", None);
            return;
        };
        let id = raw["id"].as_i64();
        self.block("invalid_pipeline_record", id);
        let project = raw["project_id"].as_i64();
        if project.is_some_and(|value| value != expected_project) {
            self.block("wrong_source_project", id);
        }
        let partition = raw["partition_id"].as_i64();
        let parent = SourceParent::deserialize(&raw["parent"]).ok();
        if raw["source"] == 12
            && let (Some(project), Some(link)) = (project, parent.as_ref())
        {
            self.incomplete_children
                .insert((project, link.partition_id, link.id, link.bridge_id));
        }
        self.origin(
            id,
            raw["source"].as_i64(),
            !raw["merge_request_id"].is_null() || !raw["trigger_id"].is_null(),
            !raw["parent"].is_null(),
            raw["pipeline_schedule_id"].as_i64(),
        );
        if raw["status"].as_str().is_some_and(|s| !terminal(s)) {
            self.block("nonterminal_pipeline", id);
        }
        if raw["jobs"].as_array().is_some_and(Vec::is_empty) {
            self.block("missing_jobs", id);
        }
        for job in raw["jobs"].as_array().into_iter().flatten() {
            self.count("jobs");
            let job_id = job["id"].as_i64();
            self.job_identity(partition, job_id);
            if let Some(tags) = job.get("tag_list")
                && !Vec::<String>::deserialize(tags)
                    .is_ok_and(|tags| runner_tags(job["type"].as_str(), &tags).is_some())
            {
                self.block("unsupported_job_tags", job_id);
            }
            if job.get("stage") == Some(&Value::Null) {
                self.block("missing_job_stage", job_id);
            }
            if let Some(kind) = job["type"].as_str() {
                let is_bridge = kind == "Ci::Bridge";
                let trigger = if is_bridge {
                    SourceTrigger::deserialize(&job["trigger"]).ok()
                } else {
                    None
                };
                let defined = trigger.is_some() || (!is_bridge && !job["trigger"].is_null());
                self.job_kind(job_id, kind, defined);
                if let Some(trigger) = &trigger {
                    self.bridge(
                        job_id,
                        trigger,
                        parent.as_ref(),
                        job["runner_id"].as_i64(),
                        job["artifacts"].as_array().is_some_and(|a| !a.is_empty()),
                    );
                }
                if trigger.is_some()
                    && let (Some(project), Some(partition), Some(parent), Some(bridge)) =
                        (project, partition, id, job_id)
                    && [project, partition, parent, bridge]
                        .into_iter()
                        .all(|n| n > 0)
                {
                    self.incomplete_bridges
                        .insert((project, partition, parent, bridge));
                }
            }
            if job["finished_at"].is_null()
                || !supported_job_state(
                    job["status"].as_str(),
                    job["when"].as_str(),
                    job["retried"] == true,
                    DateTime::<Utc>::deserialize(&job["erased_at"]).ok(),
                    job["failure_reason"].as_i64(),
                )
            {
                self.block("unsupported_job_state", job_id);
            }
            let files = job["artifacts"].as_array().into_iter().flatten();
            let source = TraceSource {
                project_id: project,
                partition_id: partition,
                pipeline_id: id,
                job_id,
                kind: job["type"].as_str(),
                archived: files.clone().any(|file| file["type"] == 3),
            };
            let record = &job["unarchived_trace"];
            if !record.is_null() {
                if let Ok(trace) = UnarchivedTrace::deserialize(record) {
                    self.unarchived_trace(source, &trace, directory);
                } else {
                    self.count("unarchived_traces");
                    self.block("invalid_unarchived_trace_record", job_id);
                    // Check the filename independently. Never read bytes for an invalid record.
                    if let (Some(project), Some(partition), Some(pipeline), Some(job)) = (
                        record["project_id"].as_i64(),
                        record["partition_id"].as_i64(),
                        record["pipeline_id"].as_i64(),
                        record["job_id"].as_i64(),
                    ) && self.trace_identity(source, project, partition, pipeline, job)
                        && record["size"]
                            .as_u64()
                            .is_some_and(|size| size > TRACE_LIMIT as u64)
                    {
                        self.block("unarchived_trace_too_large", job_id);
                    }
                }
            } else if source.archived {
                self.count("archived_traces");
            } else if let Some(status) = job["status"].as_str()
                && terminal(status)
                && job["artifacts"].is_array()
                && files.clone().all(|file| file["type"].is_i64())
            {
                // An unreadable list cannot prove an archived trace is missing.
                self.trace_without_live_log(
                    source,
                    status,
                    job["started_at"].is_null() && job["runner_id"].is_null(),
                );
            }
            if differs(job["user_id"].as_i64(), raw["user_id"].as_i64())
                || differs(job["ref"].as_str(), raw["ref"].as_str())
                || differs(job["tag"].as_bool(), raw["tag"].as_bool())
            {
                self.block("job_actor_or_ref_mismatch", job_id);
            }
            let mut types = BTreeSet::new();
            for file in files {
                if let Ok(artifact) = serde_json::from_value(file.clone()) {
                    self.artifact(&mut types, &artifact, directory);
                } else {
                    self.count("artifacts");
                    let first = self.examples.len();
                    let id = file["id"].as_i64();
                    let fields = ArtifactDimensions {
                        kind: file["type"].as_i64(),
                        store: file["store"].as_i64(),
                        access: file["accessibility"].as_i64(),
                        size: file["size"].as_u64(),
                    };
                    self.artifact_identity(&mut types, id, fields.kind);
                    self.block("invalid_artifact_record", id);
                    if let Some(kind) = fields.kind {
                        let format = file["format"].as_i64();
                        // A trace cannot expire even when CE omits its format.
                        let expires =
                            kind == 3 && DateTime::<Utc>::deserialize(&file["expires_at"]).is_ok();
                        if (format.is_some() || expires)
                            && !supported_artifact_format(kind, format, expires)
                        {
                            self.block("unsupported_artifact_format_or_expiry", id);
                        }
                    }
                    self.artifact_dimensions(id, &fields);
                    fields.annotate(&mut self.examples[first..]);
                }
            }
        }
    }

    fn pipeline(&mut self, row: &Pipeline, project: i64) {
        let id = Some(row.id);
        if row.project_id != project {
            self.block("wrong_source_project", id);
        }
        if row.id <= 0
            || row.partition_id <= 0
            || !(1..i64::MAX).contains(&row.iid)
            || row.user_id <= 0
        {
            self.block("invalid_pipeline_identity", id);
        }
        self.origin(
            id,
            Some(row.source),
            row.merge_request_id.is_some() || row.trigger_id.is_some(),
            row.parent.is_some(),
            row.pipeline_schedule_id,
        );
        if !terminal(&row.status) {
            self.block("nonterminal_pipeline", id);
        }
        if !label(&row.reference)
            || !matches!(row.sha.len(), 40 | 64)
            || !lower_hex(&row.sha, row.sha.len())
            || row
                .before_sha
                .as_deref()
                .is_some_and(|sha| !lower_hex(sha, row.sha.len()))
        {
            self.block("invalid_pipeline_ref_or_commit", id);
        }
        if row.updated_at < row.created_at
            || row.finished_at < row.created_at
            || row
                .started_at
                .is_some_and(|start| start < row.created_at || start > row.finished_at)
        {
            self.block("invalid_pipeline_dates", id);
        }
        if row.jobs.is_empty() {
            self.block("missing_jobs", id);
        }
    }

    fn ambiguous_child(&mut self, row: &Pipeline) {
        if row.source == 12
            && let Some(link) = &row.parent
        {
            self.ambiguous_children.insert((
                row.project_id,
                link.partition_id,
                link.id,
                link.bridge_id,
            ));
        }
    }

    fn relationships(&mut self, batch: &mut Batch) {
        let mut parents = BTreeSet::new();
        let mut linked = BTreeSet::new();
        let mut missing = std::mem::take(&mut self.incomplete_bridges);
        for child in batch.pipelines.values() {
            let Some(link) = &child.parent else { continue };
            if child.source == 12 {
                missing.remove(&(child.project_id, link.partition_id, link.id, link.bridge_id));
            }
            let Some(key) = batch.identities.get(&(link.partition_id, link.id)) else {
                self.block("missing_parent_pipeline", Some(child.id));
                continue;
            };
            // A duplicated source is present but cannot identify a parent.
            let Some(root) = batch.pipelines.get(key) else {
                continue;
            };
            if root.parent.is_some()
                || root.iid >= child.iid
                || root.project_id != child.project_id
                || root.tag != child.tag
                || root.reference != child.reference
                || root.sha != child.sha
                || root.before_sha != child.before_sha
            {
                self.block("child_pipeline_mismatch", Some(child.id));
            }
            if !root
                .jobs
                .iter()
                .any(|job| job.id == link.bridge_id && job.trigger.is_some())
            {
                self.block("missing_bridge_job", Some(child.id));
                continue;
            }
            linked.insert((root.key(), link.bridge_id));
            if !parents.insert(root.key()) {
                self.block("ambiguous_bridge", Some(link.bridge_id));
            }
            batch.edges.push(ChildEdge {
                parent: root.key(),
                bridge_id: link.bridge_id,
                child: child.key(),
            });
        }
        // An incomplete child can explain an incomplete bridge, but cannot
        // satisfy a complete parent. Count each missing link only once.
        missing.retain(|key| !self.incomplete_children.contains(key));
        for pipeline in batch.pipelines.values() {
            for job in &pipeline.jobs {
                if job.trigger.is_some() && !linked.contains(&(pipeline.key(), job.id)) {
                    missing.insert((
                        pipeline.project_id,
                        pipeline.partition_id,
                        pipeline.id,
                        job.id,
                    ));
                }
            }
        }
        for key in missing {
            if !self.ambiguous_children.contains(&key) {
                self.block("missing_child_pipeline", Some(key.3));
            }
        }
    }

    fn variables(&mut self, path: &Path, batch: &mut Batch) {
        let Ok(rows) = variables::read(path) else {
            self.block("invalid_or_insecure_variable_file", None);
            return;
        };
        let mut seen = BTreeSet::new();
        for row in rows {
            self.count("variable_snapshots");
            let (identity, project, sha) = match &row {
                variables::Entry::Parsed(s) => (
                    (s.partition_id, s.pipeline_id),
                    Some(s.project_id),
                    Some(&s.sha),
                ),
                variables::Entry::Incomplete {
                    partition_id,
                    pipeline_id,
                    project_id,
                    sha,
                } => ((*partition_id, *pipeline_id), *project_id, sha.as_ref()),
                variables::Entry::Invalid(_) => {
                    self.block("invalid_variable_snapshot", None);
                    continue;
                }
            };
            let id = Some(identity.1);
            if !seen.insert(identity) {
                self.block("duplicate_variable_snapshot", id);
            }
            match batch.identities.get(&identity) {
                None => match self.inventory.identities.get(&identity) {
                    None => self.block("variable_pipeline_missing", id),
                    Some((owner, commit))
                        if project.is_some_and(|v| v != *owner)
                            || sha.is_some_and(|v| v != commit) =>
                    {
                        self.block("variable_pipeline_mismatch", id)
                    }
                    _ => (),
                },
                Some(key)
                    if batch.pipelines.get(key).is_some_and(|source| {
                        project.is_some_and(|v| v != source.project_id)
                            || sha.is_some_and(|v| v != &source.sha)
                    }) =>
                {
                    self.block("variable_pipeline_mismatch", id)
                }
                _ => (),
            }
            let variables::Entry::Parsed(snapshot) = row else {
                self.block("invalid_variable_snapshot", id);
                continue;
            };
            if !snapshot.valid() {
                self.block("invalid_or_duplicate_variable", id);
            }
            batch.variable_snapshots.insert(identity, snapshot);
        }
    }
}

#[derive(sqlx::FromRow)]
struct Prior {
    source_partition: i64,
    source_id: i64,
    #[sqlx(flatten)]
    receipt: Receipt,
    encrypted_variable_snapshot: Option<Vec<u8>>,
    has_variables: bool,
    stored_lock: Option<bool>,
}

impl Check {
    async fn destination(
        &mut self,
        pool: &PgPool,
        options: &CiHistoryOptions,
        batch: &Batch,
    ) -> Result<()> {
        let mut tx = pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            .execute(&mut *tx)
            .await?;
        let Some(project) = target(&mut tx, options, false).await? else {
            self.block("missing_project_receipt_or_unwritable_target", None);
            return Ok(());
        };
        let repo = options.repos.join(format!("{project}.git"));
        let receipts:Vec<Prior>=sqlx::query_as(
            "SELECT source_partition,source_id,source_digest,pipeline_id,job_ids,encrypted_variable_snapshot,
             (SELECT p.keep_latest_artifact FROM ci_pipelines p WHERE p.id=i.pipeline_id) AS stored_lock,
             EXISTS(SELECT FROM ci_pipeline_variables v WHERE v.pipeline_id=i.pipeline_id) AS has_variables
             FROM gitlab_ci_pipeline_imports i WHERE source_instance=$1 AND source_project=$2")
            .bind(&options.source_instance).bind(options.target.source_project).fetch_all(&mut *tx).await?;
        let mut previous = BTreeMap::new();
        for row in receipts {
            let identity = (row.source_partition, row.source_id);
            if batch.identities.contains_key(&identity) {
                previous.insert(identity, row);
            } else if options.preserve_source_ids {
                if batch.pipeline_ids.contains(&row.source_id) {
                    self.block("pipeline_id_reserved", Some(row.source_id));
                }
                for id in row
                    .receipt
                    .job_ids
                    .keys()
                    .filter(|id| batch.job_ids.contains(*id))
                {
                    self.block("job_id_reserved", Some(*id));
                }
            }
        }
        self.check_locks(
            &mut tx,
            project,
            batch,
            &previous,
            options.preserve_source_ids,
        )
        .await?;
        let (latest,live):(Option<i64>,bool)=sqlx::query_as(
            "SELECT greatest(max(iid),(SELECT last_iid FROM ci_pipeline_counters WHERE project_id=$1)),
             coalesce(bool_or(NOT imported_history),false) FROM ci_pipelines WHERE project_id=$1")
             .bind(project).fetch_one(&mut *tx).await?;
        let mut new_ids = Vec::new();
        let mut new_jobs = Vec::new();
        let mut key = None;
        for pipeline in batch.pipelines.values() {
            let identity = (pipeline.partition_id, pipeline.id);
            let id = Some(pipeline.id);
            let prior = previous.get(&identity);
            if (prior.is_none() || pipeline.tag)
                && label(&pipeline.reference)
                && matches!(pipeline.sha.len(), 40 | 64)
                && lower_hex(&pipeline.sha, pipeline.sha.len())
                && pipeline.verify_git(&repo).await.is_err()
            {
                self.block(
                    if pipeline.tag {
                        "tag_missing_or_moved"
                    } else {
                        "missing_commit_branch_or_include"
                    },
                    id,
                );
            }
            if let Some(prior) = prior {
                let receipt = &prior.receipt;
                self.count(if receipt.pipeline_id.is_some() {
                    "matched_receipts"
                } else {
                    "removed_receipts"
                });
                if receipt.source_digest != import_export::fingerprint(pipeline)? {
                    self.block("source_pipeline_changed", id);
                }
                if options.preserve_source_ids
                    && (receipt
                        .pipeline_id
                        .is_some_and(|target| target != pipeline.id)
                        || receipt
                            .job_ids
                            .iter()
                            .any(|(source, target)| source != target))
                {
                    self.block("receipt_uses_other_ids", id);
                }
                if let Some(snapshot) = batch.variable_snapshots.get(&identity) {
                    if let Some(encrypted) = &prior.encrypted_variable_snapshot {
                        if key.is_none() {
                            key = Key::load_existing(&options.repos, pool).await.ok();
                        }
                        if !key.as_ref().is_some_and(|key| {
                            snapshot
                                .unchanged(project, &options.source_instance, key, encrypted)
                                .unwrap_or(false)
                        }) {
                            self.block("variable_receipt_differs_or_key_missing", id);
                        }
                    } else if prior.has_variables || receipt.pipeline_id.is_none() {
                        self.block("variable_target_removed_or_changed", id);
                    }
                }
                continue;
            }
            self.count("new_pipelines");
            if live {
                self.block("target_has_live_history", id);
            }
            if latest.is_some_and(|max| pipeline.iid <= max) {
                self.block("pipeline_iid_conflict", id);
            }
            let actor: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM gitlab_account_imports
                WHERE source_instance=$1 AND source_user=$2)",
            )
            .bind(&options.source_instance)
            .bind(pipeline.user_id)
            .fetch_one(&mut *tx)
            .await?;
            if !actor {
                self.block("unmapped_pipeline_actor", id);
            }
            if let Some(schedule) = pipeline.pipeline_schedule_id {
                let found:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM gitlab_ci_schedule_imports r
                    JOIN ci_pipeline_schedules s ON s.id=r.schedule_id AND s.project_id=r.target_project
                    WHERE r.target_project=$1 AND r.source_instance=$2 AND r.source_project=$3 AND r.source_schedule=$4)")
                    .bind(project).bind(&options.source_instance).bind(pipeline.project_id).bind(schedule)
                    .fetch_one(&mut *tx).await?;
                if !found {
                    self.block("missing_schedule_receipt", id);
                }
            }
            if options.preserve_source_ids {
                new_ids.push(pipeline.id);
                new_jobs.extend(pipeline.jobs.iter().map(|job| job.id));
            }
        }
        if options.preserve_source_ids {
            for (table, ids, reason) in [
                ("ci_pipelines", &new_ids, "pipeline_id_in_use"),
                ("ci_jobs", &new_jobs, "job_id_in_use"),
                (
                    "ci_external_statuses",
                    &new_jobs,
                    "external_status_id_in_use",
                ),
            ] {
                for id in sqlx::query_scalar::<_, i64>(&format!(
                    "SELECT id FROM {table} WHERE id=ANY($1) ORDER BY id"
                ))
                .bind(ids)
                .fetch_all(&mut *tx)
                .await?
                {
                    self.block(reason, Some(id));
                }
            }
        }
        for edge in &batch.edges {
            let prior = |key| {
                let pipeline = &batch.pipelines[&key];
                previous.get(&(pipeline.partition_id, pipeline.id))
            };
            let parent = prior(edge.parent);
            let child = prior(edge.child);
            if parent.is_some() != child.is_some() {
                self.block("incomplete_bridge_receipts", Some(edge.bridge_id));
            } else if let (Some(parent), Some(child)) = (parent, child)
                && let Some(parent_id) = parent.receipt.pipeline_id
            {
                let linked: Option<Option<i64>> = sqlx::query_scalar(
                    "SELECT downstream_pipeline_id FROM ci_jobs WHERE pipeline_id=$1 AND id=$2
                     AND bridge_includes IS NOT NULL AND bridge_strategy IS NULL",
                )
                .bind(parent_id)
                .bind(parent.receipt.job_ids.get(&edge.bridge_id).copied())
                .fetch_optional(&mut *tx)
                .await?;
                if linked != Some(child.receipt.pipeline_id) {
                    self.block("bridge_link_differs", Some(edge.bridge_id));
                }
            }
        }
        tx.rollback().await?;
        Ok(())
    }
}

pub(super) async fn inspect(pool: &PgPool, options: &CiHistoryOptions) -> Result<Option<Batch>> {
    let mut check = Check::default();
    let mut batch = Batch {
        directory: File::options()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(&options.files)
            .ok(),
        ..Batch::default()
    };
    if batch.directory.is_none() {
        check.block("missing_artifact_directory", None);
    }
    import_export::read_rows(&options.target.source, |line, _| {
        check.count("pipelines");
        if options.project_inventory.is_some() {
            check.inventory.observe(line);
        }
        let Ok(pipeline) = serde_json::from_slice::<Pipeline>(line) else {
            check.malformed(
                line,
                batch.directory.as_ref(),
                options.target.source_project,
            );
            return Ok(());
        };
        check.pipeline(&pipeline, options.target.source_project);
        check.jobs(&pipeline, &mut batch, options.preserve_source_ids);
        let id = pipeline.id;
        if options.preserve_source_ids && (id == i64::MAX || !batch.pipeline_ids.insert(id)) {
            check.block("duplicate_or_exhausted_pipeline_id", Some(id));
        }
        let identity = (pipeline.partition_id, id);
        let key = pipeline.key();
        if let Some(previous) = batch.identities.insert(identity, key) {
            // Keep the source marked present, but never pick a winner for receipt
            // checks, variables or parent links when the source itself is repeated.
            if let Some(first) = batch.pipelines.remove(&previous) {
                check.ambiguous_child(&first);
            }
            check.ambiguous_child(&pipeline);
            check.block("duplicate_pipeline_or_iid", Some(id));
        } else {
            batch.pipelines.insert(key, pipeline);
        }
        Ok(())
    })?;
    if batch.identities.is_empty() {
        check.block("no_readable_pipelines", None);
    }
    // Equal IIDs are adjacent. Their distinct sources can still be classified.
    let mut last = None;
    for pipeline in batch.pipelines.values() {
        if last.replace(pipeline.iid) == Some(pipeline.iid) {
            check.block("duplicate_pipeline_or_iid", Some(pipeline.id));
        }
    }
    check.relationships(&mut batch);
    check.retention(&mut batch);
    if let Some(path) = &options.variables_snapshot {
        check.variables(path, &mut batch);
    }
    if let Some(path) = &options.project_inventory {
        check.project_inventory(path, options.target.source_project, &batch);
    }
    batch.skipped_metadata = check
        .counts
        .get("skipped_metadata")
        .copied()
        .unwrap_or_default();
    check.destination(pool, options, &batch).await?;
    let passed = check.blockers.is_empty();
    if options.preflight || !passed {
        println!(
            "{}",
            json!({"passed":passed,"counts":check.counts,"blockers":check.blockers,"examples":check.examples})
        );
    }
    ensure!(
        !check.blockers.contains_key("external_status_id_in_use"),
        "source job ID is already in use by an external commit status"
    );
    ensure!(passed, "CI history preflight found blockers");
    Ok((!options.preflight).then_some(batch))
}

#[cfg(test)]
fn assert_missing_stage(check: &Check, job: i64) {
    let code = "missing_job_stage";
    assert_eq!(check.blockers.get(code), Some(&1));
    assert!(
        check
            .examples
            .iter()
            .any(|entry| entry["reason"] == code && entry["source_id"] == job)
    );
}

#[test]
fn only_an_explicit_null_stage_identifies_a_missing_stage_join() {
    // An absent or malformed field alone cannot prove that the SQL LEFT JOIN failed.
    let row = json!({"id":8, "project_id":93, "jobs":[
        {"id":9}, {"id":10,"stage":"private"}, {"id":11,"stage":false}, {"id":12,"stage":null}
    ]});
    let mut check = Check::default();
    check.malformed(&serde_json::to_vec(&row).unwrap(), None, 93);
    assert_eq!(check.counts["jobs"], 4);
    assert_eq!(check.blockers["invalid_pipeline_record"], 1);
    assert_missing_stage(&check, 12);
    assert!(!serde_json::to_string(&check).unwrap().contains("private"));
}

#[test]
fn incomplete_pipelines_only_compare_numeric_source_projects() {
    for (project, mismatch) in [
        (json!(94), true),
        (json!(93), false),
        (json!("94"), false),
        (Value::Null, false),
    ] {
        let row = json!({
            "id":8, "project_id":project, "finished_at":null,
            "jobs":[{"id":9,"stage":null,"status":"skipped","finished_at":"2026-01-02T03:04:05Z"}]
        });
        let mut check = Check::default();
        check.malformed(&serde_json::to_vec(&row).unwrap(), None, 93);
        assert_eq!(check.blockers["invalid_pipeline_record"], 1);
        assert_eq!(check.counts["jobs"], 1);
        let code = "wrong_source_project";
        assert_eq!(check.blockers.get(code).copied(), mismatch.then_some(1));
        assert_eq!(
            check
                .examples
                .iter()
                .any(|e| e["reason"] == code && e["source_id"] == 8),
            mismatch
        );
    }
}

#[test]
fn incomplete_jobs_compare_only_readable_actor_and_ref_fields() {
    let row = json!({
        "project_id":93,"partition_id":100,"id":8,"user_id":1,"ref":"private main","tag":false,
        "jobs":[{"id":9,"ref":"private main","tag":false,"type":"Ci::Build",
            "when":"on_success","stage":null,"status":"skipped","user_id":1,
            "finished_at":"2026-01-02T03:04:05Z","artifacts":[]}]
    });
    for (field, value, mismatch) in [
        ("user_id", json!(2), true),
        ("ref", json!("private other"), true),
        ("tag", json!(true), true),
        ("user_id", json!(1), false),
        ("user_id", json!("2"), false),
        ("ref", Value::Null, false),
        ("tag", json!("true"), false),
    ] {
        for pipeline in [false, true] {
            let mut changed = row.clone();
            if pipeline {
                changed[field] = value.clone();
            } else {
                changed["jobs"][0][field] = value.clone();
            }
            let mut check = Check::default();
            check.malformed(&serde_json::to_vec(&changed).unwrap(), None, 93);
            assert_eq!(check.blockers["invalid_pipeline_record"], 1);
            let code = "job_actor_or_ref_mismatch";
            assert_eq!(
                check.blockers.get(code).copied(),
                mismatch.then_some(1),
                "{field}"
            );
            assert_eq!(
                check
                    .examples
                    .iter()
                    .any(|e| e["reason"] == code && e["source_id"] == 9),
                mismatch
            );
            assert!(!serde_json::to_string(&check).unwrap().contains("private"));
        }
    }
}

#[test]
fn bounded_artifact_examples_do_not_truncate_blocker_counts() {
    let mut check = Check::default();
    let mut file: Artifact = serde_json::from_value(json!({
        "id":1,"type":3,"store":2,"accessibility":2,"size":TRACE_LIMIT+1,
        "filename":"private.log","sha256":"b".repeat(64),"created_at":"2026-01-02T03:04:05Z"
    }))
    .unwrap();
    // Three reasons per artifact, so the example limit cuts through artifact 34.
    for id in 1..=35 {
        file.id = id;
        check.artifact(&mut BTreeSet::new(), &file, None);
    }
    assert_eq!(check.counts["artifacts"], 35);
    for code in [
        "unsupported_artifact_storage",
        "unsupported_artifact_access",
        "artifact_too_large",
    ] {
        assert_eq!(check.blockers[code], 35);
    }
    assert_eq!(check.examples.len(), 100);
    let last = check.examples.last().unwrap();
    assert_eq!(last["source_id"], 34);
    assert_eq!(last["artifact_type"], 3);
    assert_eq!(last["size"], TRACE_LIMIT + 1);
    let report = serde_json::to_string(&check).unwrap();
    assert!(!report.contains("private") && !report.contains(&file.sha256));
}

#[test]
fn malformed_artifacts_keep_independent_numeric_blockers_without_exposing_source_fields() {
    let raw = json!({"id":8,"jobs":[{"id":9,"status":"success","finished_at":"2026-01-02T03:04:05Z",
    "artifacts":[
        {"id":11,"type":3,"store":2,"accessibility":2,"size":TRACE_LIMIT+1,
         "filename":"private filename","sha256":null},
        {"id":12,"type":99,"store":"private store","size":null,"accessibility":0}
    ]}]});
    let mut check = Check::default();
    check.malformed(&serde_json::to_vec(&raw).unwrap(), None, 93);
    assert_eq!(check.counts["artifacts"], 2);
    assert_eq!(check.blockers["invalid_artifact_record"], 2);
    for code in [
        "unsupported_artifact_storage",
        "unsupported_artifact_access",
        "artifact_too_large",
        "unsupported_artifact_type",
    ] {
        assert_eq!(check.blockers.get(code), Some(&1), "{code}");
    }
    assert!(!check.blockers.contains_key("missing_artifact"));
    assert!(!serde_json::to_string(&check).unwrap().contains("private"));
    let sample = check
        .examples
        .iter()
        .find(|entry| entry["reason"] == "artifact_too_large")
        .unwrap();
    assert_eq!(sample["source_id"], 11);
    assert_eq!(sample["artifact_type"], 3);
    assert_eq!(sample["store"], 2);
    assert_eq!(sample["access"], 2);
    assert_eq!(sample["size"], TRACE_LIMIT + 1);
}

#[test]
fn missing_invalid_and_duplicate_junit_files_keep_numeric_context() {
    let dir = tempfile::tempdir().unwrap();
    let folder = File::open(dir.path()).unwrap();
    let data = b"private invalid gzip";
    let digest = format!("{:x}", Sha256::digest(data));
    let file = json!({"id":51,"type":4,"format":3,"store":1,"accessibility":0,"size":data.len(),
        "filename":"private.xml.gz","sha256":digest,"created_at":"2026-01-02T03:04:05Z"});
    let mut partial = file.clone();
    partial["sha256"] = Value::Null;
    let row = json!({"id":8,"jobs":[{"id":9,"status":"skipped","finished_at":"2026-01-02T03:04:05Z",
        "artifacts":[file,partial]}]});
    let line = serde_json::to_vec(&row).unwrap();
    for (directory, reason) in [
        (None, "missing_artifact"),
        (Some(&folder), "missing_artifact"),
        (Some(&folder), "invalid_artifact_bytes"),
    ] {
        if reason == "invalid_artifact_bytes" {
            std::fs::write(dir.path().join("51.bin"), data).unwrap();
        }
        let mut check = Check::default();
        check.malformed(&line, directory, 93);
        assert_eq!(check.counts["artifacts"], 2);
        assert_eq!(check.blockers.len(), 5);
        for code in [
            reason,
            "duplicate_staged_artifact",
            "invalid_or_duplicate_artifact",
            "invalid_artifact_record",
        ] {
            assert_eq!(check.blockers[code], 1);
            assert!(check.examples.contains(&json!({
                "reason":code,"source_id":51,"artifact_type":4,"store":1,"access":0,"size":data.len()
            })));
        }
        assert!(
            check
                .examples
                .contains(&json!({"reason":"invalid_pipeline_record","source_id":8}))
        );
        let report = serde_json::to_string(&check).unwrap();
        assert!(!report.contains("private") && !report.contains(&digest));
    }

    let mut row = row;
    row["jobs"][0]["artifacts"] = json!([partial]);
    let reason = "unsupported_artifact_format_or_expiry";
    let expires = Some("2026-01-03T03:04:05Z");
    for (kind, format, expiry, blocked) in [
        (json!(4), Some(json!(2)), None, true),
        (json!(1), Some(json!(3)), None, true),
        (json!(2), Some(json!(1)), None, true),
        (json!(3), Some(json!(1)), expires, true),
        (json!(3), Some(Value::Null), expires, true),
        (json!(3), Some(Value::Null), None, false),
        (json!(3), Some(json!("1")), None, false),
        (json!(3), Some(json!(1)), Some("private"), false),
        (json!(3), Some(json!(2)), Some("private"), true),
        (json!(3), Some(json!(2)), expires, true),
        (json!(4), Some(json!(3)), None, false),
        (json!("4"), Some(json!(2)), None, false),
        (json!(4), Some(json!("2")), None, false),
        (json!(4), Some(Value::Null), None, false),
        (json!(4), None, None, false),
        (json!(99), Some(json!(2)), None, false),
    ] {
        let file = &mut row["jobs"][0]["artifacts"][0];
        file["type"] = kind.clone();
        file["expires_at"] = json!(expiry);
        if let Some(format) = format {
            file["format"] = format;
        } else {
            file.as_object_mut().unwrap().remove("format");
        }
        let mut check = Check::default();
        check.malformed(&serde_json::to_vec(&row).unwrap(), None, 93);
        assert_eq!(check.blockers["invalid_artifact_record"], 1);
        assert_eq!(
            check.blockers.get(reason).copied(),
            blocked.then_some(1),
            "artifact type {kind}"
        );
        assert_eq!(
            check.examples.contains(&json!({
                "reason":reason,"source_id":51,"artifact_type":kind,
                "store":1,"access":0,"size":data.len()
            })),
            blocked
        );
        assert!(!check.blockers.contains_key("missing_artifact"));
        assert!(!serde_json::to_string(&check).unwrap().contains("private"));
    }
}

#[test]
fn junit_preflight_limits_expanded_bytes_across_gzip_members() {
    use std::io::Write;

    fn member(size: usize, xml: &[u8]) -> Vec<u8> {
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        gzip.write_all(xml).unwrap();
        let mut padding = std::io::repeat(b' ').take((size - xml.len()) as u64);
        std::io::copy(&mut padding, &mut gzip).unwrap();
        gzip.finish().unwrap()
    }

    let dir = tempfile::tempdir().unwrap();
    let folder = File::open(dir.path()).unwrap();
    // The two gzip members contain one XML document. Limit their combined size.
    let half = ZIP_LIMIT / 2;
    for extra in 0..=1 {
        let bytes = [
            member(half, b"<testsuite>"),
            member(half + extra, b"</testsuite>"),
        ]
        .concat();
        assert!(bytes.len() < ZIP_LIMIT);
        std::fs::write(dir.path().join("1.bin"), &bytes).unwrap();
        let file: Artifact = serde_json::from_value(json!({
            "id":1,"type":4,"format":3,"store":1,"accessibility":0,"filename":"junit.xml.gz",
            "size":bytes.len(),"sha256":format!("{:x}",Sha256::digest(&bytes)),
            "created_at":"2026-01-02T03:04:05Z"
        }))
        .unwrap();
        let mut check = Check::default();
        check.artifact(&mut BTreeSet::new(), &file, Some(&folder));
        assert_eq!(check.blockers.len(), extra);
        assert_eq!(
            check.blockers.get("invalid_artifact_bytes"),
            (extra == 1).then_some(&1)
        );
    }
}

#[test]
fn accepts_full_size_archives_and_traces_but_rejects_one_more_byte() {
    use std::{fs, io::Write};

    fn zip_bytes(size: usize) -> Vec<u8> {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        zip.start_file(
            "fixture",
            zip::write::SimpleFileOptions::default()
                .compression_method(zip::CompressionMethod::Stored),
        )
        .unwrap();
        zip.write_all(&vec![0; size]).unwrap();
        zip.finish().unwrap().into_inner()
    }
    fn junit_bytes(extra: usize) -> Vec<u8> {
        let mut gzip = flate2::GzBuilder::new()
            .extra(vec![0; extra])
            .write(Vec::new(), flate2::Compression::none());
        gzip.write_all(b"<testsuite/>").unwrap();
        gzip.write_all(&vec![b' '; ZIP_LIMIT - 32768]).unwrap();
        gzip.finish().unwrap()
    }
    let dir = tempfile::tempdir().unwrap();
    let folder = File::open(dir.path()).unwrap();
    for (kind, format, limit, mut data) in [
        (
            1,
            Some(2),
            ZIP_LIMIT,
            zip_bytes(ZIP_LIMIT - zip_bytes(0).len()),
        ),
        (3, None, TRACE_LIMIT, vec![0; TRACE_LIMIT]),
        (
            4,
            Some(3),
            ZIP_LIMIT,
            junit_bytes(1 + ZIP_LIMIT - junit_bytes(1).len()),
        ),
    ] {
        for extra in 0..=1 {
            if extra == 1 {
                data.push(0);
            }
            assert_eq!(data.len(), limit + extra);
            fs::write(dir.path().join("1.bin"), &data).unwrap();
            let artifact: Artifact = serde_json::from_value(json!({
                "id":1,"type":kind,"format":format,"store":1,"filename":"fixture",
                "size":data.len(),"sha256":format!("{:x}",Sha256::digest(&data)),
                "accessibility":0,"created_at":"2026-01-02T03:04:05Z"
            }))
            .unwrap();
            let mut check = Check::default();
            check.artifact(&mut BTreeSet::new(), &artifact, Some(&folder));
            if kind == 3 {
                // A missing file matters only if the declared trace length is supported.
                fs::remove_file(dir.path().join("1.bin")).unwrap();
                let mut missing = Check::default();
                missing.artifact(&mut BTreeSet::new(), &artifact, Some(&folder));
                let reason = if extra == 0 {
                    "missing_artifact"
                } else {
                    "artifact_too_large"
                };
                assert_eq!(missing.blockers, BTreeMap::from([(reason, 1)]));

                fs::write(dir.path().join("7.log"), &data).unwrap();
                let trace = UnarchivedTrace {
                    project_id: 93,
                    partition_id: 100,
                    pipeline_id: 5,
                    job_id: 7,
                    size: data.len(),
                    sha256: artifact.sha256.clone(),
                };
                assert_eq!(trace.bytes(&folder).is_ok(), extra == 0);
            }
            assert_eq!(check.blockers.len(), extra);
            assert_eq!(
                check
                    .blockers
                    .get("artifact_too_large")
                    .copied()
                    .unwrap_or_default(),
                extra
            );
        }
    }
}

#[test]
fn incomplete_pipelines_keep_sibling_artifact_diagnostics() {
    let stamp = "2026-01-02T03:04:05Z";
    let data = b"private trace";
    let dir = tempfile::tempdir().unwrap();
    let folder = File::open(dir.path()).unwrap();
    let digest = format!("{:x}", Sha256::digest(data));
    let trace = |id: i64| {
        std::fs::write(dir.path().join(format!("{id}.bin")), data).unwrap();
        json!({"id":id,"type":3,"store":1,"filename":"private.log","size":data.len(),
               "sha256":digest,"accessibility":0,"created_at":stamp})
    };
    let job = |id: i64, artifacts: Value| {
        json!({"id":id,"ref":"main","tag":false,"name":format!("private job {id}"),
               "type":"Ci::Build","when":"on_success","stage":"test","stage_index":2,
               "status":"success","retried":false,"user_id":1,"allow_failure":false,
               "created_at":stamp,"finished_at":stamp,"artifacts":artifacts})
    };
    for (files, count, blocker) in [
        (
            json!([trace(21), trace(22)]),
            2,
            Some(("invalid_or_duplicate_artifact", 22)),
        ),
        (json!([]), 1, Some(("missing_job_trace", 11))),
        (json!([trace(21)]), 2, None),
    ] {
        let mut row = json!({
            "project_id":93,"partition_id":100,"id":9,"iid":19,"source":5,"user_id":1,
            "status":"success","sha":"a".repeat(40),"ref":"main","tag":false,"protected":false,
            "created_at":stamp,"updated_at":stamp,"finished_at":stamp,
            "jobs":[job(10, json!([trace(20)])), job(11, files)]
        });
        let mut batch = Batch {
            directory: Some(folder.try_clone().unwrap()),
            ..Batch::default()
        };
        let pipeline: Pipeline = serde_json::from_value(row.clone()).unwrap();
        let mut full = Check::default();
        full.jobs(&pipeline, &mut batch, false);
        assert_eq!(full.counts["archived_traces"], count);
        assert_eq!(full.blockers.len(), usize::from(blocker.is_some()));

        // Only the first job lost its stage in the SQL LEFT JOIN.
        row["jobs"][0]["stage"] = Value::Null;
        assert!(serde_json::from_value::<Pipeline>(row.clone()).is_err());
        let mut partial = Check::default();
        partial.malformed(&serde_json::to_vec(&row).unwrap(), Some(&folder), 93);
        assert_eq!(partial.blockers.remove("invalid_pipeline_record"), Some(1));
        assert_missing_stage(&partial, 10);
        assert_eq!(partial.blockers.remove("missing_job_stage"), Some(1));
        assert_eq!(partial.blockers, full.blockers);
        if let Some((reason, id)) = blocker {
            for check in [&full, &partial] {
                assert_eq!(check.blockers.get(reason), Some(&1), "{reason}");
                assert!(
                    check
                        .examples
                        .iter()
                        .any(|e| e["reason"] == reason && e["source_id"] == id)
                );
            }
        }
        assert_eq!(partial.counts, full.counts);
        let report = serde_json::to_string(&partial).unwrap();
        assert!(!report.contains("private") && !report.contains(&digest));
    }
}

#[test]
fn incomplete_pipelines_only_report_missing_traces_for_known_artifact_lists() {
    let inspect = |status: &str, runner: Option<i64>, files: Value| {
        let raw = json!({"id":8,"jobs":[{"id":9,"type":"Ci::Build","stage":null,
            "status":status,"finished_at":"2026-01-02T03:04:05Z","runner_id":runner,
            "artifacts":files}]});
        let mut check = Check::default();
        check.malformed(&serde_json::to_vec(&raw).unwrap(), None, 93);
        assert_eq!(check.blockers["invalid_pipeline_record"], 1);
        check
    };
    for status in ["skipped", "canceled"] {
        let idle = inspect(status, None, json!([]));
        assert_eq!(idle.counts.get("never_started_without_trace"), Some(&1));
        assert!(!idle.blockers.contains_key("missing_job_trace"));
        let assigned = inspect(status, Some(14), json!([]));
        assert_eq!(assigned.blockers.get("missing_job_trace"), Some(&1));
    }
    for files in [Value::Null, json!([{"id":5,"type":null}])] {
        let unknown = inspect("success", None, files);
        assert!(!unknown.blockers.contains_key("missing_job_trace"));
        assert!(!unknown.counts.contains_key("archived_traces"));
    }
    let mut check = Check::default();
    let partial = json!({"jobs":[{"id":9,"status":null,"artifacts":[{"id":5,"type":3}]},
                                  {"id":10,"status":"success","artifacts":[{"id":5,"type":3}]}]});
    check.malformed(&serde_json::to_vec(&partial).unwrap(), None, 93);
    assert_eq!(check.counts.get("archived_traces"), Some(&2));
    assert_eq!(check.blockers.get("duplicate_staged_artifact"), Some(&1));
    assert!(!check.blockers.contains_key("invalid_or_duplicate_artifact"));
    let active = inspect("running", Some(14), json!([]));
    assert!(!active.blockers.contains_key("missing_job_trace"));
}

#[test]
fn incomplete_pipelines_preserve_job_state_blockers() {
    let stamp = "2026-01-02T03:04:05Z";
    let row = json!({
        "project_id":93,"partition_id":100,"id":8,"iid":18,"source":5,"user_id":1,
        "status":"success","sha":"a".repeat(40),"ref":"main","tag":false,"protected":false,
        "created_at":stamp,"updated_at":stamp,"finished_at":stamp,
        "jobs":[{"id":9,"ref":"main","tag":false,"name":"private job","type":"Ci::Build",
            "when":"on_success","stage":"test","stage_index":2,"status":"skipped",
            "retried":false,"user_id":1,"allow_failure":false,"created_at":stamp,
            "finished_at":stamp,"artifacts":[]}]
    });
    for (field, value, blocked) in [
        ("retried", json!(true), true),
        ("erased_at", json!(stamp), true),
        ("failure_reason", json!(0), true),
        ("when", json!("manual"), true),
        ("when", json!("on_failure"), false),
        ("when", json!("always"), false),
        ("retried", json!(false), false),
    ] {
        let mut changed = row.clone();
        changed["jobs"][0][field] = value;
        let pipeline: Pipeline = serde_json::from_value(changed.clone()).unwrap();
        let mut complete = Check::default();
        complete.jobs(&pipeline, &mut Batch::default(), false);
        let code = "unsupported_job_state";
        assert_eq!(complete.blockers.get(code).copied(), blocked.then_some(1));

        // A missing CE stage prevents decoding the row, even when job state is readable.
        changed["jobs"][0]["stage"] = Value::Null;
        let line = serde_json::to_vec(&changed).unwrap();
        assert!(serde_json::from_slice::<Pipeline>(&line).is_err());
        let mut partial = Check::default();
        partial.malformed(&line, None, 93);
        assert_eq!(partial.blockers.remove("invalid_pipeline_record"), Some(1));
        assert_missing_stage(&partial, 9);
        assert_eq!(partial.blockers.remove("missing_job_stage"), Some(1));
        assert_eq!(partial.blockers, complete.blockers, "{field}");
        assert_eq!(partial.counts, complete.counts, "{field}");
        assert_eq!(
            partial
                .examples
                .iter()
                .any(|entry| entry["reason"] == code && entry["source_id"] == 9),
            blocked
        );
        assert!(!serde_json::to_string(&partial).unwrap().contains("private"));
    }
}

#[test]
fn incomplete_pipelines_keep_job_kind_and_relationship_blockers() {
    let mut check = Check::default();
    let records = [
        json!({"id":1,"source":10,"merge_request_id":14,"status":"running","finished_at":null,
               "jobs":[{"id":2,"type":"Ci::Bridge","status":"running","finished_at":null},
                       {"id":3,"type":"private job type","status":"scheduled","finished_at":null}]}),
        json!({"id":4,"source":12,"status":"success","finished_at":null,"jobs":[]}),
        json!({"id":5,"source":4,"status":"success","finished_at":null,"jobs":[]}),
    ];
    for record in records {
        check.malformed(&serde_json::to_vec(&record).unwrap(), None, 93);
    }
    assert_eq!(check.counts["jobs"], 2);
    assert_eq!(check.counts["bridges"], 1);
    assert_eq!(check.blockers["invalid_pipeline_record"], 3);
    assert_eq!(check.blockers["unsupported_job_state"], 2);
    assert_eq!(check.blockers["missing_jobs"], 2);
    for (code, id) in [
        ("nonterminal_pipeline", 1),
        ("unsupported_pipeline_source", 1),
        ("missing_or_unexpected_bridge_definition", 2),
        ("unsupported_job_type", 3),
        ("missing_or_unexpected_parent", 4),
        ("missing_or_unexpected_schedule", 5),
    ] {
        assert_eq!(check.blockers.get(code), Some(&1), "{code}");
        assert!(
            check
                .examples
                .iter()
                .any(|item| item["reason"] == code && item["source_id"] == id)
        );
    }
    assert!(!serde_json::to_string(&check).unwrap().contains("private"));
}

#[test]
fn incomplete_pipelines_keep_staged_identity_conflicts() {
    let stamp = "2026-01-02T03:04:05Z";
    let data = b"private trace";
    let digest = format!("{:x}", Sha256::digest(data));
    let dir = tempfile::tempdir().unwrap();
    for file in ["18.log", "19.log", "31.bin", "32.bin"] {
        std::fs::write(dir.path().join(file), data).unwrap();
    }
    let row = |id: i64, partition: i64, job: i64, file: i64| {
        let build = |id: i64, name: &str| {
            json!({
                "id":id, "ref":"main", "tag":false, "name":name, "type":"Ci::Build",
                "when":"on_success", "stage":"test", "stage_index":1, "status":"success",
                "retried":false, "user_id":1, "allow_failure":false, "created_at":stamp,
                "finished_at":stamp, "artifacts":[]
            })
        };
        let mut live = build(job, "private live");
        live["unarchived_trace"] = json!({
            "project_id":93, "partition_id":partition, "pipeline_id":id, "job_id":job,
            "size":data.len(), "sha256":digest
        });
        let mut archived = build(id + 100, "private archived");
        archived["artifacts"] = json!([{
            "id":file, "type":3, "store":1, "filename":"private.log", "size":data.len(),
            "sha256":digest, "accessibility":0, "created_at":stamp
        }]);
        json!({
            "project_id":93, "partition_id":partition, "id":id, "iid":id, "source":5, "user_id":1,
            "status":"success", "sha":"a".repeat(40), "ref":"main", "tag":false, "protected":false,
            "created_at":stamp, "updated_at":stamp, "finished_at":stamp, "jobs":[live,archived]
        })
    };
    let inspect = |rows: [&Value; 2], preserve| {
        let mut check = Check::default();
        let mut batch = Batch {
            directory: Some(File::open(dir.path()).unwrap()),
            ..Batch::default()
        };
        for row in rows {
            let line = serde_json::to_vec(row).unwrap();
            let Ok(pipeline) = serde_json::from_slice::<Pipeline>(&line) else {
                check.malformed(&line, batch.directory.as_ref(), 93);
                continue;
            };
            check.pipeline(&pipeline, 93);
            check.jobs(&pipeline, &mut batch, preserve);
            batch.pipelines.insert(pipeline.key(), pipeline);
        }
        let report = serde_json::to_value(&check).unwrap();
        assert_eq!(report.as_object().unwrap().len(), 3);
        check.relationships(&mut batch);
        (check, batch)
    };
    let full = row(10, 100, 18, 31);
    // The four source IDs can identify 18.log even if its size or checksum is absent.
    for field in ["size", "sha256"] {
        for (link, duplicate) in [(json!(18), true), (json!(19), false), (json!("18"), false)] {
            let mut other = row(11, 101, 18, 32);
            let trace = &mut other["jobs"][0]["unarchived_trace"];
            trace[field] = Value::Null;
            trace["job_id"] = link;
            for rows in [[&full, &other], [&other, &full]] {
                let (check, batch) = inspect(rows, false);
                assert_eq!(batch.pipelines.len(), 1);
                assert_eq!(check.counts["unarchived_traces"], 2);
                assert_eq!(check.blockers["invalid_pipeline_record"], 1);
                assert_eq!(check.blockers["invalid_unarchived_trace_record"], 1);
                assert_eq!(
                    check.blockers.get("duplicate_staged_trace").copied(),
                    duplicate.then_some(1),
                    "{field}"
                );
                assert!(
                    !check
                        .blockers
                        .contains_key("invalid_unarchived_trace_bytes")
                );
            }
        }
    }
    // A live trace cannot claim a staged filename through a mismatched source link.
    for (field, wrong) in [
        ("job_id", 19),
        ("project_id", 94),
        ("partition_id", 100),
        ("pipeline_id", 10),
    ] {
        let mut other = row(11, 101, 18, 32);
        other["jobs"][0]["unarchived_trace"][field] = json!(wrong);
        for partial in [false, true] {
            if partial {
                other["jobs"][1]["stage"] = Value::Null;
            }
            for rows in [[&full, &other], [&other, &full]] {
                let (check, batch) = inspect(rows, false);
                assert_eq!(batch.pipelines.len(), if partial { 1 } else { 2 });
                assert_eq!(check.blockers["unarchived_trace_mismatch"], 1);
                assert!(
                    !check.blockers.contains_key("duplicate_staged_trace"),
                    "{field}"
                );
                if partial {
                    assert_eq!(check.blockers["invalid_pipeline_record"], 1);
                    assert_missing_stage(&check, 111);
                }
                assert_eq!(check.blockers.len(), if partial { 3 } else { 1 });
            }
        }
    }
    let mut idle = row(11, 100, 18, 32);
    idle["jobs"][0]["status"] = json!("skipped");
    idle["jobs"][0]["unarchived_trace"] = Value::Null;
    // Same numeric job in a different partition, without a second staged log.
    let mut remote = idle.clone();
    remote["partition_id"] = json!(101);
    for rows in [[&full, &remote], [&remote, &full]] {
        assert!(inspect(rows, false).0.blockers.is_empty());
        let (check, batch) = inspect(rows, true);
        assert_eq!(batch.pipelines.len(), 2);
        assert_eq!(
            check.blockers,
            BTreeMap::from([("invalid_or_duplicate_job", 1)])
        );
    }
    // Two incomplete records may have the same invalid ID without identifying a job.
    for (job, duplicate) in [
        (json!(18), true),
        (json!("18"), false),
        (json!(0), false),
        (json!(-1), false),
        (Value::Null, false),
    ] {
        let mut a = idle.clone();
        let mut b = full.clone();
        b["jobs"][0] = idle["jobs"][0].clone();
        for value in [&mut a, &mut b] {
            value["jobs"][0]["id"] = job.clone();
            value["jobs"][1]["stage"] = Value::Null;
        }
        let (check, batch) = inspect([&a, &b], true);
        assert!(batch.pipelines.is_empty() && batch.job_ids.is_empty());
        assert_eq!(check.blockers["invalid_pipeline_record"], 2);
        assert_eq!(check.blockers["missing_job_stage"], 2);
        assert_eq!(
            check.blockers.get("duplicate_partition_job").copied(),
            duplicate.then_some(1)
        );
    }
    for (mut other, duplicates) in [
        (row(11, 100, 18, 31), [1, 1, 1]),
        (row(11, 101, 18, 32), [0, 1, 0]),
        (row(11, 100, 19, 31), [1, 0, 0]),
        (idle, [0, 0, 1]),
        (row(11, 100, 19, 32), [0, 0, 0]),
    ] {
        assert!(serde_json::from_value::<Pipeline>(other.clone()).is_ok());
        other["jobs"][1]["stage"] = Value::Null;
        for preserve in [false, true] {
            for rows in [[&full, &other], [&other, &full]] {
                let (check, batch) = inspect(rows, preserve);
                assert_eq!(batch.pipelines.len(), 1);
                assert!(batch.pipelines.contains_key(&(10, 100, 10)));
                assert_eq!(batch.job_ids.len(), if preserve { 2 } else { 0 });
                assert!(!batch.job_ids.contains(&111));
                assert_eq!(check.blockers["invalid_pipeline_record"], 1);
                for ((code, id), n) in [
                    ("duplicate_staged_artifact", 31),
                    ("duplicate_staged_trace", 18),
                    ("duplicate_partition_job", 18),
                ]
                .into_iter()
                .zip(duplicates)
                {
                    assert_eq!(check.blockers.get(code).copied().unwrap_or(0), n, "{code}");
                    assert_eq!(
                        check
                            .examples
                            .iter()
                            .filter(|e| e["reason"] == code && e["source_id"] == id)
                            .count(),
                        n
                    );
                }
                assert_missing_stage(&check, 111);
                assert_eq!(check.blockers.len(), 2 + duplicates.iter().sum::<usize>());
                let report = serde_json::to_string(&check).unwrap();
                assert!(!report.contains("private") && !report.contains(&digest));
            }
        }
    }
}

#[cfg(test)]
fn bridge_record() -> Value {
    let stamp = "2026-01-02T03:04:05Z";
    json!({
        "project_id":93,"partition_id":100,"id":10,"iid":20,"source":5,"user_id":1,
        "status":"success","sha":"a".repeat(40),"ref":"main","tag":false,"protected":false,
        "created_at":stamp,"updated_at":stamp,"finished_at":stamp,
        "jobs":[{"id":18,"ref":"main","tag":false,"name":"private job","type":"Ci::Bridge",
            "when":"on_success","stage":"test","stage_index":2,"status":"success",
            "retried":false,"user_id":1,"allow_failure":false,"created_at":stamp,
            "finished_at":stamp,"artifacts":[],"trigger":{"include":{"local":"private.yml"}}}]
    })
}

#[test]
fn incomplete_bridges_require_a_readable_runner_id_to_report_assignment() {
    let mut row = bridge_record();
    row["jobs"][0]["runner_id"] = json!(7);
    let pipeline: Pipeline = serde_json::from_value(row.clone()).unwrap();
    let mut full = Check::default();
    full.jobs(&pipeline, &mut Batch::default(), false);
    let reason = "unsupported_bridge";
    assert_eq!(full.blockers, BTreeMap::from([(reason, 1)]));

    // Only the stage join failed. Do not infer an assignment from an unreadable ID.
    row["jobs"][0]["stage"] = Value::Null;
    for (runner, assigned) in [(json!(7), true), (json!("7"), false), (Value::Null, false)] {
        row["jobs"][0]["runner_id"] = runner;
        let line = serde_json::to_vec(&row).unwrap();
        assert!(serde_json::from_slice::<Pipeline>(&line).is_err());
        let mut partial = Check::default();
        partial.malformed(&line, None, 93);
        assert_eq!(partial.counts, full.counts);
        assert_missing_stage(&partial, 18);
        assert_eq!(partial.blockers.remove("invalid_pipeline_record"), Some(1));
        assert_eq!(partial.blockers.remove("missing_job_stage"), Some(1));
        assert_eq!(partial.blockers.remove(reason), assigned.then_some(1));
        assert!(partial.blockers.is_empty());
        assert_eq!(
            partial
                .examples
                .contains(&json!({"reason":reason,"source_id":18})),
            assigned
        );
        assert!(!serde_json::to_string(&partial).unwrap().contains("private"));
    }
}

#[test]
fn incomplete_bridges_report_unsupported_settings_once_per_job() {
    let mut nested = bridge_record();
    nested["source"] = json!(12);
    nested["parent"] = json!({"partition_id":100,"id":9,"bridge_id":17});
    let mut files = bridge_record();
    files["jobs"][0]["artifacts"] = json!([{
        "id":24,"type":2,"format":3,"store":1,"accessibility":0,"size":1,
        "filename":"private.gz","sha256":"a".repeat(64),"created_at":files["created_at"]
    }]);
    let mut include = bridge_record();
    include["jobs"][0]["trigger"]["include"]["local"] = json!("private-*.yml");
    let mut all = nested.clone();
    all["jobs"] = include["jobs"].clone();
    all["jobs"][0]["runner_id"] = json!(7);
    all["jobs"][0]["artifacts"] = files["jobs"][0]["artifacts"].clone();
    for mut row in [nested, files, include, all] {
        let pipeline: Pipeline = serde_json::from_value(row.clone()).unwrap();
        let mut full = Check::default();
        full.jobs(&pipeline, &mut Batch::default(), false);
        assert_eq!(full.blockers, BTreeMap::from([("unsupported_bridge", 1)]));
        row["jobs"][0]["stage"] = Value::Null;
        let mut partial = Check::default();
        partial.malformed(&serde_json::to_vec(&row).unwrap(), None, 93);
        assert_eq!(partial.blockers.remove("invalid_pipeline_record"), Some(1));
        assert_eq!(partial.blockers.remove("missing_job_stage"), Some(1));
        assert_eq!(partial.blockers, full.blockers);
        assert_eq!(partial.counts, full.counts);
        assert!(!serde_json::to_string(&partial).unwrap().contains("private"));
    }
    let mut unreadable = bridge_record();
    unreadable["source"] = json!(12);
    unreadable["parent"] = json!("private");
    unreadable["jobs"][0]["artifacts"] = json!({"private":1});
    let mut check = Check::default();
    check.malformed(&serde_json::to_vec(&unreadable).unwrap(), None, 93);
    assert!(!check.blockers.contains_key("unsupported_bridge"));
}

#[test]
fn incomplete_bridges_report_only_absent_children() {
    fn inspect(rows: &[&Value], edges: usize) -> Check {
        let mut check = Check::default();
        let mut batch = Batch::default();
        for row in rows {
            let line = serde_json::to_vec(row).unwrap();
            let Ok(pipeline) = serde_json::from_slice::<Pipeline>(&line) else {
                check.malformed(&line, None, 93);
                continue;
            };
            check.pipeline(&pipeline, 93);
            check.jobs(&pipeline, &mut batch, false);
            batch
                .identities
                .insert((pipeline.partition_id, pipeline.id), pipeline.key());
            batch.pipelines.insert(pipeline.key(), pipeline);
        }
        check.relationships(&mut batch);
        assert_eq!(batch.edges.len(), edges);
        let bridges = rows
            .iter()
            .flat_map(|row| row["jobs"].as_array().unwrap())
            .filter(|job| job["type"] == "Ci::Bridge")
            .count();
        assert_eq!(check.counts["bridges"], bridges);
        let report = serde_json::to_value(&check).unwrap();
        assert_eq!(report.as_object().unwrap().len(), 3);
        assert!(!report.to_string().contains("private"));
        check
    }

    let stamp = "2026-01-02T03:04:05Z";
    let parent = json!({
        "project_id":93,"partition_id":100,"id":10,"iid":20,"source":5,"user_id":1,
        "status":"success","sha":"a".repeat(40),"ref":"main","tag":false,"protected":false,
        "created_at":stamp,"updated_at":stamp,"finished_at":stamp,
        "jobs":[{"id":18,"ref":"main","tag":false,"name":"private job","type":"Ci::Bridge",
            "when":"on_success","stage":"test","stage_index":2,"status":"success",
            "retried":false,"user_id":1,"allow_failure":false,"created_at":stamp,
            "finished_at":stamp,"artifacts":[],"trigger":{"include":{"local":"private-child.yml"}}}]
    });
    let mut child = parent.clone();
    child["id"] = json!(11);
    child["iid"] = json!(21);
    child["source"] = json!(12);
    child["parent"] = json!({"partition_id":100,"id":10,"bridge_id":18});
    child["jobs"][0]["id"] = json!(19);
    child["jobs"][0]["type"] = json!("Ci::Build");
    child["jobs"][0]["status"] = json!("skipped");
    child["jobs"][0]["trigger"] = Value::Null;
    let mut incomplete = parent.clone();
    incomplete["finished_at"] = Value::Null;
    let mut partial_child = child.clone();
    partial_child["jobs"][0]["stage"] = Value::Null;

    let missing = "missing_child_pipeline";
    let invalid = "invalid_pipeline_record";
    let definition = "missing_or_unexpected_bridge_definition";
    for trigger in [
        json!({"include":{"local":42}}),
        json!({"include":{"local":"private.yml"},"strategy":"depend"}),
    ] {
        // A bridge needs a decodable definition. A build cannot have one at all.
        let mut broken = parent.clone();
        broken["jobs"][0]["trigger"] = trigger.clone();
        let mut build = child["jobs"][0].clone();
        build["name"] = json!("private build");
        build["trigger"] = trigger;
        broken["jobs"].as_array_mut().unwrap().push(build);
        let check = inspect(&[&broken], 0);
        assert_eq!(
            check.blockers,
            BTreeMap::from([(invalid, 1), (definition, 2)])
        );
        for id in [18, 19] {
            assert!(
                check
                    .examples
                    .contains(&json!({"reason":definition,"source_id":id}))
            );
        }
    }
    let alone = inspect(&[&incomplete], 0);
    assert_eq!(alone.blockers.get(missing), Some(&1));
    assert_eq!(alone.blockers[invalid], 1);
    assert!(
        alone
            .examples
            .iter()
            .any(|e| e["reason"] == missing && e["source_id"] == 18)
    );
    // The same bridge appears in a full row and in an incomplete copy.
    for rows in [[&parent, &incomplete], [&incomplete, &parent]] {
        let check = inspect(&rows, 0);
        assert_eq!(check.blockers[invalid], 1);
        assert_eq!(check.blockers["duplicate_partition_job"], 1);
        assert_eq!(check.blockers[missing], 1);
    }
    for rows in [[&parent, &child], [&child, &parent]] {
        assert!(inspect(&rows, 1).blockers.is_empty());
    }
    // Two linked bridges exceed the supported topology, but neither child is missing.
    let mut two = parent.clone();
    let mut second = two["jobs"][0].clone();
    second["id"] = json!(20);
    second["name"] = json!("second bridge");
    two["jobs"].as_array_mut().unwrap().push(second);
    let mut other = child.clone();
    other["id"] = json!(12);
    other["iid"] = json!(22);
    other["parent"]["bridge_id"] = json!(20);
    other["jobs"][0]["id"] = json!(21);
    for rows in [[&two, &child, &other], [&other, &child, &two]] {
        assert_eq!(
            inspect(&rows, 2).blockers,
            BTreeMap::from([("ambiguous_bridge", 1)])
        );
    }
    for rows in [[&incomplete, &child], [&child, &incomplete]] {
        let check = inspect(&rows, 0);
        assert_eq!(check.blockers[invalid], 1);
        assert_eq!(check.blockers["missing_parent_pipeline"], 1);
        assert!(!check.blockers.contains_key(missing));
    }
    for rows in [[&incomplete, &partial_child], [&partial_child, &incomplete]] {
        let check = inspect(&rows, 0);
        assert_missing_stage(&check, 19);
        assert_eq!(
            check.blockers,
            BTreeMap::from([(invalid, 2), ("missing_job_stage", 1)])
        );
    }
    // An incomplete child cannot satisfy a fully decoded parent's import requirements.
    assert_eq!(inspect(&[&parent, &partial_child], 0).blockers[missing], 1);
    for field in ["partition_id", "id", "bridge_id"] {
        let mut other = partial_child.clone();
        other["parent"][field] = json!(99);
        assert_eq!(inspect(&[&other, &incomplete], 0).blockers[missing], 1);
    }
    child["project_id"] = json!(94);
    assert_eq!(inspect(&[&incomplete, &child], 0).blockers[missing], 1);
}

#[test]
fn incomplete_pipelines_keep_unarchived_trace_blockers() {
    let stamp = "2026-01-02T03:04:05Z";
    let mut row = json!({
        "project_id":93,"partition_id":100,"id":9,"iid":19,"source":5,"user_id":1,
        "status":"success","sha":"a".repeat(40),"ref":"main","tag":false,"protected":false,
        "created_at":stamp,"updated_at":stamp,"finished_at":stamp,
        "jobs":[{"id":10,"ref":"main","tag":false,"name":"private job","type":"Ci::Build",
            "when":"on_success","stage":"test","stage_index":2,"status":"success",
            "retried":false,"user_id":1,"allow_failure":false,"created_at":stamp,
            "finished_at":stamp,"artifacts":[],"unarchived_trace":{
                "project_id":93,"partition_id":100,"pipeline_id":9,"job_id":10,
                "size":TRACE_LIMIT+1,"sha256":"b".repeat(64)}}]
    });
    assert!(serde_json::from_value::<Pipeline>(row.clone()).is_ok());
    // A missing LEFT JOIN to p_ci_stages must not hide independent trace blockers.
    row["jobs"][0]["stage"] = Value::Null;
    let inspect = |row: &Value, reason: &str| {
        assert!(serde_json::from_value::<Pipeline>(row.clone()).is_err());
        let mut check = Check::default();
        check.malformed(&serde_json::to_vec(row).unwrap(), None, 93);
        assert_eq!(check.counts["jobs"], 1);
        assert_eq!(check.counts.get("unarchived_traces"), Some(&1));
        assert_eq!(check.blockers["invalid_pipeline_record"], 1);
        assert_eq!(check.blockers.get(reason), Some(&1));
        assert_missing_stage(&check, 10);
        assert_eq!(check.blockers.len(), 3);
        assert!(
            check
                .examples
                .iter()
                .any(|item| item["reason"] == reason && item["source_id"] == 10)
        );
        let report = serde_json::to_string(&check).unwrap();
        assert!(!report.contains("private") && !report.contains(&"b".repeat(64)));
    };
    inspect(&row, "unarchived_trace_too_large");
    // A bad digest cannot hide a known size or allow reading any bytes.
    for (digest, reason) in [
        (Value::Null, "invalid_unarchived_trace_record"),
        (json!("private digest"), "unarchived_trace_mismatch"),
    ] {
        let mut other = row.clone();
        other["jobs"][0]["unarchived_trace"]["sha256"] = digest;
        for (job, size, oversized) in [
            (10, TRACE_LIMIT + 1, true),
            (10, TRACE_LIMIT, false),
            (11, TRACE_LIMIT + 1, false),
        ] {
            let trace = &mut other["jobs"][0]["unarchived_trace"];
            trace["job_id"] = json!(job);
            trace["size"] = json!(size);
            let mut check = Check::default();
            check.malformed(&serde_json::to_vec(&other).unwrap(), None, 93);
            assert_eq!(check.counts["unarchived_traces"], 1);
            assert_eq!(check.blockers[reason], 1);
            assert_eq!(
                check.blockers.get("unarchived_trace_too_large").copied(),
                oversized.then_some(1)
            );
            assert!(!check.blockers.contains_key("missing_unarchived_trace"));
            assert!(!serde_json::to_string(&check).unwrap().contains("private"));
        }
    }
    row["jobs"][0]["unarchived_trace"]["size"] = json!(10);
    inspect(&row, "missing_unarchived_trace");
    row["jobs"][0]["unarchived_trace"]["job_id"] = json!(11);
    inspect(&row, "unarchived_trace_mismatch");
    row["jobs"][0]["unarchived_trace"]["job_id"] = json!("private id");
    inspect(&row, "invalid_unarchived_trace_record");
}

#[test]
fn incomplete_variable_snapshots_keep_pipeline_blockers_without_values() {
    let mut batch = Batch::default();
    let stamp = "2026-01-02T03:04:05Z";
    let sha = "a".repeat(40);
    let pipeline: Pipeline = serde_json::from_value(json!({
        "project_id":93, "partition_id":100, "id":8, "iid":1, "source":1, "user_id":2,
        "status":"success", "sha":sha, "ref":"main", "tag":false, "protected":false,
        "created_at":stamp, "updated_at":stamp, "finished_at":stamp, "jobs":[]
    }))
    .unwrap();
    batch.identities.insert((100, 8), pipeline.key());
    batch.pipelines.insert(pipeline.key(), pipeline);

    let file = tempfile::NamedTempFile::new().unwrap();
    let rows = json!([
        {"project_id":93,"partition_id":100,"pipeline_id":8,"sha":sha,"variables":[]},
        {"project_id":93,"partition_id":100,"pipeline_id":8,"sha":"b".repeat(40),
         "variables":[{"key":"private_key","value":"private value","variable_type":"env_var"}]},
        {"project_id":93,"partition_id":101,"pipeline_id":8,"sha":sha,"variables":null},
        {"pipeline_id":9}
    ]);
    std::fs::write(file.path(), rows.to_string()).unwrap();
    let mut check = Check::default();
    check.variables(file.path(), &mut batch);
    assert_eq!(check.counts["variable_snapshots"], 4);
    assert_eq!(check.blockers["invalid_variable_snapshot"], 3);
    for reason in [
        "variable_pipeline_missing",
        "variable_pipeline_mismatch",
        "duplicate_variable_snapshot",
    ] {
        assert_eq!(check.blockers.get(reason), Some(&1), "{reason}");
        assert!(
            check
                .examples
                .iter()
                .any(|e| e["reason"] == reason && e["source_id"] == 8)
        );
    }
    assert_eq!(batch.variable_snapshots.len(), 1);
    assert_eq!(batch.variable_snapshots[&(100, 8)].sha, sha);
    assert!(!serde_json::to_string(&check).unwrap().contains("private"));

    // A bad optional field must not hide the other mismatch or the pipeline link.
    let mut records = [
        rows[0].clone(),
        json!({"partition_id":100,"pipeline_id":8,"project_id":"private","sha":"b".repeat(40),"variables":[]}),
        json!({"partition_id":100,"pipeline_id":8,"project_id":94,"sha":{"private":1},"variables":[]}),
        json!({"partition_id":101,"pipeline_id":8,"project_id":93,"sha":false,"variables":[]}),
        json!({"partition_id":"100","pipeline_id":8,"project_id":94,"sha":sha,"variables":[]}),
        json!({"partition_id":100,"pipeline_id":"8","project_id":94,"sha":sha,"variables":[]}),
    ];
    for _ in 0..2 {
        batch.variable_snapshots.clear();
        std::fs::write(file.path(), serde_json::to_vec(&records).unwrap()).unwrap();
        let mut check = Check::default();
        check.variables(file.path(), &mut batch);
        assert_eq!(check.counts["variable_snapshots"], 6);
        assert_eq!(check.blockers["invalid_variable_snapshot"], 5);
        assert_eq!(check.blockers["duplicate_variable_snapshot"], 2);
        assert_eq!(check.blockers["variable_pipeline_mismatch"], 2);
        assert_eq!(check.blockers["variable_pipeline_missing"], 1);
        let unknown = json!({"reason":"invalid_variable_snapshot","source_id":null});
        assert_eq!(check.examples.iter().filter(|e| **e == unknown).count(), 2);
        assert!(
            check
                .examples
                .iter()
                .all(|e| *e == unknown || e["source_id"] == 8)
        );
        assert_eq!(batch.variable_snapshots.len(), 1);
        assert_eq!(batch.variable_snapshots[&(100, 8)].sha, sha);
        assert!(!serde_json::to_string(&check).unwrap().contains("private"));
        records.reverse();
    }
}

#[test]
fn historical_runner_tags_preserve_old_receipts_and_reject_ambiguous_input() {
    let stamp = "2026-01-02T03:04:05Z";
    let mut row = json!({
        "project_id":93,"partition_id":100,"id":8,"iid":18,"source":5,"user_id":1,
        "status":"success","sha":"a".repeat(40),"ref":"main","tag":false,"protected":false,
        "created_at":stamp,"updated_at":stamp,"finished_at":stamp,
        "jobs":[{"id":9,"ref":"main","tag":false,"name":"proof","type":"Ci::Build",
            "when":"on_success","stage":"test","stage_index":2,"status":"skipped",
            "retried":false,"user_id":1,"allow_failure":false,"created_at":stamp,
            "finished_at":stamp,"artifacts":[]}]
    });
    let legacy: Pipeline = serde_json::from_value(row.clone()).unwrap();
    let old = import_export::fingerprint(&legacy).unwrap();
    assert!(
        serde_json::to_value(&legacy).unwrap()["jobs"][0]
            .get("tag_list")
            .is_none()
    );
    row["jobs"][0]["tag_list"] = json!([]);
    let empty: Pipeline = serde_json::from_value(row.clone()).unwrap();
    assert_eq!(import_export::fingerprint(&empty).unwrap(), old);
    let reason = "unsupported_job_tags";
    let too_many = (0..51).map(|n| n.to_string()).collect::<Vec<_>>().join(",");
    for (tags, blocked) in [
        (json!(["linux", "runner arm64", "group's", "$OS"]), false),
        (json!(["a".repeat(255)]), false),
        (json!(vec!["ok"; 50]), false),
        (json!(vec!["ok"; 51]), true),
        (json!(["a".repeat(256)]), true),
        (json!(["private,fixture"]), false),
        (json!([too_many]), true),
        (json!(["private\0fixture"]), true),
        (json!(["normal, 'quoted'"]), true),
        (json!(["private\nfixture"]), true),
        (json!(["\"fixture\""]), true),
        (json!([" trailing "]), false),
        (json!([""]), false),
    ] {
        row["jobs"][0]["tag_list"] = tags;
        let pipeline: Pipeline = serde_json::from_value(row.clone()).unwrap();
        assert_ne!(import_export::fingerprint(&pipeline).unwrap(), old);
        let mut check = Check::default();
        check.jobs(&pipeline, &mut Batch::default(), false);
        assert_eq!(check.blockers.get(reason).copied(), blocked.then_some(1));
        assert!(!serde_json::to_string(&check).unwrap().contains("private"));
    }
    row["jobs"][0]["tag_list"] = json!(["private-build-tag"]);
    row["jobs"][0]["type"] = json!("Ci::Bridge");
    let bridge: Pipeline = serde_json::from_value(row.clone()).unwrap();
    let mut check = Check::default();
    check.jobs(&bridge, &mut Batch::default(), false);
    assert_eq!(check.blockers.get(reason), Some(&1));
    row["jobs"][0]["stage"] = Value::Null;
    let mut partial = Check::default();
    partial.malformed(&serde_json::to_vec(&row).unwrap(), None, 93);
    assert_eq!(partial.blockers.get(reason), Some(&1));
    row["jobs"][0]["type"] = json!("Ci::Build");
    row["jobs"][0]["stage"] = json!("test");
    for tags in [Value::Null, json!(false), json!([{"tag":"private"}])] {
        row["jobs"][0]["tag_list"] = tags;
        let line = serde_json::to_vec(&row).unwrap();
        assert!(serde_json::from_slice::<Pipeline>(&line).is_err());
        let mut check = Check::default();
        check.malformed(&line, None, 93);
        assert_eq!(check.blockers.get(reason), Some(&1));
        assert!(!serde_json::to_string(&check).unwrap().contains("private"));
    }
}

#[test]
fn runner_tag_names_keep_distinct_unicode_spaces_and_literal_variables() {
    let tags = [
        "\u{a0}",
        " \u{a0}linux\u{a0} ",
        "linux",
        "\u{b}test\r\n",
        "test",
        "%VAR%, $ARCH",
        "linux",
    ]
    .map(String::from);
    assert_eq!(
        runner_tags(Some("Ci::Build"), &tags).unwrap(),
        ["\u{a0}linux\u{a0}", "linux", "test", "%VAR%", "$ARCH"]
    );
}
