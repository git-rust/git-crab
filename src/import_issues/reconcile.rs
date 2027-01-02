//! Compares exported issues and their nested records with the live target.

use super::source::{self, Issue, StateEvent};
use crate::{
    import_export::{
        fingerprint,
        reconcile::{self, LiveLinks, NoteRow},
    },
    import_outcomes::{Ledger, Object, Receipt, Target},
    v4::metadata::Kind,
};
use anyhow::Result;
use chrono::{DateTime, NaiveDate, Utc};
use sqlx::PgConnection;
use std::{collections::BTreeMap, path::Path};
use uuid::Uuid;

/// Record types stored in `issues.ndjson`.
pub(crate) const OBJECTS: &[Object] = &[
    Object::Issues,
    Object::IssueNotes,
    Object::IssueStateEvents,
    Object::IssueLinks,
];

#[derive(sqlx::FromRow)]
struct Row {
    source_issue: i64,
    fingerprint: Vec<u8>,
    id: Option<i64>,
    iid: Option<i64>,
    title: Option<String>,
    description: Option<String>,
    author: Option<String>,
    is_closed: Option<bool>,
    closed_at: Option<DateTime<Utc>>,
    closed_by: Option<String>,
    confidential: Option<bool>,
    created_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
    start_date: Option<NaiveDate>,
    due_date: Option<NaiveDate>,
    #[sqlx(flatten)]
    links: LiveLinks,
}

impl Row {
    fn matches(&self, issue: &Issue) -> bool {
        self.iid == Some(issue.iid)
            && self.title.as_ref() == Some(&issue.title)
            && self.description.as_ref() == Some(&issue.description)
            && self.author.as_ref() == Some(&issue.author.username)
            && self.is_closed == Some(issue.closed)
            && self.closed_at == issue.closed_at
            && self.closed_by.as_ref() == issue.closed_by.as_ref().map(|actor| &actor.username)
            && self.confidential == Some(issue.confidential)
            && self.created_at == Some(issue.created_at)
            && self.updated_at == Some(issue.updated_at)
            && self.start_date == issue.start_date
            && self.due_date == issue.due_date
            && self.links.only(&issue.labels, issue.milestone)
    }

    fn target(&self) -> Option<Target> {
        self.id.map(|id| Target::new(id, self.iid))
    }
}

#[derive(sqlx::FromRow)]
struct EventRow {
    source_issue: i64,
    source_event: i64,
    source_commit: Option<String>,
    id: i64,
    author: String,
    state: String,
    created_at: DateTime<Utc>,
}

pub(crate) async fn reconcile(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
    source: &Path,
    users: &Path,
    ledger: &mut Ledger,
) -> Result<()> {
    // The importer can preserve confidential issues, so leaving one out counts as a loss.
    let Some(batch) = ledger.accept(OBJECTS, source::read(source, users, project, true)) else {
        return Ok(());
    };
    ledger.add_skips(batch.skips);
    let mut rows = issues(db, target, project).await?;
    let mut notes = notes(db, target, project).await?;
    let mut events = events(db, target, project).await?;
    for (id, mut issue) in batch.rows {
        let row = rows.remove(&id);
        let digest = fingerprint(&issue)?;
        let history = std::mem::take(&mut issue.state_events);
        // An import that predates state events keeps the receipt of the issue without them.
        let without_history = fingerprint(&issue)?;
        let receipt = row.as_ref().map(|row| Receipt {
            source_matches: row.fingerprint == digest || row.fingerprint == without_history,
            live: row.target().map(|target| (target, row.matches(&issue))),
        });
        ledger.record(Object::Issues, id, Some(&digest), receipt);
        let live = row.as_ref().map(|row| (row.target(), &row.links));
        reconcile::links(
            ledger,
            Kind::Issue,
            id,
            &issue.labels,
            issue.milestone,
            live,
        );
        let texts = std::mem::take(&mut issue.notes)
            .into_iter()
            .chain(std::mem::take(&mut issue.internal_notes));
        for (note_id, note) in texts {
            let live = notes.remove(&note_id);
            reconcile::note(ledger, Object::IssueNotes, id, note_id, &note, live)?;
        }
        for (event_id, event) in history {
            let live = events.remove(&(id, event_id));
            record_event(ledger, event_id, &event, live)?;
        }
    }
    Ok(())
}

fn record_event(
    ledger: &mut Ledger,
    id: i64,
    event: &StateEvent,
    row: Option<EventRow>,
) -> Result<()> {
    let receipt = row.map(|row| {
        let matches = row.author == event.author.username
            && row.state == event.state
            && row.source_commit == event.source_commit
            && row.created_at == event.created_at;
        Receipt {
            source_matches: true,
            live: Some((Target::new(row.id, None), matches)),
        }
    });
    let digest = fingerprint(event)?;
    ledger.record(Object::IssueStateEvents, id, Some(&digest), receipt);
    Ok(())
}

async fn issues(db: &mut PgConnection, target: Uuid, project: i64) -> Result<BTreeMap<i64, Row>> {
    let rows: Vec<Row> = sqlx::query_as(
        "SELECT r.source_issue,r.fingerprint,i.id,i.iid,i.title,i.description,i.author,i.is_closed,
                i.closed_at,i.closed_by,
                i.confidential,i.created_at,i.updated_at,i.start_date,i.due_date,
                i.milestone_id IS NOT NULL AS has_milestone,
                ARRAY(SELECT x.source_label FROM issue_labels l
                      LEFT JOIN gitlab_label_imports x ON x.label_id=l.label_id
                       AND x.target_project=r.target_project AND x.source_project=r.source_project
                      WHERE l.project_id=i.project_id AND l.issue_iid=i.iid) AS labels,
                (SELECT x.source_milestone FROM gitlab_milestone_imports x
                 WHERE x.milestone_id=i.milestone_id AND x.target_project=r.target_project
                   AND x.source_project=r.source_project) AS milestone
         FROM gitlab_issue_imports r
         LEFT JOIN forge_issues i ON i.id=r.issue_id AND i.project_id=r.target_project
         WHERE r.target_project=$1 AND r.source_project=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(|row| (row.source_issue, row))
        .collect())
}

async fn notes(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
) -> Result<BTreeMap<i64, NoteRow>> {
    let rows: Vec<NoteRow> = sqlx::query_as(
        "SELECT r.source_note,r.source_issue AS source_parent,n.id,n.author,n.body,n.created_at,n.updated_at,n.thread_id,n.imported_discussion_id,n.resolved_at,n.resolved_by,n.internal,
                n.issue_id IS NOT DISTINCT FROM i.issue_id AS parent_matches
         FROM gitlab_issue_note_imports r
         JOIN gitlab_issue_imports i USING (target_project,source_project,source_issue)
         LEFT JOIN issue_notes n ON n.id=r.note_id
         WHERE r.target_project=$1 AND r.source_project=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    Ok(rows.into_iter().map(|row| (row.source_note, row)).collect())
}

async fn events(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
) -> Result<BTreeMap<(i64, i64), EventRow>> {
    let rows: Vec<EventRow> = sqlx::query_as(
        "SELECT r.source_issue,e.gitlab_source_id AS source_event,e.source_commit,e.id,e.author,e.state,e.created_at
         FROM gitlab_issue_imports r
         JOIN issue_state_events e ON e.issue_id=r.issue_id AND e.gitlab_source_id IS NOT NULL
         WHERE r.target_project=$1 AND r.source_project=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(|row| ((row.source_issue, row.source_event), row))
        .collect())
}
