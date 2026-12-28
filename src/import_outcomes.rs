//! Structured results of an import: what the importers skip and how the target compares to the source.

use anyhow::Result;
use data_encoding::HEXLOWER;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};

/// Source record types that the importers account for one by one.
#[derive(
    Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize, sqlx::Type,
)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum Object {
    Labels,
    Milestones,
    Issues,
    IssueNotes,
    IssueStateEvents,
    IssueLinks,
    MergeRequests,
    MergeRequestDiffVersions,
    MergeRequestNotes,
    MergeRequestLinks,
    MergeRequestApprovals,
    MergeRequestStateEvents,
    Releases,
    ReleaseLinks,
    ProjectMembers,
    ProjectPolicies,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Action {
    /// The live target row matches the source record.
    Verified,
    /// The source or the target content differs from what was imported.
    Changed,
    /// The import happened, and the target row is gone.
    LocallyDeleted,
    /// Nothing in the target records an import of this source record.
    Absent,
    /// The source does not identify the record unambiguously.
    Ambiguous,
    /// The record is outside the scope of this import.
    Skipped,
    /// GitCrab cannot represent the record.
    Unsupported,
}

impl Action {
    /// Whether the outcome follows from comparing the source record with its import receipt.
    fn has_receipt(self) -> bool {
        matches!(self, Self::Verified | Self::Changed | Self::LocallyDeleted)
    }
}

pub(crate) const OUTSIDE_PROJECT: &str = "outside_source_project";
pub(crate) const OTHER_PARENT: &str = "attached_to_another_record";
pub(crate) const UNMAPPED_USER: &str = "unmapped_user";

/// Preserve the operator diagnostic. Only a fixed reason may enter a shared report.
#[derive(Debug)]
pub(crate) enum HistoryError {
    UnmappedUser(i64),
    ManualClosureCount { review: i64, count: usize },
}

impl std::fmt::Display for HistoryError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnmappedUser(id) => write!(f, "no local username mapped for source user {id}"),
            Self::ManualClosureCount { review, .. } => write!(
                f,
                "expected a single manual closure event for source merge request {review}"
            ),
        }
    }
}

impl std::error::Error for HistoryError {}

impl HistoryError {
    fn reason(&self, objects: &[Object]) -> Option<(Object, &'static str)> {
        match self {
            // Nonpositive IDs cannot occur in a valid user mapping.
            Self::UnmappedUser(..=0) => None,
            // The missing actor may belong to any nested record in this file.
            Self::UnmappedUser(_) => objects
                .iter()
                .copied()
                .find(|o| matches!(o, Object::Issues | Object::MergeRequests))
                .map(|object| (object, UNMAPPED_USER)),
            Self::ManualClosureCount { count, .. } => {
                let reason = if *count == 0 {
                    "missing_manual_closure_event"
                } else {
                    "ambiguous_manual_closure"
                };
                Some((Object::MergeRequestStateEvents, reason))
            }
        }
    }
}

pub(crate) struct Skip {
    object: Object,
    source_id: Option<String>,
    action: Action,
    reason: &'static str,
}

/// Records that an importer leaves out, in source order.
#[derive(Default)]
pub(crate) struct Skips(Vec<Skip>);

impl Skips {
    /// Leave out a record that belongs to another scope.
    pub fn skip(&mut self, object: Object, source_id: Option<String>, reason: &'static str) {
        self.push(object, source_id, Action::Skipped, reason);
    }

    /// Leave out a record that GitCrab cannot represent.
    pub fn unsupported(&mut self, object: Object, source_id: Option<String>, reason: &'static str) {
        self.push(object, source_id, Action::Unsupported, reason);
    }

    fn push(
        &mut self,
        object: Object,
        source_id: Option<String>,
        action: Action,
        reason: &'static str,
    ) {
        self.0.push(Skip {
            object,
            source_id,
            action,
            reason,
        });
    }

    pub fn count(&self, object: Object) -> usize {
        self.0.iter().filter(|skip| skip.object == object).count()
    }

    pub fn count_reason(&self, object: Object, reason: &str) -> usize {
        self.0
            .iter()
            .filter(|skip| skip.object == object && skip.reason == reason)
            .count()
    }
}

/// The local record that an import receipt points to.
#[derive(Clone, Default, Serialize)]
pub(crate) struct Target {
    pub id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub iid: Option<i64>,
}

impl Target {
    pub fn new(id: impl ToString, iid: Option<i64>) -> Self {
        Self {
            id: id.to_string(),
            iid,
        }
    }
}

/// An import receipt together with the state of the live row behind it.
pub(crate) struct Receipt {
    /// The source record still has the content that was imported.
    pub source_matches: bool,
    /// The live row and whether its content matches the source record.
    pub live: Option<(Target, bool)>,
}

#[derive(Serialize)]
pub(crate) struct Outcome {
    object: Object,
    source_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    target: Option<Target>,
    action: Action,
    reason: &'static str,
    /// SHA-256 of the normalized source content. Identifies the content without revealing it.
    #[serde(skip_serializing_if = "Option::is_none")]
    source_sha256: Option<String>,
}

/// Whether the source export contained the file that holds a record type.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Presence {
    Absent,
    Empty,
    Present,
    Unreadable,
}

#[derive(Serialize)]
pub(crate) struct Summary {
    pub source: Presence,
    #[serde(skip)]
    pub source_reason: Option<&'static str>,
    pub records: usize,
    pub identities_sha256: String,
    pub outcomes: BTreeMap<Action, BTreeMap<&'static str, usize>>,
}

/// Every source record of one project with its outcome.
#[derive(Default)]
pub(crate) struct Ledger {
    outcomes: Vec<Outcome>,
    sources: BTreeMap<Object, Presence>,
    source_reasons: BTreeMap<Object, &'static str>,
    /// Parser messages may quote source data, so they go to the private details only.
    errors: Vec<String>,
}

impl Ledger {
    /// Declare record types that share one source file.
    pub fn source(&mut self, objects: &[Object], presence: Presence) {
        for object in objects {
            self.sources.insert(*object, presence);
            self.source_reasons.remove(object);
        }
    }

    /// Take the parsed source records, or note that the source cannot be reconciled.
    pub fn accept<T>(&mut self, objects: &[Object], parsed: Result<T>) -> Option<T> {
        match parsed {
            Ok(records) => {
                self.source(objects, Presence::Present);
                Some(records)
            }
            Err(error) => {
                self.source(objects, Presence::Unreadable);
                if let Some((object, reason)) = error
                    .downcast_ref::<HistoryError>()
                    .and_then(|cause| cause.reason(objects))
                {
                    self.source_reasons.insert(object, reason);
                }
                self.errors.push(format!("{error:#}"));
                None
            }
        }
    }

    pub fn add_skips(&mut self, skips: Skips) {
        self.outcomes
            .extend(skips.0.into_iter().map(|skip| Outcome {
                object: skip.object,
                source_id: skip.source_id,
                target: None,
                action: skip.action,
                reason: skip.reason,
                source_sha256: None,
            }));
    }

    pub fn record(
        &mut self,
        object: Object,
        source_id: impl ToString,
        content: Option<&[u8]>,
        receipt: Option<Receipt>,
    ) {
        self.record_checked(object, source_id, content, receipt, None);
    }

    /// Keep a nested verification failure on its parent without double-counting it.
    pub fn record_checked(
        &mut self,
        object: Object,
        source_id: impl ToString,
        content: Option<&[u8]>,
        receipt: Option<Receipt>,
        problem: Option<&'static str>,
    ) {
        let (action, reason, target) = match receipt {
            // Invalid nested history cannot be fixed by retrying the same input.
            None => (Action::Absent, problem.unwrap_or("no_import_receipt"), None),
            Some(Receipt { live: None, .. }) => {
                (Action::LocallyDeleted, "imported_target_deleted", None)
            }
            Some(Receipt {
                source_matches: false,
                live: Some((target, _)),
            }) => (Action::Changed, "source_changed_since_import", Some(target)),
            Some(Receipt {
                live: Some((target, false)),
                ..
            }) => (Action::Changed, "live_content_differs", Some(target)),
            Some(Receipt {
                live: Some((target, true)),
                ..
            }) => (Action::Verified, "matched", Some(target)),
        };
        let (action, reason) = match (action, problem) {
            (Action::Verified | Action::Changed, Some(reason)) => (Action::Changed, reason),
            _ => (action, reason),
        };
        self.classify(object, Some(source_id.to_string()), action, reason);
        if let Some(outcome) = self.outcomes.last_mut() {
            outcome.target = target;
            outcome.source_sha256 = content.map(|digest| HEXLOWER.encode(digest));
        }
    }

    pub fn classify(
        &mut self,
        object: Object,
        source_id: Option<String>,
        action: Action,
        reason: &'static str,
    ) {
        self.outcomes.push(Outcome {
            object,
            source_id,
            target: None,
            action,
            reason,
            source_sha256: None,
        });
    }

    /// Report live import receipts that the source does not explain. Such a receipt replaces the
    /// outcome of a record that the importer leaves out, so that every identity counts once.
    pub fn expose(&mut self, receipts: impl IntoIterator<Item = (Object, String)>) {
        let mut unexpected: BTreeSet<_> = receipts
            .into_iter()
            // The records of an unreadable source are unknown, which is a problem of its own.
            .filter(|(object, _)| self.sources.get(object) != Some(&Presence::Unreadable))
            .collect();
        for outcome in &self.outcomes {
            if let (true, Some(id)) = (outcome.action.has_receipt(), &outcome.source_id) {
                unexpected.remove(&(outcome.object, id.clone()));
            }
        }
        self.outcomes.retain(|outcome| {
            let id = outcome.source_id.clone().unwrap_or_default();
            !unexpected.contains(&(outcome.object, id))
        });
        for (object, id) in unexpected {
            self.classify(
                object,
                Some(id),
                Action::Changed,
                "unexpected_import_receipt",
            );
        }
    }

    /// Outcomes in an order that does not depend on the source file or the database.
    pub fn sorted(&mut self) -> &[Outcome] {
        self.outcomes.sort_by(|a, b| {
            (a.object, &a.source_id, a.action, a.reason).cmp(&(
                b.object,
                &b.source_id,
                b.action,
                b.reason,
            ))
        });
        &self.outcomes
    }

    /// Counts and digests only. Safe to share outside the private migration directory.
    pub fn summaries(&self) -> BTreeMap<Object, Summary> {
        let mut identities: BTreeMap<Object, Vec<&str>> = BTreeMap::new();
        let mut summaries: BTreeMap<Object, Summary> = self
            .sources
            .iter()
            .map(|(object, presence)| {
                let summary = Summary {
                    source: *presence,
                    source_reason: self.source_reasons.get(object).copied(),
                    records: 0,
                    identities_sha256: String::new(),
                    outcomes: BTreeMap::new(),
                };
                (*object, summary)
            })
            .collect();
        for outcome in &self.outcomes {
            let Some(summary) = summaries.get_mut(&outcome.object) else {
                continue;
            };
            summary.records += 1;
            *summary
                .outcomes
                .entry(outcome.action)
                .or_default()
                .entry(outcome.reason)
                .or_default() += 1;
            identities
                .entry(outcome.object)
                .or_default()
                .push(outcome.source_id.as_deref().unwrap_or("null"));
        }
        for (object, summary) in &mut summaries {
            summary.identities_sha256 =
                identities_sha256(identities.remove(object).unwrap_or_default());
            if summary.source == Presence::Present && summary.records == 0 {
                summary.source = Presence::Empty;
            }
        }
        summaries
    }

    pub fn details(&mut self) -> Result<Vec<u8>> {
        let mut lines = Vec::new();
        for error in &self.errors {
            serde_json::to_writer(&mut lines, &serde_json::json!({"source_error": error}))?;
            lines.push(b'\n');
        }
        for outcome in self.sorted() {
            serde_json::to_writer(&mut lines, outcome)?;
            lines.push(b'\n');
        }
        Ok(lines)
    }
}

/// Digest of the record identities, one per line in byte order. `LC_ALL=C sort | sha256sum` agrees.
pub(crate) fn identities_sha256(mut identities: Vec<&str>) -> String {
    identities.sort_unstable();
    let mut hash = Sha256::new();
    for identity in identities {
        hash.update(identity);
        hash.update(b"\n");
    }
    HEXLOWER.encode(&hash.finalize())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn receipt(source_matches: bool, live: Option<bool>) -> Option<Receipt> {
        Some(Receipt {
            source_matches,
            live: live.map(|matches| (Target::default(), matches)),
        })
    }

    #[test]
    fn receipts_map_to_distinct_outcomes() {
        let mut ledger = Ledger::default();
        ledger.source(&[Object::Issues], Presence::Present);
        for (id, state) in [
            (1, None),
            (2, receipt(true, None)),
            (3, receipt(false, Some(true))),
            (4, receipt(true, Some(false))),
            (5, receipt(true, Some(true))),
        ] {
            ledger.record(Object::Issues, id, None, state);
        }
        let actions: Vec<_> = ledger
            .sorted()
            .iter()
            .map(|outcome| (outcome.action, outcome.reason))
            .collect();
        assert_eq!(
            actions,
            [
                (Action::Absent, "no_import_receipt"),
                (Action::LocallyDeleted, "imported_target_deleted"),
                (Action::Changed, "source_changed_since_import"),
                (Action::Changed, "live_content_differs"),
                (Action::Verified, "matched"),
            ]
        );
    }

    #[test]
    fn unexplained_receipts_replace_a_skip_and_count_once() {
        let mut skips = Skips::default();
        skips.unsupported(Object::Issues, Some("1".to_owned()), UNMAPPED_USER);
        skips.unsupported(Object::Issues, Some("2".to_owned()), UNMAPPED_USER);
        let mut ledger = Ledger::default();
        ledger.source(&[Object::Issues], Presence::Present);
        ledger.source(&[Object::Labels], Presence::Absent);
        ledger.source(&[Object::Releases], Presence::Unreadable);
        ledger.add_skips(skips);
        ledger.record(Object::Issues, 3, None, receipt(true, Some(true)));
        ledger.expose(
            [
                (Object::Issues, "1"),
                (Object::Issues, "3"),
                (Object::Issues, "99/3"),
                (Object::Labels, "7"),
                (Object::Releases, "v1"),
            ]
            .map(|(object, id)| (object, id.to_owned())),
        );
        let outcomes: Vec<_> = ledger
            .sorted()
            .iter()
            .map(|outcome| (outcome.object, outcome.source_id.as_deref(), outcome.action))
            .collect();
        assert_eq!(
            outcomes,
            [
                (Object::Labels, Some("7"), Action::Changed),
                (Object::Issues, Some("1"), Action::Changed),
                (Object::Issues, Some("2"), Action::Unsupported),
                (Object::Issues, Some("3"), Action::Verified),
                (Object::Issues, Some("99/3"), Action::Changed),
            ]
        );
    }

    #[test]
    fn identities_ignore_order_and_reveal_replacements() {
        let digest = identities_sha256(vec!["10", "9"]);
        assert_eq!(digest, identities_sha256(vec!["9", "10"]));
        assert_ne!(digest, identities_sha256(vec!["9", "11"]));
        // printf '10\n9\n' | sha256sum
        assert_eq!(digest, HEXLOWER.encode(&Sha256::digest(b"10\n9\n")));
    }

    #[test]
    fn empty_and_absent_sources_stay_distinct() {
        let mut ledger = Ledger::default();
        ledger.source(&[Object::Labels], Presence::Present);
        ledger.source(&[Object::Issues], Presence::Absent);
        let summaries = ledger.summaries();
        assert_eq!(summaries[&Object::Labels].source, Presence::Empty);
        assert_eq!(summaries[&Object::Issues].source, Presence::Absent);
    }
}
