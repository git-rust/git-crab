mod designs;
pub(crate) mod reconcile;
mod source;

use crate::import_export::{self, fingerprint};
use crate::import_outcomes::{OUTSIDE_PROJECT, Object};
use crate::{import_export::records, v4::metadata::Kind};
use anyhow::{Context, Result, ensure};
use sqlx::{PgConnection, PgPool};
use std::{collections::BTreeMap, path::PathBuf};
use uuid::Uuid;

#[derive(clap::Args)]
pub struct IssueOptions {
    #[command(flatten)]
    export: import_export::Options,
    /// TSV file mapping numeric GitLab user IDs to existing local usernames.
    #[arg(long)]
    users: PathBuf,
    /// Preserve confidential issues with their original visibility.
    #[arg(long)]
    include_confidential: bool,
    /// Extracted project export containing project.design.bundle and lfs-objects.
    #[arg(long)]
    design_archive: Option<PathBuf>,
}

async fn import_state_events(
    db: &mut PgConnection,
    issue: i64,
    events: BTreeMap<i64, source::StateEvent>,
) -> Result<usize> {
    let count = events.len();
    for (id, event) in events {
        sqlx::query(
            "INSERT INTO issue_state_events(issue_id,author,state,created_at,gitlab_source_id,source_commit)
                     VALUES($1,$2,$3,$4,$5,$6)",
        )
        .bind(issue)
        .bind(event.author.username)
        .bind(event.state)
        .bind(event.created_at)
        .bind(id)
        .bind(event.source_commit)
        .execute(&mut *db)
        .await
        .with_context(|| format!("insert source state event {id}; check mapped local accounts"))?;
    }
    Ok(count)
}

async fn import_notes(
    db: &mut PgConnection,
    project: Uuid,
    source: i64,
    source_issue: i64,
    issue: i64,
    notes: impl IntoIterator<Item = (i64, records::Note)>,
) -> Result<usize> {
    let mut imported = 0;
    for (source_note, note) in notes {
        let thread = note.thread.as_ref().map(|thread| thread.id.as_str());
        let resolved = note.thread.as_ref().and_then(|thread| thread.resolved_at);
        let resolver = note
            .thread
            .as_ref()
            .and_then(|thread| thread.resolved_by.as_ref());
        ensure!(
            resolved.is_some() == resolver.is_some(),
            "source issue discussion {source_note} lacks a resolution actor"
        );
        let hash = if note.internal {
            let hash = fingerprint(&(&note, thread))?;
            let prior: Option<(i64, Option<Vec<u8>>)> = sqlx::query_as(
                "SELECT source_issue,internal_fingerprint FROM gitlab_issue_note_imports
                 WHERE target_project=$1 AND source_project=$2 AND source_note=$3",
            )
            .bind(project)
            .bind(source)
            .bind(source_note)
            .fetch_optional(&mut *db)
            .await?;
            if let Some((parent, previous)) = prior {
                ensure!(
                    parent == source_issue && previous.as_ref() == Some(&hash),
                    "source internal note {source_note} changed since import"
                );
                continue;
            }
            Some(hash)
        } else {
            None
        };
        let id: i64 = sqlx::query_scalar(
            "INSERT INTO issue_notes(issue_id,body,author,created_at,updated_at,internal,thread_id,resolved_at,resolved_by,imported_discussion_id)
             SELECT $1,$2,$3,$4,$5,$6,$7,$8,$9,$10
             WHERE NOT EXISTS (
                 SELECT FROM issue_discussion_notes n
                 WHERE n.issue_id=$1 AND n.discussion_id=coalesce($7::text,$10::text)
                   AND ($10 IS NOT NULL OR n.thread_id IS NULL)
             ) RETURNING id",
        )
        .bind(issue)
        .bind(note.body)
        .bind(note.author.username)
        .bind(note.created_at)
        .bind(note.updated_at)
        .bind(note.internal)
        .bind(thread)
        .bind(resolved)
        .bind(resolver.map(|actor| &actor.username))
        .bind(note.individual_discussion_id)
        .fetch_one(&mut *db)
        .await
        .with_context(|| {
            format!("insert source note {source_note}; check mapped local accounts and duplicate discussion IDs")
        })?;
        sqlx::query(
            "INSERT INTO gitlab_issue_note_imports
            (target_project,source_project,source_issue,source_note,note_id,internal_fingerprint)
            VALUES($1,$2,$3,$4,$5,$6)",
        )
        .bind(project)
        .bind(source)
        .bind(source_issue)
        .bind(source_note)
        .bind(id)
        .bind(hash)
        .execute(&mut *db)
        .await?;
        imported += 1;
    }
    Ok(imported)
}

async fn save_resources(
    db: &mut PgConnection,
    id: i64,
    issue: &source::Issue,
    digest: &[u8],
) -> Result<bool> {
    let stored=sqlx::query("UPDATE gitlab_issue_imports m SET resources_fingerprint=$2 FROM issues i
        WHERE m.issue_id=$1 AND i.id=m.issue_id AND i.confidential=$3 AND m.resources_fingerprint IS NULL")
        .bind(id).bind(digest).bind(issue.confidential).execute(&mut *db).await?;
    ensure!(
        stored.rows_affected() == 1,
        "target visibility changed before resource import"
    );
    if let Some(url) = issue.meeting.as_ref() {
        sqlx::query("INSERT INTO issue_zoom_meetings(issue_id,url) VALUES($1,$2)")
            .bind(id)
            .bind(url)
            .execute(&mut *db)
            .await
            .context("target issue already has a meeting")?;
    }
    issue.designs.save(db, id).await?;
    Ok(!issue.designs.empty())
}

pub async fn run(db: &PgPool, options: IssueOptions) -> Result<()> {
    let options_export = &options.export;
    let source = options_export.source_project;
    let mut batch = source::read(
        &options_export.source,
        &options.users,
        source,
        options.include_confidential,
    )?;
    let bundle = designs::prepare(options.design_archive.as_deref(), &mut batch).await?;
    let mut save_bundle = false;
    let mut tx = db.begin().await?;
    let project = options_export.target(&mut tx).await?;
    if let Some(iid) = batch.high_iid {
        sqlx::query("INSERT INTO issue_counters(project_id,last_iid) VALUES($1,$2)
          ON CONFLICT(project_id) DO UPDATE SET last_iid=greatest(issue_counters.last_iid,excluded.last_iid)")
          .bind(project).bind(iid).execute(&mut *tx).await?;
    }
    if !batch.restricted_iids.is_empty() {
        let conflict: Option<i64> = sqlx::query_scalar(
            "SELECT iid FROM forge_issues WHERE project_id=$1 AND iid=ANY($2) LIMIT 1",
        )
        .bind(project)
        .bind(&batch.restricted_iids)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(iid) = conflict {
            anyhow::bail!(
                "restricted source issue #{iid} already has a target issue; review its visibility before migration"
            );
        }
    }
    let mut created = 0;
    let mut existing = 0;
    let mut notes = 0;
    let mut events = 0;
    type ImportedIssue = (Option<i64>, Vec<u8>, Option<Vec<u8>>, Option<String>);
    for (source_issue, mut issue) in batch.rows {
        let hash = fingerprint(&issue)?;
        let resources = fingerprint(&(&issue.meeting, &issue.designs))?;
        let previous: Option<ImportedIssue> = sqlx::query_as(
            "SELECT issue_id,fingerprint,resources_fingerprint,imported_from FROM gitlab_issue_imports
            WHERE target_project=$1 AND source_project=$2 AND source_issue=$3 FOR UPDATE",
        )
        .bind(project)
        .bind(source)
        .bind(source_issue)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some((issue_id, previous, prior_resources, prior_source)) = previous {
            if let Some(origin) = issue.imported_from {
                if let Some(prior) = prior_source {
                    ensure!(
                        prior == origin,
                        "source issue {source_issue} import source changed since import"
                    );
                } else {
                    sqlx::query(
                        "UPDATE gitlab_issue_imports SET imported_from=$4
                         WHERE target_project=$1 AND source_project=$2 AND source_issue=$3",
                    )
                    .bind(project)
                    .bind(source)
                    .bind(source_issue)
                    .bind(origin)
                    .execute(&mut *tx)
                    .await?;
                }
            }
            if let Some(prior) = prior_resources {
                ensure!(
                    prior == resources,
                    "source issue {source_issue} resources or design author mapping changed since import"
                );
            } else if issue.meeting.is_some() || !issue.designs.empty() {
                let id = issue_id.context("target issue was deleted; cannot backfill resources")?;
                save_bundle |= save_resources(&mut tx, id, &issue, &resources).await?;
            }
            if previous != hash {
                // Older receipts either have no events or only the manual ones.
                // Backfill only against the exact, still-intact earlier set.
                let mut history = std::mem::take(&mut issue.state_events);
                if previous != fingerprint(&issue)? {
                    issue.state_events = history
                        .extract_if(.., |_, e| e.source_commit.is_none())
                        .collect();
                }
                ensure!(
                    !history.is_empty() && previous == fingerprint(&issue)?,
                    "source issue {source_issue} or its user mapping changed since import{}",
                    if issue.start_date.is_some() {
                        ", or the earlier import did not record the start date"
                    } else {
                        ""
                    }
                );
                let id =
                    issue_id.context("target issue was deleted; cannot backfill state events")?;
                sqlx::query("SELECT id FROM issues WHERE id=$1 FOR UPDATE")
                    .bind(id)
                    .fetch_one(&mut *tx)
                    .await?;
                let prior:Vec<Option<i64>>=sqlx::query_scalar(
                    "SELECT gitlab_source_id FROM issue_state_events WHERE issue_id=$1 ORDER BY gitlab_source_id FOR UPDATE",
                ).bind(id).fetch_all(&mut *tx).await?;
                ensure!(
                    prior
                        .into_iter()
                        .eq(issue.state_events.keys().copied().map(Some)),
                    "target issue #{} already has different state events; cannot backfill history",
                    issue.iid
                );
                events += import_state_events(&mut tx, id, history).await?;
                sqlx::query(
                    "UPDATE gitlab_issue_imports SET fingerprint=$4
                     WHERE target_project=$1 AND source_project=$2 AND source_issue=$3",
                )
                .bind(project)
                .bind(source)
                .bind(source_issue)
                .bind(hash)
                .execute(&mut *tx)
                .await?;
            }
            if !issue.internal_notes.is_empty() {
                let id =
                    issue_id.context("target issue was deleted; cannot backfill internal notes")?;
                notes += import_notes(
                    &mut tx,
                    project,
                    source,
                    source_issue,
                    id,
                    issue.internal_notes,
                )
                .await?;
            }
            existing += 1;
            continue;
        }
        let milestone = records::milestone(&mut tx, project, source, issue.milestone).await?;
        let id:i64=sqlx::query_scalar("INSERT INTO forge_issues(project_id,iid,title,description,author,created_at,updated_at,
            is_closed,closed_at,closed_by,due_date,milestone_id,confidential,description_is_null,start_date)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
            ON CONFLICT(project_id,iid) DO NOTHING RETURNING id")
            .bind(project).bind(issue.iid).bind(&issue.title).bind(&issue.description).bind(&issue.author.username)
            .bind(issue.created_at).bind(issue.updated_at).bind(issue.closed).bind(issue.closed_at)
            .bind(issue.closed_by.as_ref().map(|actor|&actor.username)).bind(issue.due_date).bind(milestone).bind(issue.confidential).bind(issue.description_is_null)
            .bind(issue.start_date)
            .fetch_optional(&mut *tx).await.with_context(||format!("insert source issue {source_issue}; check mapped local accounts"))?
            .with_context(||format!("target issue #{} already exists",issue.iid))?;
        sqlx::query("INSERT INTO gitlab_issue_imports(target_project,source_project,source_issue,issue_id,fingerprint,imported_from)
            VALUES($1,$2,$3,$4,$5,$6)").bind(project).bind(source).bind(source_issue).bind(id).bind(hash).bind(issue.imported_from).execute(&mut *tx).await?;
        save_bundle |= save_resources(&mut tx, id, &issue, &resources).await?;
        records::apply_metadata(
            &mut tx,
            project,
            source,
            issue.iid,
            Kind::Issue,
            issue.labels,
            issue.assignee,
        )
        .await?;
        notes += import_notes(
            &mut tx,
            project,
            source,
            source_issue,
            id,
            issue.notes.into_iter().chain(issue.internal_notes),
        )
        .await?;
        events += import_state_events(&mut tx, id, issue.state_events).await?;
        created += 1;
    }
    if save_bundle {
        let (bundle, count) = bundle.context("missing verified design repository")?;
        designs::save_bundle(&mut tx, project, bundle, count).await?;
    }
    tx.commit().await?;
    println!(
        "{created} issues imported, {existing} previously imported, {notes} notes imported; {} foreign issues, {} restricted or unsupported issues, {} notes and {} external relations skipped; {events} state events imported, {} unverified or unsupported state events skipped",
        batch.skips.count_reason(Object::Issues, OUTSIDE_PROJECT),
        batch.restricted_iids.len(),
        batch.skips.count(Object::IssueNotes),
        batch.skips.count(Object::IssueLinks),
        batch.skips.count(Object::IssueStateEvents),
    );
    Ok(())
}
