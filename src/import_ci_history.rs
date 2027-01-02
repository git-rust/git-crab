mod preflight;
mod variables;

use crate::{
    backup, ci::secrets::Key, import_export, import_export::records::advance_identity_sequence,
    projects::git,
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use rustix::fs::{Mode, OFlags, openat};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::{Cursor, Read},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
};
use uuid::Uuid;

const ZIP_LIMIT: usize = 16 * 1024 * 1024;
const TRACE_LIMIT: usize = 8 * 1024 * 1024;

#[derive(clap::Args)]
pub struct CiHistoryOptions {
    #[command(flatten)]
    target: import_export::Options,
    #[arg(long)]
    source_instance: String,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    /// Directory of staged archive, trace, and JUnit files named <source artifact ID>.bin.
    #[arg(long)]
    files: PathBuf,
    /// Private JSON file with verified historical pipeline variables.
    #[arg(long)]
    variables_snapshot: Option<PathBuf>,
    /// Check the full frozen project inventory and require a variable snapshot for every pipeline.
    #[arg(long)]
    project_inventory: Option<PathBuf>,
    /// Keep original numeric pipeline and job URLs on a target with free IDs.
    #[arg(long)]
    preserve_source_ids: bool,
    /// Report all blockers and skipped records without changing the target.
    #[arg(long)]
    pub(crate) preflight: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Pipeline {
    project_id: i64,
    partition_id: i64,
    id: i64,
    iid: i64,
    source: i64,
    user_id: i64,
    status: String,
    sha: String,
    before_sha: Option<String>,
    #[serde(rename = "ref")]
    reference: String,
    tag: bool,
    protected: bool,
    pipeline_schedule_id: Option<i64>,
    trigger_id: Option<i64>,
    merge_request_id: Option<i64>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    started_at: Option<DateTime<Utc>>,
    finished_at: DateTime<Utc>,
    jobs: Vec<Job>,
    #[serde(skip_serializing_if = "Option::is_none")]
    parent: Option<SourceParent>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct SourceParent {
    partition_id: i64,
    id: i64,
    bridge_id: i64,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Job {
    id: i64,
    user_id: i64,
    runner_id: Option<i64>,
    #[serde(rename = "type")]
    kind: String,
    name: String,
    stage: String,
    stage_index: i32,
    status: String,
    #[serde(rename = "ref")]
    reference: String,
    tag: bool,
    when: String,
    retried: bool,
    allow_failure: bool,
    failure_reason: Option<i64>,
    created_at: DateTime<Utc>,
    queued_at: Option<DateTime<Utc>>,
    started_at: Option<DateTime<Utc>>,
    finished_at: DateTime<Utc>,
    erased_at: Option<DateTime<Utc>>,
    artifacts_expire_at: Option<DateTime<Utc>>,
    artifacts: Vec<Artifact>,
    // Omit an empty list to preserve the receipts of earlier untagged snapshots.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    tag_list: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    trigger: Option<SourceTrigger>,
    #[serde(skip_serializing_if = "Option::is_none")]
    unarchived_trace: Option<UnarchivedTrace>,
}

/// A completed job can still have a live trace in the CE builds store.
/// Its filename is derived from the verified job, never supplied by a row.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct UnarchivedTrace {
    project_id: i64,
    partition_id: i64,
    pipeline_id: i64,
    job_id: i64,
    size: usize,
    sha256: String,
}

impl UnarchivedTrace {
    fn bytes(&self, directory: &File) -> Result<Vec<u8>> {
        ensure!(
            (1..=TRACE_LIMIT).contains(&self.size),
            "invalid unarchived CI trace length"
        );
        staged_bytes(
            directory,
            format!("{}.log", self.job_id),
            self.size,
            &self.sha256,
        )
        .with_context(|| format!("verify unarchived trace for job {}", self.job_id))
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct SourceTrigger {
    include: SourceInclude,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct SourceInclude {
    local: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Artifact {
    id: i64,
    #[serde(rename = "type")]
    kind: i64,
    format: Option<i64>,
    location: Option<i64>,
    path: Option<String>,
    store: i64,
    filename: String,
    size: usize,
    sha256: String,
    accessibility: i64,
    locked: Option<i64>,
    created_at: DateTime<Utc>,
    expires_at: Option<DateTime<Utc>>,
}

#[derive(Serialize)]
struct PipelineResult {
    source_id: i64,
    target_id: Option<i64>,
    action: &'static str,
    jobs: BTreeMap<i64, i64>,
}

#[derive(Default, Serialize)]
struct Report {
    pipelines: Vec<PipelineResult>,
    skipped_metadata: usize,
    // Kept for consumers of the earlier import report.
    skipped_junit: usize,
}

#[derive(sqlx::FromRow)]
struct Receipt {
    source_digest: Vec<u8>,
    pipeline_id: Option<i64>,
    job_ids: sqlx::types::Json<BTreeMap<i64, i64>>,
}

fn lower_hex(input: &str, len: usize) -> bool {
    input.len() == len
        && input
            .bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}

fn terminal(status: &str) -> bool {
    matches!(status, "success" | "failed" | "canceled" | "skipped")
}

// CE joins the stored list with commas and parses it again. Keep the first
// occurrence of each name. Refuse quoted fragments instead of guessing how
// commas within quotes should be grouped. Never re-expand stored variables.
fn runner_tags(kind: Option<&str>, raw: &[String]) -> Option<Vec<String>> {
    if raw.len() > 50 || (!raw.is_empty() && kind != Some("Ci::Build")) {
        return None;
    }
    let mut tags = Vec::new();
    let mut seen = BTreeSet::new();
    for part in raw.iter().flat_map(|s| s.split(',')) {
        let tag = part.trim_matches(|c| matches!(c, ' ' | '\t'..='\r'));
        if tag.trim().is_empty() {
            continue;
        }
        if !label(tag) || tag.starts_with(['"', '\'']) {
            return None;
        }
        if seen.insert(tag) {
            if tags.len() == 50 {
                return None;
            }
            tags.push(tag.to_owned());
        }
    }
    Some(tags)
}

fn label(input: &str) -> bool {
    !input.is_empty() && input.len() <= 255 && !input.chars().any(char::is_control)
}

impl Pipeline {
    fn source_name(source: i64) -> Result<&'static str> {
        match source {
            1 => Ok("push"),
            4 => Ok("schedule"),
            5 => Ok("api"),
            12 => Ok("parent_pipeline"),
            _ => anyhow::bail!("unsupported pipeline source for CI history import"),
        }
    }

    async fn verify_git(&self, repo: &Path) -> Result<()> {
        let namespace = if self.tag { "tags" } else { "heads" };
        let reference = format!("refs/{namespace}/{}", self.reference);
        ensure!(
            git()
                .args(["check-ref-format", reference.as_str()])
                .output()
                .await?
                .status
                .success(),
            "invalid source ref"
        );
        let object = git()
            .arg("--git-dir")
            .arg(repo)
            .args(["cat-file", "-t", &self.sha])
            .output()
            .await?;
        ensure!(
            object.status.success() && object.stdout == b"commit\n",
            "source pipeline commit is absent"
        );
        if self.tag {
            // An ancestor is insufficient for a tag. Peel annotated tags, and never
            // resolve against a same-named branch.
            let output = git()
                .arg("--git-dir")
                .arg(repo)
                .args([
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    &format!("{reference}^{{commit}}"),
                ])
                .output()
                .await?;
            ensure!(
                output.status.success()
                    && output.stdout.strip_suffix(b"\n") == Some(self.sha.as_bytes()),
                "source pipeline tag is missing or moved"
            );
        } else {
            ensure!(
                git()
                    .arg("--git-dir")
                    .arg(repo)
                    .args(["merge-base", "--is-ancestor", &self.sha, &reference])
                    .output()
                    .await?
                    .status
                    .success(),
                "source pipeline commit is not reachable from the imported branch"
            );
        }
        for trigger in self.jobs.iter().filter_map(|job| job.trigger.as_ref()) {
            let object = format!("{}:{}", self.sha, trigger.include.local);
            let output = git()
                .arg("--git-dir")
                .arg(repo)
                .args(["cat-file", "-t", &object])
                .output()
                .await?;
            ensure!(
                output.status.success() && output.stdout == b"blob\n",
                "historical child include is absent from the source commit"
            );
        }
        Ok(())
    }
}

fn staged_bytes(directory: &File, filename: String, size: usize, sha256: &str) -> Result<Vec<u8>> {
    let fd = openat(
        directory,
        filename,
        OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK,
        Mode::empty(),
    )?;
    let file = File::from(fd);
    let meta = file.metadata()?;
    ensure!(
        meta.is_file() && meta.len() == size as u64 && size <= ZIP_LIMIT,
        "expected regular file with declared size"
    );
    let mut data = Vec::new();
    file.take(size as u64 + 1).read_to_end(&mut data)?;
    ensure!(
        data.len() == size && format!("{:x}", Sha256::digest(&data)) == sha256,
        "staged CI payload differs from declared size or SHA-256"
    );
    Ok(data)
}

impl Artifact {
    fn file_type(&self) -> Option<&'static str> {
        match self.kind {
            1 => Some("archive"),
            4 => Some("junit"),
            _ => None,
        }
    }

    fn bytes(&self, directory: &File) -> Result<Vec<u8>> {
        let data = staged_bytes(
            directory,
            format!("{}.bin", self.id),
            self.size,
            &self.sha256,
        )
        .with_context(|| format!("verify source CI artifact {}", self.id))?;
        if self.kind == 1 {
            let zip = zip::ZipArchive::new(Cursor::new(&data))
                .with_context(|| format!("source artifact {} is not a ZIP archive", self.id))?;
            ensure!(
                zip.len() <= 65535,
                "too many ZIP entries for source artifact {}",
                self.id
            );
        }
        if self.kind == 4 {
            crate::v4::validate_gzip_report(&data).map_err(|error| {
                anyhow::anyhow!("source JUnit artifact {}: {}", self.id, error.1)
            })?;
        }
        Ok(data)
    }
}

async fn insert_job(
    db: &mut PgConnection,
    pipeline: i64,
    job: &Job,
    directory: &File,
    preserve_source_ids: bool,
) -> Result<i64> {
    let bridge = job
        .trigger
        .as_ref()
        .map(|trigger| crate::ci::historical_child_include(&trigger.include.local))
        .transpose()?;
    let trace = if let Some(trace) = &job.unarchived_trace {
        trace.bytes(directory)?
    } else {
        job.artifacts
            .iter()
            .find(|file| file.kind == 3)
            .map(|file| file.bytes(directory))
            .transpose()?
            .unwrap_or_default()
    };
    let tags = runner_tags(Some(&job.kind), &job.tag_list).context("invalid runner tags")?;
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO ci_jobs
         (id,pipeline_id,name,stage,stage_index,script,after_script,tags,status,created_at,
          pending_at,started_at,finished_at,allow_failure,trace,artifacts_expire_at,bridge_includes)
         OVERRIDING SYSTEM VALUE
         VALUES(coalesce($14,nextval('ci_jobs_id_seq')),$1,$2,$3,$4,'{}','{}',$15,
                $5,$6,$7,$8,$9,$10,$11,$12,$13)
         RETURNING id",
    )
    .bind(pipeline)
    .bind(&job.name)
    .bind(&job.stage)
    .bind(job.stage_index)
    .bind(&job.status)
    .bind(job.created_at)
    .bind(job.queued_at)
    .bind(job.started_at)
    .bind(job.finished_at)
    .bind(job.allow_failure)
    .bind(trace)
    .bind(job.artifacts_expire_at)
    .bind(bridge.map(sqlx::types::Json))
    .bind(preserve_source_ids.then_some(job.id))
    .bind(&tags)
    .fetch_one(&mut *db)
    .await
    .map_err(|error| conflicting_id(error, "ci_jobs_pkey", "job", job.id))?;
    for (file, file_type) in job
        .artifacts
        .iter()
        .filter_map(|file| file.file_type().map(|file_type| (file, file_type)))
    {
        let bytes = file.bytes(directory)?;
        let digest = Sha256::digest(&bytes);
        sqlx::query(
            "INSERT INTO ci_job_artifacts(job_id,filename,data,digest,created_at,expires_at,file_type)
             VALUES($1,$2,$3,$4,$5,$6,$7)",
        )
        .bind(id)
        .bind(&file.filename)
        .bind(bytes)
        .bind(digest.as_slice())
        .bind(file.created_at)
        .bind(file.expires_at)
        .bind(file_type)
        .execute(&mut *db)
        .await?;
    }
    Ok(id)
}

fn conflicting_id(error: sqlx::Error, constraint: &str, kind: &str, source: i64) -> anyhow::Error {
    if error
        .as_database_error()
        .and_then(|error| error.constraint())
        == Some(constraint)
    {
        anyhow::anyhow!("source {kind} ID {source} is already in use")
    } else {
        error.into()
    }
}

async fn import_pipeline(
    db: &mut PgConnection,
    options: &CiHistoryOptions,
    project: Uuid,
    repo: &Path,
    pipeline: Pipeline,
    directory: &File,
    keep_latest_artifact: bool,
) -> Result<PipelineResult> {
    // The full typed snapshot includes the declared payload hashes. Verify the actual
    // supported bytes on every attempt, including a retry after local deletion.
    let digest = import_export::fingerprint(&pipeline)?;
    let receipt: Option<Receipt> = sqlx::query_as(
        "SELECT source_digest,pipeline_id,job_ids FROM gitlab_ci_pipeline_imports
         WHERE source_instance=$1 AND source_project=$2 AND source_partition=$3 AND source_id=$4",
    )
    .bind(&options.source_instance)
    .bind(pipeline.project_id)
    .bind(pipeline.partition_id)
    .bind(pipeline.id)
    .fetch_optional(&mut *db)
    .await?;
    if let Some(receipt) = receipt {
        if pipeline.tag {
            pipeline.verify_git(repo).await?;
        }
        ensure!(
            receipt.source_digest == digest,
            "source pipeline snapshot changed"
        );
        if options.preserve_source_ids {
            ensure!(
                receipt.pipeline_id.is_none_or(|id| id == pipeline.id)
                    && receipt
                        .job_ids
                        .0
                        .iter()
                        .all(|(source, target)| source == target),
                "existing CI import uses different IDs; repeat without --preserve-source-ids"
            );
        }
        for trace in pipeline
            .jobs
            .iter()
            .filter_map(|job| job.unarchived_trace.as_ref())
        {
            trace.bytes(directory)?;
        }
        for file in pipeline
            .jobs
            .iter()
            .flat_map(|job| &job.artifacts)
            .filter(|file| file.kind == 3 || file.file_type().is_some())
        {
            file.bytes(directory)?;
        }
        return Ok(PipelineResult {
            source_id: pipeline.id,
            target_id: receipt.pipeline_id,
            action: if receipt.pipeline_id.is_some() {
                "matched"
            } else {
                "removed"
            },
            jobs: receipt.job_ids.0,
        });
    }

    let (latest, has_live_history): (Option<i64>, bool) = sqlx::query_as(
        "SELECT greatest(
             max(iid), (SELECT last_iid FROM ci_pipeline_counters WHERE project_id=$1)
         ), coalesce(bool_or(NOT imported_history),false)
         FROM ci_pipelines WHERE project_id=$1",
    )
    .bind(project)
    .fetch_one(&mut *db)
    .await?;
    ensure!(!has_live_history, "target already has live CI history");
    ensure!(
        latest.is_none_or(|iid| pipeline.iid > iid),
        "new source pipeline IID does not follow existing imported history"
    );
    pipeline.verify_git(repo).await?;
    let actor: String = sqlx::query_scalar(
        "SELECT username FROM gitlab_account_imports
         WHERE source_instance=$1 AND source_user=$2 FOR KEY SHARE",
    )
    .bind(&options.source_instance)
    .bind(pipeline.user_id)
    .fetch_optional(&mut *db)
    .await?
    .context("import the source pipeline actor before importing CI history")?;
    let schedule_id = if let Some(source_schedule) = pipeline.pipeline_schedule_id {
        Some(
            sqlx::query_scalar::<_, i64>(
                "SELECT s.id FROM gitlab_ci_schedule_imports r
                 JOIN ci_pipeline_schedules s ON s.id=r.schedule_id AND s.project_id=r.target_project
                 WHERE r.target_project=$1 AND r.source_instance=$2 AND r.source_project=$3
                   AND r.source_schedule=$4 FOR KEY SHARE OF s",
            )
            .bind(project)
            .bind(&options.source_instance)
            .bind(pipeline.project_id)
            .bind(source_schedule)
            .fetch_optional(&mut *db)
            .await?
            .with_context(|| format!("import source schedule {source_schedule} before importing its CI history"))?,
        )
    } else {
        None
    };
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO ci_pipelines
         (id,iid,project_id,checkout_id,source,sha,before_sha,branch,actor,status,created_at,updated_at,
          protected_ref,schedule_id,child_depth,imported_history,tag,history_started_at,history_finished_at,keep_latest_artifact)
         OVERRIDING SYSTEM VALUE
         VALUES(coalesce($15,nextval('ci_pipelines_id_seq')),
                $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,true,$16,$17,$18,$19)
         RETURNING id",
    )
    .bind(pipeline.iid)
    .bind(project)
    .bind(Uuid::new_v4())
    .bind(Pipeline::source_name(pipeline.source)?)
    .bind(&pipeline.sha)
    .bind(&pipeline.before_sha)
    .bind(&pipeline.reference)
    .bind(actor)
    .bind(&pipeline.status)
    .bind(pipeline.created_at)
    .bind(pipeline.updated_at)
    .bind(pipeline.protected)
    .bind(schedule_id)
    .bind(i16::from(pipeline.parent.is_some()))
    .bind(options.preserve_source_ids.then_some(pipeline.id))
    .bind(pipeline.tag)
    .bind(pipeline.started_at)
    .bind(pipeline.finished_at)
    .bind(keep_latest_artifact)
    .fetch_one(&mut *db)
    .await
    .map_err(|error| conflicting_id(error, "ci_pipelines_pkey", "pipeline", pipeline.id))
    .context("insert historical pipeline with its original IID")?;
    let mut jobs = BTreeMap::new();
    for job in &pipeline.jobs {
        let job_id = insert_job(db, id, job, directory, options.preserve_source_ids)
            .await
            .with_context(|| format!("import source job {}", job.id))?;
        jobs.insert(job.id, job_id);
    }
    sqlx::query(
        "INSERT INTO ci_pipeline_counters(project_id,last_iid) VALUES($1,$2)
         ON CONFLICT(project_id) DO UPDATE SET last_iid=greatest(ci_pipeline_counters.last_iid,EXCLUDED.last_iid)",
    )
    .bind(project).bind(pipeline.iid).execute(&mut *db).await?;
    sqlx::query(
        "INSERT INTO gitlab_ci_pipeline_imports
         (source_instance,source_project,source_partition,source_id,source_digest,pipeline_id,job_ids)
         VALUES($1,$2,$3,$4,$5,$6,$7)",
    )
    .bind(&options.source_instance).bind(pipeline.project_id).bind(pipeline.partition_id)
    .bind(pipeline.id).bind(digest).bind(id).bind(sqlx::types::Json(&jobs))
    .execute(&mut *db).await?;
    Ok(PipelineResult {
        source_id: pipeline.id,
        target_id: Some(id),
        action: "imported",
        jobs,
    })
}

// Preserve IID order while distinguishing source pipelines in a rejected batch.
type PipelineKey = (i64, i64, i64);

impl Pipeline {
    fn key(&self) -> PipelineKey {
        (self.iid, self.partition_id, self.id)
    }
}

struct ChildEdge {
    parent: PipelineKey,
    bridge_id: i64,
    child: PipelineKey,
}

async fn link_child(
    db: &mut PgConnection,
    project: Uuid,
    edge: ChildEdge,
    results: &BTreeMap<PipelineKey, PipelineResult>,
) -> Result<()> {
    let parent = &results[&edge.parent];
    let child = &results[&edge.child];
    ensure!(
        (parent.action == "imported") == (child.action == "imported"),
        "historical child and parent must be imported together"
    );
    let Some(parent_id) = parent.target_id else {
        return Ok(());
    };
    let bridge = *parent
        .jobs
        .get(&edge.bridge_id)
        .context("historical bridge receipt is missing")?;
    if parent.action == "imported" {
        let child_id = child
            .target_id
            .context("historical child receipt is missing")?;
        let updated = sqlx::query(
            "UPDATE ci_jobs j SET downstream_pipeline_id=child.id
             FROM ci_pipelines parent, ci_pipelines child
             WHERE j.id=$1 AND j.pipeline_id=parent.id AND parent.id=$2 AND child.id=$3
               AND parent.project_id=$4 AND child.project_id=$4
               AND parent.imported_history AND child.imported_history
               AND parent.child_depth=0 AND child.child_depth=1
               AND j.bridge_includes IS NOT NULL AND j.bridge_strategy IS NULL
               AND j.downstream_pipeline_id IS NULL",
        )
        .bind(bridge)
        .bind(parent_id)
        .bind(child_id)
        .bind(project)
        .execute(&mut *db)
        .await?;
        ensure!(updated.rows_affected() == 1, "cannot link historical child");
    } else {
        let linked: Option<Option<i64>> = sqlx::query_scalar(
            "SELECT j.downstream_pipeline_id FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
             WHERE j.id=$1 AND p.id=$2 AND p.project_id=$3 AND p.imported_history
               AND j.bridge_includes IS NOT NULL AND j.bridge_strategy IS NULL",
        )
        .bind(bridge)
        .bind(parent_id)
        .bind(project)
        .fetch_optional(&mut *db)
        .await?;
        ensure!(
            linked == Some(child.target_id),
            "stored historical bridge link differs from its receipts"
        );
    }
    Ok(())
}

async fn target(
    db: &mut PgConnection,
    options: &CiHistoryOptions,
    lock: bool,
) -> Result<Option<Uuid>> {
    let query = "SELECT p.id FROM forge_projects p
         JOIN gitlab_repository_import_projects r ON r.target_project=p.id
         WHERE p.owner=$1 AND p.name=$2 AND p.ready AND p.visibility='private' AND NOT p.archived
           AND p.deletion_marked_at IS NULL AND r.source_instance=$3 AND r.source_id=$4";
    let query = if lock {
        format!("{query} FOR NO KEY UPDATE OF p")
    } else {
        query.to_owned()
    };
    Ok(sqlx::query_scalar(&query)
        .bind(&options.target.owner)
        .bind(&options.target.name)
        .bind(&options.source_instance)
        .bind(options.target.source_project)
        .fetch_optional(db)
        .await?)
}

pub async fn run(db: &PgPool, options: CiHistoryOptions) -> Result<()> {
    import_export::validate_source_instance(&options.source_instance)?;
    let Some(batch) = preflight::inspect(db, &options).await? else {
        return Ok(());
    };
    let preflight::Batch {
        pipelines,
        identities,
        pipeline_ids,
        job_ids,
        edges,
        locks,
        variable_snapshots,
        directory,
        skipped_metadata,
    } = batch;
    let directory = directory.context("missing artifact directory")?;
    let mut report = Report {
        skipped_metadata,
        ..Report::default()
    };
    let mut tx = db.begin().await?;
    if options.preserve_source_ids {
        // The lock excludes inserts while the preserved identities and sequences are updated.
        sqlx::query(
            "LOCK TABLE ci_pipelines,ci_jobs,ci_external_statuses IN SHARE ROW EXCLUSIVE MODE",
        )
        .execute(&mut *tx)
        .await?;
    }
    let project = target(&mut tx, &options, true).await?.context(
        "ready private writable target does not have the requested repository import receipt",
    )?;
    if options.preserve_source_ids {
        // OVERRIDING SYSTEM VALUE bypasses the ID sequence shared by jobs and statuses.
        if let Some(id) = sqlx::query_scalar::<_, i64>(
            "SELECT id FROM ci_external_statuses WHERE id = ANY($1) LIMIT 1",
        )
        .bind(job_ids.iter().copied().collect::<Vec<_>>())
        .fetch_optional(&mut *tx)
        .await?
        {
            anyhow::bail!("source job ID {id} is already in use by an external commit status");
        }
        type ImportedJobMap = sqlx::types::Json<BTreeMap<i64, i64>>;
        let prior: Vec<(i64, i64, ImportedJobMap)> = sqlx::query_as(
            "SELECT source_partition,source_id,job_ids
             FROM gitlab_ci_pipeline_imports WHERE source_instance=$1 AND source_project=$2",
        )
        .bind(&options.source_instance)
        .bind(options.target.source_project)
        .fetch_all(&mut *tx)
        .await?;
        for (partition, source, jobs) in prior {
            if identities.contains_key(&(partition, source)) {
                continue;
            }
            ensure!(
                !pipeline_ids.contains(&source),
                "source pipeline ID {source} has another receipt"
            );
            if let Some(job) = jobs.0.keys().find(|job| job_ids.contains(*job)) {
                anyhow::bail!("source job ID {job} has another receipt");
            }
        }
    }
    let repo = options.repos.join(format!("{project}.git"));
    let _guard = backup::lock_storage(&repo)?;
    let mut results = BTreeMap::new();
    for (key, pipeline) in pipelines {
        let source = pipeline.id;
        let result = import_pipeline(
            &mut tx,
            &options,
            project,
            &repo,
            pipeline,
            &directory,
            locks.get(&key).copied().unwrap_or(true),
        )
        .await
        .with_context(|| format!("import source pipeline {source}"))?;
        results.insert(key, result);
    }
    for edge in edges {
        link_child(&mut tx, project, edge, &results).await?;
    }
    for (key, locked) in locks {
        let result = &results[&key];
        if let Some(id) = result.target_id {
            let (stored, released): (bool, bool) = sqlx::query_as(
                "SELECT keep_latest_artifact,forge_ci_artifacts_released(id)
                 FROM ci_pipelines WHERE id=$1 AND project_id=$2 AND imported_history FOR SHARE",
            )
            .bind(id)
            .bind(project)
            .fetch_one(&mut *tx)
            .await?;
            ensure!(
                stored == locked && (result.action != "imported" || released != locked),
                "historical artifact retention differs from the source"
            );
        }
    }
    if let Some(&largest) = pipeline_ids.last() {
        advance_identity_sequence(&mut tx, "ci_pipelines_id_seq", largest).await?;
    }
    if let Some(&largest) = job_ids.last() {
        advance_identity_sequence(&mut tx, "ci_jobs_id_seq", largest).await?;
    }
    let key_guard = (!variable_snapshots.is_empty())
        .then(|| backup::lock_storage(&options.repos))
        .transpose()?;
    if key_guard.is_some() {
        let key = Key::load(&options.repos, db).await?;
        for (identity, snapshot) in variable_snapshots {
            let result = &results[&identities[&identity]];
            variables::attach(&mut tx, &key, &options, project, result, snapshot)
                .await
                .with_context(|| {
                    format!("import variables for source pipeline {}", result.source_id)
                })?;
        }
    }
    report.pipelines = results.into_values().collect();
    tx.commit().await?;
    println!("{}", serde_json::to_string(&report)?);
    Ok(())
}
