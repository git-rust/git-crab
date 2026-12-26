//! Compares exported merge requests and their nested records with the live target.

use super::{Review, approvals};
use crate::{
    import_export::{
        fingerprint,
        reconcile::{self, LiveLinks, NoteRow},
        records,
    },
    import_forks::ProjectMap,
    import_outcomes::{Ledger, Object, Receipt, Target},
    v4::metadata::Kind,
};
use anyhow::Result;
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
];

#[derive(sqlx::FromRow)]
struct Row {
    source_review: i64,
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
            && self.author.as_ref() == Some(&review.author.username)
            && self.source_branch.as_ref() == Some(&review.source_branch)
            && self.target_branch.as_ref() == Some(&review.target_branch)
            && self.created_at == Some(review.created_at)
            && self.updated_at == Some(review.updated_at)
            && self.links.only(&review.labels, review.milestone)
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
    project: i64,
    source: &Path,
    users: &Path,
    projects: Option<&ProjectMap>,
    ledger: &mut Ledger,
) -> Result<()> {
    let parsed = records::users(users)
        .and_then(|users| super::read(source, &users, project, projects, false));
    let Some(batch) = ledger.accept(OBJECTS, parsed) else {
        return Ok(());
    };
    ledger.add_skips(batch.skips);
    let titles = titles(db, &batch.rows).await?;
    let mut rows = reviews(db, target, project).await?;
    let mut notes = notes(db, target, project).await?;
    let mut votes = votes(db, target, project).await?;
    for ((id, mut review), title) in batch.rows.into_iter().zip(titles) {
        let row = rows.remove(&id);
        let digest = fingerprint(&review)?;
        let fork = review
            .source_project
            .and_then(|id| projects.and_then(|projects| projects.path(id)));
        let receipt = row.as_ref().map(|row| Receipt {
            source_matches: row.fingerprint == digest,
            live: row
                .target()
                .map(|target| (target, row.matches(&review, &title, fork))),
        });
        ledger.record(Object::MergeRequests, id, Some(&digest), receipt);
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
        let parent = row.as_ref().and_then(Row::target);
        for vote in &review.approvals {
            let live = votes.remove(&(id, vote.source_user));
            record_vote(ledger, id, vote, live, parent.clone());
        }
    }
    Ok(())
}

fn record_vote(
    ledger: &mut Ledger,
    review: i64,
    vote: &approvals::Vote,
    row: Option<ApprovalRow>,
    parent: Option<Target>,
) {
    let receipt = row.zip(parent).map(|(row, target)| {
        let matches = row.username == vote.username && row.approved_at == vote.date;
        Receipt {
            source_matches: true,
            live: Some((target, matches)),
        }
    });
    ledger.record(
        Object::MergeRequestApprovals,
        approvals::source_id(review, vote.source_user),
        None,
        receipt,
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
        "SELECT i.source_review,i.fingerprint,r.api_id,r.iid,forge_ready_title(r.title) AS ready_title,
                forge_ready_title(r.title)<>r.title AS draft,r.imported_state,r.squash,
                r.remove_source_branch,
                (SELECT p.owner||'/'||p.name FROM review_sources s
                 JOIN projects p ON p.id=s.source_project_id
                 WHERE s.review_id=r.id AND NOT s.detached) AS fork,
                r.description,r.author,r.source_branch,r.target_branch,r.created_at,r.updated_at,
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
                c.thread_id,c.position,c.original_position,t.resolved_at,t.resolved_by,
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
