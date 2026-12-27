mod approvals;
mod closure;
pub(crate) mod external_diffs;
mod forks;
pub(crate) mod reconcile;

use crate::v4::archived_reviews::{self, DiffRefs, Metrics, Source};
use crate::{
    diff_position::Position,
    import_export::{
        self, fingerprint, read_rows,
        records::{self, Actor, LabelLink, Link, Note, Related, SourceThread},
    },
    import_outcomes::{OUTSIDE_PROJECT, Object, Skips},
    projects::git,
    v4::metadata::Kind,
};
use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgConnection, PgPool};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    path::{Path, PathBuf},
};
use uuid::Uuid;

const FORK_HISTORY: &str = "unsupported_fork_inline_history";

/// Lock every consumer of the shared note sequence before isolating its owner.
/// A closure preview takes the resource event lock between these two groups.
const REVIEW_TABLES: &[&str] = &["reviews", "review_comments", "review_diff_versions"];

/// Lock the remaining note writers before isolating the shared sequence.
const NOTE_TABLES: &[&str] = &[
    "wiki_notes",
    "issue_edit_events",
    "issue_review_mentions",
    "issue_notes",
    "issue_design_notes",
];

#[derive(clap::Args)]
pub struct ReviewOptions {
    #[command(flatten)]
    export: import_export::Options,
    /// TSV file mapping GitLab user IDs to existing GitCrab usernames.
    #[arg(long)]
    users: PathBuf,
    /// Check the batch without publishing reviews, notes or Git references.
    #[arg(long)]
    dry_run: bool,
    /// Fill missing archival patches or commit lists from the unchanged exported SHAs.
    #[arg(long)]
    refresh_history: bool,
    /// NDJSON manifest and sibling blobs for external diff versions from the same GitLab snapshot.
    #[arg(long)]
    external_diffs: Option<PathBuf>,
    /// Require complete inline history for each open or closed same-project review.
    #[arg(long, conflicts_with = "external_diffs")]
    inline_diffs: bool,
    /// Optional TSV mapping old GitLab project IDs to current local namespace/project paths.
    #[arg(long, requires = "actor")]
    projects: Option<PathBuf>,
    /// Existing account with Owner access to the target and read access to mapped sources.
    #[arg(long, requires = "projects")]
    actor: Option<String>,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
}

impl ReviewOptions {
    pub fn read_only(&self) -> bool {
        self.dry_run
    }
}

#[derive(Deserialize)]
pub(crate) struct Scope {
    id: Option<i64>,
    pub(crate) target_project_id: Option<i64>,
}
#[derive(Deserialize)]
struct Status {
    iid: i64,
    source_project_id: Option<i64>,
    state: String,
    confidential: Option<bool>,
    discussion_locked: Option<bool>,
    squash: Option<bool>,
    approvals_before_merge: Option<i64>,
    merge_when_pipeline_succeeds: Option<bool>,
}
impl Status {
    /// Why this merge request cannot continue with the same meaning in the target.
    fn restriction(
        &self,
        source: i64,
        projects: Option<&crate::import_forks::ProjectMap>,
    ) -> Option<&'static str> {
        let Some(origin) = self.source_project_id else {
            return Some("deleted_source_project");
        };
        if origin != source && !projects.is_some_and(|map| map.contains(origin)) {
            Some("unmapped_source_project")
        } else if !matches!(self.state.as_str(), "opened" | "closed" | "merged") {
            Some("unsupported_state")
        } else if self.confidential == Some(true) {
            Some("confidential_merge_request")
        } else if self.discussion_locked == Some(true) {
            Some("locked_discussion")
        } else if self.state == "opened" && self.merge_when_pipeline_succeeds == Some(true) {
            Some("scheduled_merge")
        } else if self.state == "opened" && self.approvals_before_merge.unwrap_or(0) != 0 {
            Some("required_approvals")
        } else {
            None
        }
    }
}
#[derive(Deserialize)]
struct Exported {
    latest_merge_request_diff_id: Option<i64>,
    #[serde(default, deserialize_with = "present")]
    inline_diffs: bool,
    #[serde(default, deserialize_with = "present")]
    inline_diff_ids: bool,
    approvals: Option<Vec<approvals::Exported>>,
    id: i64,
    title: String,
    description: Option<String>,
    author_id: i64,
    source_branch: String,
    target_branch: String,
    source_branch_sha: Option<String>,
    diff_head_sha: Option<String>,
    target_branch_sha: Option<String>,
    merge_request_diff: Option<DiffRefs>,
    metrics: Option<Metrics>,
    #[serde(default)]
    resource_state_events: Vec<Value>,
    merge_commit_sha: Option<String>,
    squash_commit_sha: Option<String>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    draft: Option<bool>,
    work_in_progress: Option<bool>,
    merge_params: Option<Params>,
    milestone: Option<Related>,
    milestone_id: Option<i64>,
    assignee_id: Option<i64>,
    #[serde(default)]
    merge_request_assignees: Vec<Assignee>,
    #[serde(default)]
    label_links: Vec<LabelLink>,
    #[serde(default)]
    notes: Vec<Value>,
}
#[derive(Deserialize)]
struct Params {
    force_remove_source_branch: Option<Value>,
}
#[derive(Deserialize)]
struct Assignee {
    merge_request_id: Option<i64>,
    user_id: i64,
}

#[derive(Serialize)]
struct Review {
    #[serde(skip)]
    latest_diff: Option<i64>,
    #[serde(skip)]
    approvals: Vec<approvals::Vote>,
    #[serde(skip)]
    unmapped_approvers: Vec<i64>,
    // Like votes, a closure has its own receipt. Keep legacy parent hashes stable.
    #[serde(skip)]
    closure: Option<closure::Closure>,
    #[serde(skip_serializing_if = "Option::is_none")]
    source_project: Option<i64>,
    iid: i64,
    title: String,
    description: String,
    #[serde(skip)]
    description_is_null: bool,
    author: Actor,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    source_branch: String,
    target_branch: String,
    source_sha: String,
    target_sha: String,
    draft: Option<bool>,
    remove_source: bool,
    // Only new live squash imports add a field to the receipt fingerprint.
    // Older live requests and all historical receipts keep their original hashes.
    #[serde(skip_serializing_if = "Option::is_none")]
    squash: Option<bool>,
    #[serde(skip)]
    archived_squash: bool,
    milestone: Option<i64>,
    assignee: Option<Actor>,
    labels: BTreeSet<i64>,
    notes: BTreeMap<i64, Note>,
    #[serde(skip)]
    diff_notes: BTreeMap<i64, Note>,
    #[serde(skip)]
    threads: BTreeMap<i64, SourceThread>,
    #[serde(skip_serializing_if = "Option::is_none")]
    archive: Option<Source>,
}
impl Review {
    fn receipt_fingerprint(&self) -> Result<Vec<u8>> {
        // Old receipts used the same empty text for null and "". Give both new
        // cases distinct receipts without changing any nonempty description.
        if self.description.is_empty() {
            fingerprint(&(self, self.description_is_null))
        } else {
            fingerprint(self)
        }
    }

    fn matches_receipt(&self, saved: &[u8], current: &[u8]) -> Result<bool> {
        // A legacy replay must not rewrite the live review. Strict audit
        // independently checks the live null flag against the source.
        Ok(saved == current || (self.description.is_empty() && saved == fingerprint(self)?))
    }
}

fn present<'de, D: serde::Deserializer<'de>>(d: D) -> Result<bool, D::Error> {
    serde::de::IgnoredAny::deserialize(d)?;
    Ok(true)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum History {
    Supplied,
    RequireInline,
    Audit,
}

struct Batch {
    invalid_versions: BTreeSet<i64>,
    diffs: Option<external_diffs::Manifest>,
    rows: BTreeMap<i64, Review>,
    iids: BTreeSet<i64>,
    skipped: Vec<i64>,
    skips: Skips,
}
/// Always account for supplied inline versions. A strict audit reports invalid history per review.
fn read(
    path: &Path,
    users: &BTreeMap<i64, String>,
    source: i64,
    projects: Option<&crate::import_forks::ProjectMap>,
    history: History,
) -> Result<Batch> {
    let mut batch = Batch {
        diffs: None,
        invalid_versions: BTreeSet::new(),
        rows: BTreeMap::new(),
        iids: BTreeSet::new(),
        skipped: Vec::new(),
        skips: Skips::default(),
    };
    let mut note_ids = BTreeSet::new();
    let mut event_ids = BTreeSet::new();
    read_rows(path, |line, _| {
        let scope: Scope = serde_json::from_slice(line)?;
        let source_id = scope.id.map(|id| id.to_string());
        if scope.target_project_id != Some(source) {
            batch
                .skips
                .skip(Object::MergeRequests, source_id, OUTSIDE_PROJECT);
            return Ok(());
        }
        let status: Status = serde_json::from_slice(line)?;
        ensure!(
            (1..i64::MAX).contains(&status.iid) && batch.iids.insert(status.iid),
            "invalid or duplicate source merge request IID"
        );
        let foreign = status.source_project_id.filter(|id| *id != source);
        if let Some(reason) = status.restriction(source, projects) {
            ensure!(
                history != History::RequireInline,
                "source merge request IID {} cannot import inline diffs: {reason}",
                status.iid
            );
            batch.skipped.push(status.iid);
            batch
                .skips
                .unsupported(Object::MergeRequests, source_id, reason);
            return Ok(());
        }
        let mut row: Exported = serde_json::from_slice(line)?;
        let inline = history == History::RequireInline || row.inline_diffs || row.inline_diff_ids;
        // A fork cannot supply inline versions, even with both revisions retained.
        // Audit still needs the review to compare any existing receipt and its notes.
        ensure!(
            history == History::Audit || !inline || foreign.is_none(),
            "source merge request {}: unsupported inline diff history for a fork",
            row.id
        );
        if foreign.is_some() && status.state == "opened" {
            let refs = row.merge_request_diff.as_ref();
            row.source_branch_sha = row
                .source_branch_sha
                .or(row.diff_head_sha.take())
                .or_else(|| refs.and_then(|v| v.head_commit_sha.clone()));
            row.target_branch_sha = row
                .target_branch_sha
                .or_else(|| refs.and_then(|v| v.start_commit_sha.clone()));
            if row.source_branch_sha.is_none() || row.target_branch_sha.is_none() {
                batch.skipped.push(status.iid);
                batch
                    .skips
                    .unsupported(Object::MergeRequests, source_id, "missing_branch_sha");
                return Ok(());
            }
        }
        ensure!(
            row.id > 0 && (foreign.is_some() || row.source_branch != row.target_branch),
            "invalid merge request ID or branches"
        );
        let closure = closure::read(
            &row,
            &status,
            source,
            history == History::Audit && inline,
            users,
            &mut event_ids,
            &mut batch.skips,
        )?;
        let description_is_null = row.description.is_none();
        let description = row.description.unwrap_or_default();
        records::valid_text(&row.title, 256, true)?;
        records::valid_text(&description, 65536, false)?;
        for name in [&row.source_branch, &row.target_branch] {
            records::valid_text(name, 1024, true)?;
        }
        let archive = if status.state == "opened" {
            None
        } else {
            let mut value = Source {
                state: status.state,
                refs: row.merge_request_diff.unwrap_or_default(),
                metrics: row.metrics.unwrap_or_default(),
                merge_sha: row.merge_commit_sha,
                squash_sha: row.squash_commit_sha,
            };
            value.normalize()?;
            Some(value)
        };
        let source_sha = row
            .source_branch_sha
            .unwrap_or_default()
            .to_ascii_lowercase();
        let target_sha = row
            .target_branch_sha
            .unwrap_or_default()
            .to_ascii_lowercase();
        for sha in [&source_sha, &target_sha] {
            ensure!(
                (archive.is_some() && sha.is_empty())
                    || (sha.len() == 40 && sha.bytes().all(|c| c.is_ascii_hexdigit())),
                "expected the full exported branch SHA"
            );
        }
        let remove_source = match row.merge_params.and_then(|v| v.force_remove_source_branch) {
            None => false,
            Some(Value::Bool(b)) => b,
            Some(Value::String(s)) if s == "1" || s == "true" => true,
            Some(Value::String(s)) if s == "0" || s == "false" => false,
            _ => bail!("invalid source branch removal preference"),
        };
        let mut assignee = row.assignee_id;
        for a in row.merge_request_assignees {
            ensure!(
                a.merge_request_id.is_none_or(|id| id == row.id)
                    && assignee.is_none_or(|id| id == a.user_id),
                "invalid or multiple merge request assignees"
            );
            assignee = Some(a.user_id);
        }
        let (diff_notes, mut notes): (BTreeMap<_, _>, BTreeMap<_, _>) = records::notes(
            row.notes,
            users,
            source,
            row.id,
            Kind::Review,
            &mut note_ids,
            &mut batch.skips,
        )?
        .into_iter()
        .partition(|(_, n)| n.diff.is_some());
        // A shared address denotes a thread. Do not silently group individual notes.
        let mut individual = BTreeSet::new();
        for id in notes
            .values()
            .filter_map(|n| n.individual_discussion_id.as_deref())
        {
            ensure!(individual.insert(id), "duplicate individual discussion ID");
        }
        ensure!(
            notes
                .values()
                .filter_map(|n| n.thread.as_ref())
                .all(|t| !individual.contains(t.id.as_str()))
                && diff_notes
                    .values()
                    .filter_map(|n| n.diff.as_ref())
                    .all(|d| !individual.contains(d.discussion_id.as_str())),
            "individual note conflicts with a source discussion"
        );
        let threads = notes
            .iter_mut()
            .filter_map(|(number, note)| note.thread.take().map(|thread| (*number, thread)))
            .collect();
        let (approvals, unmapped_approvers) = approvals::read(
            row.approvals.unwrap_or_default(),
            row.id,
            users,
            &mut batch.skips,
        )?;
        let review = Review {
            latest_diff: row.latest_merge_request_diff_id,
            closure,
            approvals,
            unmapped_approvers,
            source_project: foreign,
            squash: (archive.is_none() && status.squash == Some(true)).then_some(true),
            archived_squash: status.squash == Some(true)
                || archive.as_ref().is_some_and(|h| h.squash_sha.is_some()),
            threads,
            iid: status.iid,
            title: row.title,
            description,
            description_is_null,
            author: records::actor(users, row.author_id)?,
            created_at: row.created_at,
            updated_at: row.updated_at,
            source_branch: row.source_branch,
            target_branch: row.target_branch,
            source_sha,
            archive,
            target_sha,
            draft: row.draft.or(row.work_in_progress),
            remove_source,
            milestone: records::relation(
                source,
                row.milestone_id,
                row.milestone,
                Link {
                    parent: Kind::Review,
                    parent_id: row.id,
                    relation: "milestone",
                },
                &mut batch.skips,
            )?,
            assignee: assignee.map(|id| records::actor(users, id)).transpose()?,
            labels: records::labels(
                row.label_links,
                source,
                row.id,
                Kind::Review,
                &mut batch.skips,
            )?,
            notes,
            diff_notes,
        };
        if inline
            && let Err(error) = batch
                .diffs
                .get_or_insert_default()
                .add_inline(line, source, row.id, &review)
        {
            if history != History::Audit {
                return Err(error);
            }
            batch.invalid_versions.insert(row.id);
        }
        ensure!(
            batch.rows.insert(row.id, review).is_none(),
            "duplicate source merge request ID"
        );
        Ok(())
    })?;
    ensure!(
        history != History::RequireInline
            || (!batch.rows.is_empty() && batch.skips.count(Object::MergeRequests) == 0),
        "inline diffs require a complete batch of supported merge requests"
    );
    Ok(batch)
}

async fn verify(repo: &Path, name: &str, expected: &str) -> Result<()> {
    let reference = format!("refs/heads/{name}");
    ensure!(
        git()
            .args(["check-ref-format", &reference])
            .output()
            .await?
            .status
            .success(),
        "invalid branch name"
    );
    let output = git()
        .arg("--git-dir")
        .arg(repo)
        .args(["show-ref", "--hash", "--verify", &reference])
        .output()
        .await?;
    ensure!(
        output.status.success() && output.stdout.trim_ascii_end() == expected.as_bytes(),
        "target repository branch {name} does not match the exported SHA"
    );
    Ok(())
}

async fn import_diff_notes(
    db: &mut PgConnection,
    project: Uuid,
    source: i64,
    source_id: i64,
    review: Uuid,
    notes: BTreeMap<i64, Note>,
) -> Result<usize> {
    let mut added = 0;
    for (number, note) in notes {
        let hash = fingerprint(&note)?;
        let previous: Option<(i64, Option<Vec<u8>>)> = sqlx::query_as(
            "SELECT source_review,fingerprint FROM gitlab_review_note_imports
            WHERE target_project=$1 AND source_project=$2 AND source_note=$3",
        )
        .bind(project)
        .bind(source)
        .bind(number)
        .fetch_optional(&mut *db)
        .await?;
        if let Some((parent, prev)) = previous {
            ensure!(
                parent == source_id && prev.as_ref() == Some(&hash),
                "source diff note {number} changed since import"
            );
            continue;
        }
        let diff = note.diff.context("expected a diff note")?;
        sqlx::query("INSERT INTO review_threads(review_id,id,imported,resolved_at,resolved_by) VALUES($1,$2,true,$3,$4)
            ON CONFLICT(review_id,id) DO NOTHING").bind(review).bind(&diff.discussion_id).bind(diff.resolved_at)
            .bind(diff.resolved_by.map(|a|a.username)).execute(&mut *db).await?;
        let comment: i64 = sqlx::query_scalar(
            "INSERT INTO review_comments(review_id,thread_id,author,body,position,original_position,created_at,updated_at)
            SELECT review_id,id,$3,$4,$5,$6,$7,$8 FROM review_threads WHERE review_id=$1 AND id=$2 AND imported RETURNING review_comments.id",
        )
        .bind(review)
        .bind(diff.discussion_id)
        .bind(note.author.username)
        .bind(note.body)
        .bind(diff.position.into_json()?)
        .bind(diff.original_position.map(Position::into_json).transpose()?)
        .bind(note.created_at)
        .bind(note.updated_at)
        .fetch_optional(&mut *db)
        .await?
        .context("source discussion ID conflicts with a local discussion")?;
        sqlx::query("INSERT INTO gitlab_review_note_imports(target_project,source_project,source_review,source_note,comment_id,fingerprint)
            VALUES($1,$2,$3,$4,$5,$6)").bind(project).bind(source).bind(source_id).bind(number).bind(comment).bind(hash).execute(&mut *db).await?;
        added += 1;
    }
    Ok(added)
}

async fn link_source_threads(
    db: &mut PgConnection,
    project: Uuid,
    source: i64,
    source_id: i64,
    review: Uuid,
    threads: &BTreeMap<i64, SourceThread>,
) -> Result<()> {
    let recorded: Vec<i64> = sqlx::query_scalar("SELECT source_note FROM gitlab_review_note_imports
        WHERE target_project=$1 AND source_project=$2 AND source_review=$3 AND thread_fingerprint IS NOT NULL")
        .bind(project).bind(source).bind(source_id).fetch_all(&mut *db).await?;
    ensure!(
        recorded.iter().all(|id| threads.contains_key(id)),
        "source discussion membership removed since import"
    );
    for (number, thread) in threads {
        let hash = fingerprint(thread)?;
        let (comment, previous): (Option<i64>, Option<Vec<u8>>) = sqlx::query_as(
            "SELECT comment_id,thread_fingerprint FROM gitlab_review_note_imports
            WHERE target_project=$1 AND source_project=$2 AND source_review=$3 AND source_note=$4",
        )
        .bind(project)
        .bind(source)
        .bind(source_id)
        .bind(number)
        .fetch_one(&mut *db)
        .await?;
        if let Some(old) = previous {
            ensure!(
                old == hash,
                "source discussion note {number} changed since import"
            );
            continue;
        }
        if let Some(id) = comment {
            let current: Option<Option<String>> = sqlx::query_scalar(
                "SELECT thread_id FROM review_comments WHERE id=$1 AND review_id=$2 FOR UPDATE",
            )
            .bind(id)
            .bind(review)
            .fetch_optional(&mut *db)
            .await?;
            // Keep locally deleted notes and any locally started conversation with its replies.
            if current == Some(None) {
                sqlx::query(
                    "INSERT INTO review_threads(review_id,id,imported,resolved_at,resolved_by)
                    VALUES($1,$2,true,$3,$4) ON CONFLICT(review_id,id) DO NOTHING",
                )
                .bind(review)
                .bind(&thread.id)
                .bind(thread.resolved_at)
                .bind(thread.resolved_by.as_ref().map(|a| &a.username))
                .execute(&mut *db)
                .await?;
                let updated = sqlx::query(
                    "UPDATE review_comments c SET thread_id=t.id FROM review_threads t
                    WHERE c.id=$1 AND c.review_id=t.review_id AND t.id=$2 AND t.imported",
                )
                .bind(id)
                .bind(&thread.id)
                .execute(&mut *db)
                .await?;
                ensure!(
                    updated.rows_affected() == 1,
                    "source discussion ID conflicts with a local discussion"
                );
            }
        }
        sqlx::query(
            "UPDATE gitlab_review_note_imports SET thread_fingerprint=$5
            WHERE target_project=$1 AND source_project=$2 AND source_review=$3 AND source_note=$4",
        )
        .bind(project)
        .bind(source)
        .bind(source_id)
        .bind(number)
        .bind(hash)
        .execute(&mut *db)
        .await?;
    }
    Ok(())
}

async fn lock_repositories(
    tx: &mut PgConnection,
    target: &crate::repository::Repo,
    guard: &mut Option<File>,
    forks: &mut Option<forks::ForkImports<'_>>,
    source: Option<&crate::repository::Repo>,
) -> Result<()> {
    if guard.is_none() {
        let dir = File::open(&target.path).context("open target repository; check --repos")?;
        dir.try_lock()
            .context("repository is busy; retry the import")?;
        *guard = Some(dir);
    }
    if let (Some(import), Some(source)) = (forks, source) {
        import.lock_source(tx, source, target.id).await?;
    }
    Ok(())
}

pub async fn run(db: &PgPool, options: ReviewOptions) -> Result<()> {
    let mapping = options
        .projects
        .as_deref()
        .map(crate::import_forks::ProjectMap::read)
        .transpose()?;
    let source = options.export.source_project;
    let batch = read(
        &options.export.source,
        &records::users(&options.users)?,
        source,
        mapping.as_ref(),
        if options.inline_diffs {
            History::RequireInline
        } else {
            History::Supplied
        },
    )?;
    ensure!(
        options.external_diffs.is_none() || batch.diffs.is_none(),
        "cannot combine inline snapshots and an external diff manifest in the same import"
    );
    let importing_inline = batch.diffs.is_some();
    let mut diffs = options
        .external_diffs
        .as_deref()
        .map(|path| external_diffs::Manifest::read(path, source))
        .transpose()?
        .or(batch.diffs);
    if let Some(manifest) = &diffs {
        ensure!(
            manifest.reviews().all(|id| batch.rows.contains_key(id)),
            "external diff references a merge request missing from this import"
        );
    }
    let mut tx = db.begin().await?;
    let mut forks = match (mapping.as_ref(), options.actor.as_deref()) {
        (Some(mapping), Some(actor)) => Some(
            forks::ForkImports::open(&mut tx, mapping, actor, &options.repos, options.dry_run)
                .await?,
        ),
        _ => None,
    };
    let project = options.export.target(&mut tx).await?;
    if let Some(forks) = &forks {
        forks.verify_target(&mut tx, source, project).await?;
    }
    if let Some(max) = batch.iids.last() {
        sqlx::query("INSERT INTO review_counters(project_id,last_iid) VALUES($1,$2)
            ON CONFLICT(project_id) DO UPDATE SET last_iid=greatest(review_counters.last_iid,excluded.last_iid)")
            .bind(project).bind(max).execute(&mut *tx).await?;
    }
    if !batch.skipped.is_empty() {
        let overlap: Option<i64> = sqlx::query_scalar(
            "SELECT iid FROM reviews WHERE project_id=$1 AND iid=ANY($2) LIMIT 1",
        )
        .bind(project)
        .bind(&batch.skipped)
        .fetch_optional(&mut *tx)
        .await?;
        ensure!(
            overlap.is_none(),
            "a skipped source merge request already has a target IID; reconcile its state before import"
        );
    }
    let root = if forks.is_some() {
        options.repos.canonicalize()?
    } else {
        options.repos.clone()
    };
    let repo = root.join(format!("{project}.git"));
    let has_threads = batch
        .rows
        .values()
        .any(|r| !r.diff_notes.is_empty() || !r.threads.is_empty());
    // A preview publishes nothing and must not create the lock file.
    let _discussion_policy = if has_threads && !options.dry_run {
        Some(
            crate::discussion_policy::guard(&repo, false)
                .await
                .map_err(|e| anyhow::anyhow!(e.1))?,
        )
    } else {
        None
    };
    let mut guard = None;
    let mut created = 0;
    let mut existing = 0;
    let mut notes = 0;
    let mut partial_history = 0;
    let mut refreshed = 0;
    let mut approvals_imported = 0;
    let mut versions_imported = 0;
    let mut snapshots = Vec::new();
    let mut pending = Vec::new();
    let archive_repo =
        crate::repository::Repo::for_import(project, repo.clone(), options.export.owner.clone())
            .staged_in(forks.as_ref().and_then(forks::ForkImports::scratch));
    if options.dry_run {
        // An import locks the project and its counter before it inserts, so keep that order.
        crate::preview::isolate_sequences(&mut tx, REVIEW_TABLES).await?;
        if batch.rows.values().any(|review| review.closure.is_some()) {
            // A combined label and title edit records resource events before issue notes.
            crate::preview::isolate_sequences(&mut tx, &["resource_events"]).await?;
        }
        crate::preview::isolate_sequences(&mut tx, NOTE_TABLES).await?;
    } else if let Some(manifest) = &diffs {
        manifest.lock_versions(&mut tx).await?;
    }
    for (source_id, r) in batch.rows {
        let foreign_repo = match (&forks, r.source_project) {
            (Some(import), Some(n)) => Some(import.source(&mut tx, n).await?),
            _ => None,
        };
        let hash = r.receipt_fingerprint()?;
        let previous: Option<(Vec<u8>, Option<Uuid>)> = sqlx::query_as(
            "SELECT fingerprint,review_id FROM gitlab_review_imports
            WHERE target_project=$1 AND source_project=$2 AND source_review=$3",
        )
        .bind(project)
        .bind(source)
        .bind(source_id)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some((old, id)) = previous {
            ensure!(
                r.matches_receipt(&old, &hash)?,
                "source merge request {source_id} or its user mapping changed since import"
            );
            if let Some(id) = id {
                approvals::check_replay(&mut tx, id, &r.unmapped_approvers).await?;
                approvals_imported += approvals::store(&mut tx, id, &r.approvals).await?;
                if let Some(source_repo) = &foreign_repo {
                    let saved: Option<(Uuid, bool)> = sqlx::query_as(
                        "SELECT source_project_id,initial_sha IS NOT NULL FROM review_sources WHERE review_id=$1",
                    )
                    .bind(id)
                    .fetch_optional(&mut *tx)
                    .await?;
                    ensure!(
                        saved.is_some_and(|(p, _)| p == source_repo.id),
                        "local source project mapping changed since import"
                    );
                    if saved.is_some_and(|(_, initial)| initial) {
                        pending.push(id);
                    }
                }
                if let Some(history) = &r.archive {
                    if history.state == "closed" {
                        closure::apply(&mut tx, project, source, source_id, r.closure.as_ref())
                            .await?;
                    }
                    let refresh = options.refresh_history
                        && archived_reviews::incomplete(&mut tx, id).await?;
                    if refresh || diffs.as_ref().is_some_and(|m| m.has_inline(source_id)) {
                        lock_repositories(
                            &mut tx,
                            &archive_repo,
                            &mut guard,
                            &mut forks,
                            foreign_repo.as_ref(),
                        )
                        .await?;
                    }
                    if refresh
                        && archived_reviews::backfill(
                            &mut tx,
                            &archive_repo,
                            id,
                            history,
                            foreign_repo.as_ref(),
                        )
                        .await?
                    {
                        refreshed += 1;
                    }
                }
                notes += import_diff_notes(&mut tx, project, source, source_id, id, r.diff_notes)
                    .await?;
                link_source_threads(&mut tx, project, source, source_id, id, &r.threads).await?;
                if let Some(manifest) = &mut diffs {
                    versions_imported += manifest
                        .store(&mut tx, source_id, id, &archive_repo, r.archive.is_some())
                        .await?;
                }
            } else if let Some(manifest) = &diffs {
                ensure!(
                    !manifest.reviews().any(|id| *id == source_id),
                    "diff belongs to a merge request deleted after import"
                );
            }
            existing += 1;
            continue;
        }
        lock_repositories(
            &mut tx,
            &archive_repo,
            &mut guard,
            &mut forks,
            foreign_repo.as_ref(),
        )
        .await?;
        if r.archive.is_none() {
            verify(
                foreign_repo
                    .as_ref()
                    .map_or(repo.as_path(), |src| &src.path),
                &r.source_branch,
                &r.source_sha,
            )
            .await?;
            verify(&repo, &r.target_branch, &r.target_sha).await?;
        }
        let mut prepared = None;
        if let Some(src) = &foreign_repo
            && r.archive.is_none()
        {
            prepared = Some(forks::prepare(&mut tx, &archive_repo, src.id, &r).await?);
        }
        let milestone = records::milestone(&mut tx, project, source, r.milestone).await?;
        let title = crate::reviews::title_for(&mut tx, &r.title, r.draft.filter(|draft| *draft))
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?;
        let id = Uuid::new_v4();
        let inserted=sqlx::query("INSERT INTO reviews(id,project_id,author,title,description,iid,source_branch,target_branch,
            created_at,updated_at,remove_source_branch,milestone_id,imported_state,squash,description_is_null)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) ON CONFLICT(project_id,iid) DO NOTHING")
            .bind(id).bind(project).bind(r.author.username).bind(title).bind(r.description).bind(r.iid).bind(r.source_branch)
            .bind(r.target_branch).bind(r.created_at).bind(r.updated_at).bind(r.remove_source && (foreign_repo.is_none() || r.archive.is_some())).bind(milestone).bind(r.archive.as_ref().map(|h|&h.state)).bind(r.squash.unwrap_or(r.archived_squash))
            .bind(r.description_is_null).execute(&mut *tx).await?;
        ensure!(
            inserted.rows_affected() == 1,
            "target merge request !{} already exists",
            r.iid
        );
        if let Some(src) = &foreign_repo {
            sqlx::query("INSERT INTO review_sources(review_id,source_project_id,initial_sha) VALUES($1,$2,$3)").bind(id).bind(src.id).bind(prepared.as_ref().map(|p|&p.head)).execute(&mut *tx).await?;
            if let Some(snapshot) = prepared {
                snapshots.push((id, snapshot));
                pending.push(id);
            }
        }
        sqlx::query("INSERT INTO gitlab_review_imports(target_project,source_project,source_review,review_id,source_updated_at,fingerprint)
            VALUES($1,$2,$3,$4,$5,$6)").bind(project).bind(source).bind(source_id).bind(id).bind(r.updated_at).bind(hash).execute(&mut *tx).await?;
        approvals_imported += approvals::store(&mut tx, id, &r.approvals).await?;
        records::apply_metadata(
            &mut tx,
            project,
            source,
            r.iid,
            Kind::Review,
            r.labels,
            r.assignee,
        )
        .await?;
        for (number, note) in r.notes {
            let comment: i64 = sqlx::query_scalar(
                "INSERT INTO review_comments(review_id,author,body,created_at,updated_at,imported_discussion_id)
                VALUES($1,$2,$3,$4,$5,$6) RETURNING id",
            )
            .bind(id)
            .bind(note.author.username)
            .bind(note.body)
            .bind(note.created_at)
            .bind(note.updated_at)
            .bind(note.individual_discussion_id)
            .fetch_one(&mut *tx)
            .await?;
            sqlx::query("INSERT INTO gitlab_review_note_imports(target_project,source_project,source_review,source_note,comment_id)
                VALUES($1,$2,$3,$4,$5)").bind(project).bind(source).bind(source_id).bind(number).bind(comment).execute(&mut *tx).await?;
            notes += 1;
        }
        notes += import_diff_notes(&mut tx, project, source, source_id, id, r.diff_notes).await?;
        link_source_threads(&mut tx, project, source, source_id, id, &r.threads).await?;
        if let Some(h) = &r.archive
            && !archived_reviews::store(&mut tx, &archive_repo, id, h, foreign_repo.as_ref())
                .await?
        {
            partial_history += 1;
        }
        if let Some(event) = &r.closure {
            closure::apply(&mut tx, project, source, source_id, Some(event)).await?;
        }
        if let Some(manifest) = &mut diffs {
            versions_imported += manifest
                .store(&mut tx, source_id, id, &archive_repo, r.archive.is_some())
                .await?;
        }
        created += 1;
    }
    if options.dry_run {
        tx.rollback().await?;
        print!("dry run: ");
    } else {
        if versions_imported != 0
            && let Some(manifest) = &diffs
        {
            manifest.advance_sequence(&mut tx).await?;
        }
        for (id, snapshot) in snapshots {
            snapshot
                .park(&archive_repo, id)
                .map_err(|e| anyhow::anyhow!(e.1))?;
        }
        tx.commit().await?;
        drop(guard);
        forks::finish(db, &archive_repo, pending).await?;
    }
    drop(forks);
    println!(
        "{created} merge requests imported, {existing} previously imported, {notes} comments imported; {} foreign requests, {} unsupported requests, {} notes and {} external relations skipped; {partial_history} historical requests with unavailable patch or commits; {refreshed} historical snapshots supplemented; {approvals_imported} exported approvals recorded, {} unmapped approval identities skipped",
        batch
            .skips
            .count_reason(Object::MergeRequests, OUTSIDE_PROJECT),
        batch.skipped.len(),
        batch.skips.count(Object::MergeRequestNotes),
        batch.skips.count(Object::MergeRequestLinks),
        batch.skips.count(Object::MergeRequestApprovals)
    );
    let incomplete = batch.skips.count(Object::MergeRequestStateEvents);
    if incomplete != 0 {
        println!("{incomplete} merge request state events skipped for incomplete provenance");
    }
    if importing_inline {
        println!("{versions_imported} inline diff versions imported");
    } else if diffs.is_some() {
        println!("{versions_imported} external diff versions imported");
    }
    Ok(())
}
