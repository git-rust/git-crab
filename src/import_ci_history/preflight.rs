//! Classify the whole snapshot before reserving IDs or loading encryption keys
//! for writes. Only numeric identities and fixed reason codes leave this module.

mod retention;

use super::*;
use serde_json::{Value, json};

#[derive(Default)]
pub(super) struct Batch {
    pub pipelines: BTreeMap<i64, Pipeline>,
    pub identities: BTreeMap<(i64, i64), i64>,
    pub pipeline_ids: BTreeSet<i64>,
    pub job_ids: BTreeSet<i64>,
    pub edges: Vec<ChildEdge>,
    pub locks: BTreeMap<i64, bool>,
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

#[derive(Default, Serialize)]
struct Check {
    counts: BTreeMap<&'static str, usize>,
    blockers: BTreeMap<&'static str, usize>,
    examples: Vec<Value>,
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

    fn artifact_dimensions(
        &mut self,
        id: Option<i64>,
        first: usize,
        fields: ArtifactDimensions,
    ) -> bool {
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
        for entry in &mut self.examples[first..] {
            entry["artifact_type"] = json!(fields.kind);
            entry["store"] = json!(fields.store);
            entry["access"] = json!(fields.access);
            entry["size"] = json!(fields.size);
        }
        supported
    }

    fn artifact(&mut self, file: &Artifact, directory: Option<&File>) {
        self.count("artifacts");
        let id = Some(file.id);
        let first = self.examples.len();
        let valid = label(&file.filename)
            && !file.filename.contains(['/', '\\'])
            && !matches!(file.filename.as_str(), "." | "..")
            && lower_hex(&file.sha256, 64);
        if !valid {
            self.block("invalid_artifact_metadata", id);
        }
        let format = match file.kind {
            1 => file.format == Some(2),
            2 | 4 => file.format == Some(3),
            3 => matches!(file.format, None | Some(1)) && file.expires_at.is_none(),
            _ => true,
        };
        if !format {
            self.block("unsupported_artifact_format_or_expiry", id);
        }
        let supported = self.artifact_dimensions(
            id,
            first,
            ArtifactDimensions {
                kind: Some(file.kind),
                store: Some(file.store),
                access: Some(file.accessibility),
                size: Some(file.size as u64),
            },
        );
        if file.kind == 2 {
            self.count("skipped_metadata");
        } else if supported && valid && format {
            let Some(directory) = directory else {
                self.block("missing_artifact", id);
                return;
            };
            if let Err(error) = file.bytes(directory) {
                let reason = if error.downcast_ref::<rustix::io::Errno>()
                    == Some(&rustix::io::Errno::NOENT)
                {
                    "missing_artifact"
                } else {
                    "invalid_artifact_bytes"
                };
                self.block(reason, id);
            }
        }
    }

    fn trace(&mut self, pipeline: &Pipeline, job: &Job, directory: Option<&File>) {
        let archived = job.artifacts.iter().any(|file| file.kind == 3);
        let id = Some(job.id);
        if archived {
            self.count("archived_traces");
        }
        let Some(trace) = &job.unarchived_trace else {
            if !archived && job.kind == "Ci::Build" {
                if matches!(job.status.as_str(), "skipped" | "canceled")
                    && job.started_at.is_none()
                    && job.runner_id.is_none()
                {
                    self.count("never_started_without_trace");
                } else {
                    self.block("missing_job_trace", id);
                }
            }
            return;
        };
        self.pending_trace(
            trace,
            [
                pipeline.project_id,
                pipeline.partition_id,
                pipeline.id,
                job.id,
            ]
            .map(Some),
            !archived && job.kind == "Ci::Build",
            directory,
        );
    }

    fn pending_trace(
        &mut self,
        trace: &UnarchivedTrace,
        owner: [Option<i64>; 4],
        expected: bool,
        directory: Option<&File>,
    ) {
        self.count("unarchived_traces");
        let [project, partition, pipeline, id] = owner;
        let bound = project == Some(trace.project_id)
            && partition == Some(trace.partition_id)
            && pipeline == Some(trace.pipeline_id)
            && id == Some(trace.job_id)
            && lower_hex(&trace.sha256, 64);
        if !expected {
            self.block("unexpected_unarchived_trace", id);
        }
        if !bound {
            self.block("unarchived_trace_mismatch", id);
        }
        if trace.size > TRACE_LIMIT {
            self.block("unarchived_trace_too_large", id);
        }
        // Report independent blockers before opening a file for the claimed job.
        if !expected || !bound || trace.size > TRACE_LIMIT {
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

    fn jobs(&mut self, pipeline: &Pipeline, batch: &mut Batch, preserve: bool) {
        let mut names = BTreeSet::new();
        let mut job_ids = BTreeSet::new();
        for job in &pipeline.jobs {
            self.count("jobs");
            let id = Some(job.id);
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
            if let Some(trigger) = &job.trigger
                && (pipeline.parent.is_some()
                    || job.runner_id.is_some()
                    || !job.artifacts.is_empty()
                    || crate::ci::historical_child_include(&trigger.include.local).is_err())
            {
                self.block("unsupported_bridge", id);
            }
            if job.user_id != pipeline.user_id
                || job.reference != pipeline.reference
                || job.tag != pipeline.tag
            {
                self.block("job_actor_or_ref_mismatch", id);
            }
            if !terminal(&job.status)
                || job.retried
                || job.erased_at.is_some()
                || job.failure_reason.is_some()
                || !matches!(job.when.as_str(), "on_success" | "on_failure" | "always")
            {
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
                if file.id <= 0 || !types.insert(file.kind) {
                    self.block("invalid_or_duplicate_artifact", Some(file.id));
                }
                self.artifact(file, batch.directory.as_ref());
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
    fn malformed(&mut self, line: &[u8], directory: Option<&File>, project: i64) {
        let Ok(raw) = serde_json::from_slice::<Value>(line) else {
            self.block("invalid_pipeline_json", None);
            return;
        };
        let id = raw["id"].as_i64();
        self.block("invalid_pipeline_record", id);
        if raw["project_id"].as_i64().is_some_and(|p| p != project) {
            self.block("wrong_source_project", id);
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
            if job.get("stage") == Some(&Value::Null) {
                self.block("missing_job_stage", job["id"].as_i64());
            }
            if let Some(kind) = job["type"].as_str() {
                self.job_kind(job["id"].as_i64(), kind, !job["trigger"].is_null());
            }
            if !job["status"].as_str().is_some_and(terminal) || job["finished_at"].is_null() {
                self.block("unsupported_job_state", job["id"].as_i64());
            }
            let mut archived = false;
            for file in job["artifacts"].as_array().into_iter().flatten() {
                archived |= file["type"] == 3;
                if let Ok(artifact) = serde_json::from_value(file.clone()) {
                    self.artifact(&artifact, directory);
                } else {
                    self.count("artifacts");
                    let id = file["id"].as_i64();
                    let first = self.examples.len();
                    self.block("invalid_artifact_record", id);
                    self.artifact_dimensions(
                        id,
                        first,
                        ArtifactDimensions {
                            kind: file["type"].as_i64(),
                            store: file["store"].as_i64(),
                            access: file["accessibility"].as_i64(),
                            size: file["size"].as_u64(),
                        },
                    );
                }
            }
            if archived {
                self.count("archived_traces");
            }
            let pending = &job["unarchived_trace"];
            if !pending.is_null() {
                let job_id = job["id"].as_i64();
                if let Ok(trace) = UnarchivedTrace::deserialize(pending) {
                    self.pending_trace(
                        &trace,
                        [
                            raw["project_id"].as_i64(),
                            raw["partition_id"].as_i64(),
                            id,
                            job_id,
                        ],
                        !archived && job["type"] == "Ci::Build",
                        directory,
                    );
                } else {
                    self.count("unarchived_traces");
                    self.block("invalid_unarchived_trace_record", job_id);
                    if pending["size"]
                        .as_u64()
                        .is_some_and(|size| size > TRACE_LIMIT as u64)
                    {
                        self.block("unarchived_trace_too_large", job_id);
                    }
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

    fn relationships(&mut self, batch: &mut Batch) {
        let mut linked = BTreeMap::new();
        for child in batch.pipelines.values() {
            let Some(link) = &child.parent else { continue };
            let Some(root) = batch
                .identities
                .get(&(link.partition_id, link.id))
                .and_then(|iid| batch.pipelines.get(iid))
            else {
                self.block("missing_parent_pipeline", Some(child.id));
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
            if linked.insert(root.iid, link.bridge_id).is_some() {
                self.block("ambiguous_bridge", Some(link.bridge_id));
            }
            batch.edges.push(ChildEdge {
                parent_iid: root.iid,
                bridge_id: link.bridge_id,
                child_iid: child.iid,
            });
        }
        let mut jobs = BTreeSet::new();
        let mut files = BTreeSet::new();
        let mut logs = BTreeSet::new();
        for pipeline in batch.pipelines.values() {
            for job in &pipeline.jobs {
                if job.unarchived_trace.is_some() && !logs.insert(job.id) {
                    self.block("duplicate_staged_trace", Some(job.id));
                }
                if !jobs.insert((pipeline.partition_id, job.id)) {
                    self.block("duplicate_partition_job", Some(job.id));
                }
                if job.trigger.is_some() && linked.get(&pipeline.iid) != Some(&job.id) {
                    self.block("missing_child_pipeline", Some(job.id));
                }
                for file in &job.artifacts {
                    if !files.insert(file.id) {
                        self.block("duplicate_staged_artifact", Some(file.id));
                    }
                }
            }
        }
    }

    fn variables(&mut self, path: &Path, batch: &mut Batch) {
        let Ok(rows) = variables::read(path) else {
            self.block("invalid_or_insecure_variable_file", None);
            return;
        };
        for row in rows {
            self.count("variable_snapshots");
            let variables::Entry::Parsed(snapshot) = row else {
                self.block("invalid_variable_snapshot", None);
                continue;
            };
            let identity = (snapshot.partition_id, snapshot.pipeline_id);
            let id = Some(snapshot.pipeline_id);
            if !snapshot.valid() {
                self.block("invalid_or_duplicate_variable", id);
            }
            match batch
                .identities
                .get(&identity)
                .and_then(|iid| batch.pipelines.get(iid))
            {
                None => self.block("variable_pipeline_missing", id),
                Some(p) if p.sha != snapshot.sha || p.project_id != snapshot.project_id => {
                    self.block("variable_pipeline_mismatch", id)
                }
                _ => (),
            }
            if batch
                .variable_snapshots
                .insert(identity, snapshot)
                .is_some()
            {
                self.block("duplicate_variable_snapshot", id);
            }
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
            let prior = |iid| {
                let pipeline = &batch.pipelines[&iid];
                previous.get(&(pipeline.partition_id, pipeline.id))
            };
            let parent = prior(edge.parent_iid);
            let child = prior(edge.child_iid);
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
        if batch
            .identities
            .insert((pipeline.partition_id, id), pipeline.iid)
            .is_some()
            || batch.pipelines.insert(pipeline.iid, pipeline).is_some()
        {
            check.block("duplicate_pipeline_or_iid", Some(id));
        }
        Ok(())
    })?;
    if batch.pipelines.is_empty() {
        check.block("no_readable_pipelines", None);
    }
    // Duplicates may leave the identity map ambiguous. Do not follow its links.
    if !check.blockers.contains_key("duplicate_pipeline_or_iid") {
        check.relationships(&mut batch);
        check.retention(&mut batch);
    }
    if let Some(path) = &options.variables_snapshot {
        check.variables(path, &mut batch);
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
fn incomplete_pipelines_keep_pending_trace_blockers() {
    let trace = json!({"project_id":93,"partition_id":1,"pipeline_id":8,"job_id":9,
                       "size":1,"sha256":"a".repeat(64)});
    let mut row = json!({"id":8,"project_id":93,"partition_id":1,"jobs":[{
        "id":9,"type":"Ci::Build","stage":null,"status":"success","finished_at":"2026-01-02T03:04:05Z",
        "artifacts":[],"unarchived_trace":trace
    }]});
    let inspect = |row: &Value| {
        let mut check = Check::default();
        check.malformed(&serde_json::to_vec(row).unwrap(), None, 93);
        assert_eq!(check.counts.get("unarchived_traces"), Some(&1));
        assert_eq!(check.blockers["missing_job_stage"], 1);
        assert!(!serde_json::to_string(&check).unwrap().contains("private"));
        check
    };
    assert_eq!(inspect(&row).blockers["missing_unarchived_trace"], 1);
    let job = &mut row["jobs"][0];
    job["artifacts"] = json!([{"id":11,"type":3}]);
    job["unarchived_trace"]["size"] = json!(TRACE_LIMIT + 1);
    job["unarchived_trace"]["job_id"] = json!(10);
    let blocked = inspect(&row);
    assert_eq!(blocked.counts["archived_traces"], 1);
    for reason in [
        "unexpected_unarchived_trace",
        "unarchived_trace_mismatch",
        "unarchived_trace_too_large",
    ] {
        assert_eq!(blocked.blockers[reason], 1);
        assert!(
            blocked
                .examples
                .contains(&json!({"reason":reason,"source_id":9}))
        );
    }
    assert!(!blocked.blockers.contains_key("missing_unarchived_trace"));
    row["jobs"][0]["unarchived_trace"] = json!({"sha256":"private","size":TRACE_LIMIT+1});
    let malformed = inspect(&row);
    assert_eq!(malformed.blockers["invalid_unarchived_trace_record"], 1);
    assert_eq!(malformed.blockers["unarchived_trace_too_large"], 1);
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
            check.artifact(&artifact, Some(&folder));
            if kind == 3 {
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
