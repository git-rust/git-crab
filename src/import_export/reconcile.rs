//! Comparison shared by the record types that issues and merge requests have in common.

use super::{
    fingerprint,
    records::{Link, Note},
};
use crate::{
    import_outcomes::{Ledger, Object, Receipt, Target},
    v4::metadata::Kind,
};
use anyhow::Result;
use chrono::{DateTime, Utc};
use serde_json::Value;
use std::collections::BTreeSet;

/// A note receipt with the live note behind it. `id` is empty when the note was deleted.
#[derive(sqlx::FromRow)]
pub(crate) struct NoteRow {
    pub source_note: i64,
    source_parent: i64,
    id: Option<i64>,
    parent_matches: bool,
    author: Option<String>,
    body: Option<String>,
    created_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
    internal: Option<bool>,
    thread_id: Option<String>,
    // Issues have thread membership only. A resolved source discussion
    // must not compare equal if the target has no resolution.
    #[sqlx(default)]
    resolved_at: Option<DateTime<Utc>>,
    #[sqlx(default)]
    resolved_by: Option<String>,
    #[sqlx(default)]
    position: Option<Value>,
    #[sqlx(default)]
    original_position: Option<Value>,
}

/// The labels and the milestone that a live record carries now, by source ID.
#[derive(sqlx::FromRow)]
pub(crate) struct LiveLinks {
    /// `None` stands for a label that did not come from the source project.
    labels: Vec<Option<i64>>,
    milestone: Option<i64>,
    has_milestone: Option<bool>,
}

impl LiveLinks {
    /// Whether every live link comes from the source record. `links` reports the missing ones.
    pub fn only(&self, labels: &BTreeSet<i64>, milestone: Option<i64>) -> bool {
        self.labels
            .iter()
            .all(|label| label.is_some_and(|label| labels.contains(&label)))
            && (self.has_milestone != Some(true)
                || (milestone.is_some() && self.milestone == milestone))
    }
}

pub(crate) fn note(
    ledger: &mut Ledger,
    object: Object,
    parent: i64,
    id: i64,
    note: &Note,
    row: Option<NoteRow>,
) -> Result<()> {
    let (thread, resolved_at, resolver, position, original) = if let Some(diff) = &note.diff {
        (
            Some(&diff.discussion_id),
            diff.resolved_at,
            diff.resolved_by.as_ref(),
            Some(diff.position.clone().into_json()?),
            diff.original_position
                .clone()
                .map(crate::diff_position::Position::into_json)
                .transpose()?,
        )
    } else if let Some(thread) = &note.thread {
        (
            Some(&thread.id),
            thread.resolved_at,
            thread.resolved_by.as_ref(),
            None,
            None,
        )
    } else {
        (None, None, None, None, None)
    };
    let receipt = row.map(|row| Receipt {
        source_matches: row.source_parent == parent,
        live: row.id.map(|id| {
            let matches = row.parent_matches
                && row.author.as_ref() == Some(&note.author.username)
                && row.body.as_ref() == Some(&note.body)
                && row.created_at == Some(note.created_at)
                && row.updated_at == Some(note.updated_at)
                && row.thread_id.as_ref() == thread
                && row.resolved_at == resolved_at
                && row.resolved_by.as_ref() == resolver.map(|actor| &actor.username)
                && row.position == position
                && row.original_position == original
                && row.internal == Some(note.internal);
            (Target::new(id, None), matches)
        }),
    });
    ledger.record(object, id, Some(&fingerprint(note)?), receipt);
    Ok(())
}

/// The parent import writes its links in the same transaction, so a missing link was removed later.
pub(crate) fn links(
    ledger: &mut Ledger,
    parent: Kind,
    parent_id: i64,
    labels: &BTreeSet<i64>,
    milestone: Option<i64>,
    live: Option<(Option<Target>, &LiveLinks)>,
) {
    let expected = labels
        .iter()
        .map(|label| ("label", *label))
        .chain(milestone.map(|milestone| ("milestone", milestone)));
    for (relation, related) in expected {
        let link = Link {
            parent,
            parent_id,
            relation,
        };
        let receipt = live.as_ref().map(|(target, live)| {
            let present = match relation {
                "label" => live.labels.contains(&Some(related)),
                _ => live.milestone == Some(related),
            };
            Receipt {
                source_matches: true,
                live: target
                    .clone()
                    .filter(|_| present)
                    .map(|target| (target, true)),
            }
        });
        ledger.record(link.object(), link.source_id(Some(related)), None, receipt);
    }
}
