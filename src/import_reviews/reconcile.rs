//! Compares exported merge requests and their nested records with the live target.

use super::{FORK_HISTORY, Review, approvals};
use crate::{
    import_export::{
        fingerprint,
        reconcile::{self, LiveLinks, NoteRow},
        records,
    },
    import_inventory::strict::Source,
    import_outcomes::{Action, Ledger, Object, Receipt, Target},
    v4::metadata::Kind,
};
use anyhow::{Result, ensure};
use chrono::{DateTime, Utc};
use sqlx::PgConnection;
use std::{collections::BTreeMap, path::Path};
use uuid::Uuid;

/// Record types stored in `merge_requests.ndjson`.
pub(crate) const OBJECTS: &[Object] = &[
    Object::MergeRequests,
    Object::MergeRequestNotes,
    Object::MergeRequestLinks,
    Object::MergeRequestApprovals,
    Object::MergeRequestStateEvents,
];

#[derive(sqlx::FromRow)]
struct Row {
    source_review: i64,
    review_id: Option<Uuid>,
    deleted: bool,
    version_ids: Vec<i64>,
    base_sha: Option<String>,
    start_sha: Option<String>,
    head_sha: Option<String>,
    squash_sha: Option<String>,
    merge_sha: Option<String>,
    closed_at: Option<DateTime<Utc>>,
    source_event: Option<i64>,
    event_id: Option<i64>,
    event_fingerprint: Option<Vec<u8>>,
    event_author: Option<String>,
    event_time: Option<DateTime<Utc>>,
    merged_at: Option<DateTime<Utc>>,
    complete: bool,
    fingerprint: Vec<u8>,
    api_id: Option<i64>,
    iid: Option<i64>,
    ready_title: Option<String>,
    draft: Option<bool>,
    imported_state: Option<String>,
    squash: Option<bool>,
    remove_source_branch: Option<bool>,
    /// Path of the fork that holds the source branch.
    fork: Option<String>,
    description: Option<String>,
    description_is_null: Option<bool>,
    author: Option<String>,
    source_branch: Option<String>,
    target_branch: Option<String>,
    created_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
    #[sqlx(flatten)]
    links: LiveLinks,
}

/// The title without a draft prefix, and whether the title carries one.
#[derive(sqlx::FromRow)]
struct Title {
    ready: String,
    prefixed: bool,
}

impl Row {
    /// `fork` is the path that the project mapping gives to the source project of the request.
    fn matches(&self, review: &Review, title: &Title, fork: Option<&str>) -> bool {
        // The import never deletes a branch in a fork.
        let remove_source =
            review.remove_source && (review.source_project.is_none() || review.archive.is_some());
        self.iid == Some(review.iid)
            && self.fork.as_deref() == fork
            && self.remove_source_branch == Some(remove_source)
            && self.ready_title.as_ref() == Some(&title.ready)
            && self.draft == Some(title.prefixed || review.draft == Some(true))
            && self.imported_state.as_ref() == review.archive.as_ref().map(|archive| &archive.state)
            && self.squash == Some(review.squash.unwrap_or(review.archived_squash))
            && self.description.as_ref() == Some(&review.description)
            && self.description_is_null == Some(review.description_is_null)
            && self.author.as_ref() == Some(&review.author.username)
            && self.source_branch.as_ref() == Some(&review.source_branch)
            && self.target_branch.as_ref() == Some(&review.target_branch)
            && self.created_at == Some(review.created_at)
            && self.updated_at == Some(review.updated_at)
            && self.links.only(&review.labels, review.milestone)
    }

    fn archive_problem(&self, review: &Review) -> Option<&'static str> {
        let archive = review.archive.as_ref()?;
        if !self.complete
            || self.base_sha.is_none()
            || self.start_sha.is_none()
            || self.head_sha.is_none()
        {
            return Some("incomplete_archived_history");
        }
        (self.base_sha != archive.refs.base_commit_sha
            || self.start_sha != archive.refs.start_commit_sha
            || self.head_sha != archive.refs.head_commit_sha
            || self.merge_sha != archive.merge_sha
            || self.squash_sha != archive.squash_sha
            || self.closed_at != archive.metrics.latest_closed_at
            || self.merged_at != archive.metrics.merged_at)
            .then_some("archived_history_differs")
    }

    fn target(&self) -> Option<Target> {
        self.api_id.map(|id| Target::new(id, self.iid))
    }
}

#[derive(sqlx::FromRow)]
struct ApprovalRow {
    source_review: i64,
    source_user: i64,
    username: String,
    approved_at: DateTime<Utc>,
}

pub(crate) async fn reconcile(
    db: &mut PgConnection,
    target: Uuid,
    source: &Path,
    input: &Source<'_>,
    objects: &[Object],
    ledger: &mut Ledger,
) -> Result<()> {
    let project = input.project;
    let projects = input.projects;
    let parsed = records::users(input.users)
        .and_then(|users| super::read(source, &users, project, projects, super::History::Audit))
        .and_then(|mut batch| {
            if let Some(path) = input.external_diffs {
                let versions = batch.diffs.get_or_insert_default();
                versions.include_external(path, project)?;
                ensure!(
                    versions.reviews().all(|id| batch.rows.contains_key(id)),
                    "diff manifest references a missing or unsupported review"
                );
            }
            Ok(batch)
        });
    let Some(batch) = ledger.accept(objects, parsed) else {
        return Ok(());
    };
    let mut versions = batch.diffs.unwrap_or_default();
    ledger.add_skips(batch.skips);
    let titles = titles(db, &batch.rows).await?;
    let mut rows = reviews(db, target, project).await?;
    let mut notes = notes(db, target, project).await?;
    let mut votes = votes(db, target, project).await?;
    for ((id, mut review), title) in batch.rows.into_iter().zip(titles) {
        let row = rows.remove(&id);
        let digest = review.receipt_fingerprint()?;
        let fork = review
            .source_project
            .and_then(|id| projects.and_then(|projects| projects.path(id)));
        let receipt = if let Some(row) = &row {
            Some(Receipt {
                source_matches: review.matches_receipt(&row.fingerprint, &digest)?,
                live: row
                    .target()
                    .map(|target| (target, row.matches(&review, &title, fork))),
            })
        } else {
            None
        };
        // The content check consumes each snapshot. Keep the source IDs for
        // an independent inventory even if the first import has not run yet.
        let version_ids = input.version_inventory.then(|| versions.version_ids(id));
        let problem = if batch.invalid_versions.contains(&id) {
            Some(if review.source_project.is_some() {
                FORK_HISTORY
            } else {
                "invalid_inline_diff_history"
            })
        } else if let Some(live) = &row
            && let Some(review_id) = live.review_id
        {
            versions
                .problem(
                    db,
                    id,
                    review.latest_diff,
                    Some((review_id, &live.version_ids)),
                )
                .await?
                .or_else(|| live.archive_problem(&review))
        } else if row.is_none() {
            versions.problem(db, id, review.latest_diff, None).await?
        } else {
            None
        };
        if let Some(ids) = version_ids {
            for version in ids {
                let saved = row
                    .as_ref()
                    .filter(|r| {
                        r.review_id.is_none() || r.version_ids.binary_search(&version).is_ok()
                    })
                    .map(|r| Receipt {
                        source_matches: true,
                        live: r.review_id.map(|_| (Target::new(version, None), true)),
                    });
                // An incomplete set cannot certify any of its members.
                ledger.record_checked(
                    Object::MergeRequestDiffVersions,
                    format!("{id}:{version}"),
                    None,
                    saved,
                    problem,
                );
            }
        }
        // A missing receipt alone would suggest retrying an unsupported import.
        // Existing receipts still distinguish changed and locally deleted reviews.
        if receipt.is_none() && problem == Some(FORK_HISTORY) {
            ledger.classify(
                Object::MergeRequests,
                Some(id.to_string()),
                Action::Unsupported,
                FORK_HISTORY,
            );
        } else {
            ledger.record_checked(Object::MergeRequests, id, Some(&digest), receipt, problem);
        }
        let live = row.as_ref().map(|row| (row.target(), &row.links));
        reconcile::links(
            ledger,
            Kind::Review,
            id,
            &review.labels,
            review.milestone,
            live,
        );
        let texts = std::mem::take(&mut review.notes)
            .into_iter()
            .chain(std::mem::take(&mut review.diff_notes));
        for (note_id, mut note) in texts {
            note.thread = review.threads.remove(&note_id);
            let live = notes.remove(&note_id);
            reconcile::note(ledger, Object::MergeRequestNotes, id, note_id, &note, live)?;
        }
        for vote in &review.approvals {
            let live = votes.remove(&(id, vote.source_user));
            record_vote(ledger, id, vote, live, row.as_ref());
        }
        if let Some(event) = &review.closure {
            let hash = fingerprint(event)?;
            let receipt = row
                .as_ref()
                .filter(|r| r.source_event == Some(event.id))
                .map(|r| Receipt {
                    source_matches: r.event_fingerprint.as_ref() == Some(&hash),
                    live: r.event_id.map(|id| {
                        let matches = r.event_author.as_ref() == Some(&event.author.username)
                            && r.event_time == Some(event.created_at);
                        (Target::new(id, None), matches)
                    }),
                });
            ledger.record(
                Object::MergeRequestStateEvents,
                event.id,
                Some(&hash),
                receipt,
            );
        }
    }
    Ok(())
}

fn record_vote(
    ledger: &mut Ledger,
    review: i64,
    vote: &approvals::Vote,
    row: Option<ApprovalRow>,
    parent: Option<&Row>,
) {
    // The parent receipt survives deletion but does not identify past voters.
    let problem =
        (row.is_none() && parent.is_some_and(|r| r.deleted)).then_some("parent_review_deleted");
    let receipt = row.zip(parent.and_then(Row::target)).map(|(row, target)| {
        let matches = row.username == vote.username && row.approved_at == vote.date;
        Receipt {
            source_matches: true,
            live: Some((target, matches)),
        }
    });
    ledger.record_checked(
        Object::MergeRequestApprovals,
        approvals::source_id(review, vote.source_user),
        None,
        receipt,
        problem,
    );
}

/// The import may add a draft prefix to the exported title, so both parts compare separately.
async fn titles(db: &mut PgConnection, reviews: &BTreeMap<i64, Review>) -> Result<Vec<Title>> {
    let titles: Vec<_> = reviews.values().map(|review| review.title.trim()).collect();
    Ok(sqlx::query_as(
        "SELECT forge_ready_title(title) AS ready,forge_ready_title(title)<>title AS prefixed
         FROM unnest($1::text[]) WITH ORDINALITY AS t(title,n) ORDER BY n",
    )
    .bind(titles)
    .fetch_all(db)
    .await?)
}

async fn reviews(db: &mut PgConnection, target: Uuid, project: i64) -> Result<BTreeMap<i64, Row>> {
    let rows: Vec<Row> = sqlx::query_as(
        "SELECT i.source_review,r.id AS review_id,i.review_id IS NULL AS deleted,
                i.fingerprint,r.api_id,r.iid,forge_ready_title(r.title) AS ready_title,
                h.base_sha,h.start_sha,h.head_sha,h.merge_sha,h.squash_sha,h.closed_at,h.merged_at,
                c.source_event,c.event_id,c.fingerprint AS event_fingerprint,
                e.author AS event_author,e.created_at AS event_time,
                h.patch IS NOT NULL AND h.commits IS NOT NULL AS complete,
                ARRAY(SELECT v.id FROM review_diff_versions v
                      JOIN gitlab_review_external_diffs d ON d.version_id=v.id
                      WHERE v.review_id=r.id ORDER BY v.id) AS version_ids,
                forge_ready_title(r.title)<>r.title AS draft,r.imported_state,r.squash,
                r.remove_source_branch,
                (SELECT p.owner||'/'||p.name FROM review_sources s
                 JOIN forge_projects p ON p.id=s.source_project_id
                 WHERE s.review_id=r.id AND NOT s.detached) AS fork,
                r.description,r.description_is_null,r.author,r.source_branch,r.target_branch,r.created_at,r.updated_at,
                r.milestone_id IS NOT NULL AS has_milestone,
                ARRAY(SELECT x.source_label FROM review_labels l
                      LEFT JOIN gitlab_label_imports x ON x.label_id=l.label_id
                       AND x.target_project=i.target_project AND x.source_project=i.source_project
                      WHERE l.project_id=r.project_id AND l.review_iid=r.iid) AS labels,
                (SELECT x.source_milestone FROM gitlab_milestone_imports x
                 WHERE x.milestone_id=r.milestone_id AND x.target_project=i.target_project
                   AND x.source_project=i.source_project) AS milestone
         FROM gitlab_review_imports i
         LEFT JOIN reviews r ON r.id=i.review_id AND r.project_id=i.target_project
         LEFT JOIN gitlab_review_history h ON h.review_id=r.id
         LEFT JOIN gitlab_review_closures c ON c.target_project=i.target_project
            AND c.source_project=i.source_project AND c.source_review=i.source_review
         LEFT JOIN resource_events e ON e.id=c.event_id AND e.review_id=r.api_id
            AND e.kind='state' AND e.action='closed'
            AND NOT EXISTS (SELECT FROM resource_events other
                            WHERE other.review_id=r.api_id AND other.kind='state' AND other.id<>e.id)
         WHERE i.target_project=$1 AND i.source_project=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(|row| (row.source_review, row))
        .collect())
}

async fn notes(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
) -> Result<BTreeMap<i64, NoteRow>> {
    let rows: Vec<NoteRow> = sqlx::query_as(
        "SELECT i.source_note,i.source_review AS source_parent,c.id,c.author,c.body,c.created_at,c.updated_at,false AS internal,
                c.thread_id,c.imported_discussion_id,c.position,c.original_position,t.resolved_at,t.resolved_by,
                c.review_id IS NOT DISTINCT FROM r.review_id AND (c.thread_id IS NULL OR t.imported IS TRUE) AS parent_matches
         FROM gitlab_review_note_imports i
         JOIN gitlab_review_imports r USING (target_project,source_project,source_review)
         LEFT JOIN review_comments c ON c.id=i.comment_id
         LEFT JOIN review_threads t ON t.review_id=c.review_id AND t.id=c.thread_id
         WHERE i.target_project=$1 AND i.source_project=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    Ok(rows.into_iter().map(|row| (row.source_note, row)).collect())
}

async fn votes(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
) -> Result<BTreeMap<(i64, i64), ApprovalRow>> {
    let rows: Vec<ApprovalRow> = sqlx::query_as(
        "SELECT i.source_review,a.source_user,a.username,a.approved_at
         FROM gitlab_review_imports i JOIN gitlab_review_approvals a ON a.review_id=i.review_id
         WHERE i.target_project=$1 AND i.source_project=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(|row| ((row.source_review, row.source_user), row))
        .collect())
}
