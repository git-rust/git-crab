//! The reviewed statement of what the source project contains.

use crate::import_outcomes::{Action, Object, Presence, Summary};
use anyhow::{Context, Result, ensure};
use data_encoding::HEXLOWER;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, fs::File, io::Read, path::Path};

const FORMAT_VERSION: u32 = 1;
/// The planner, the runner and the audit accept the same manifests.
pub(crate) const SIZE_LIMIT: usize = 4 * 1024 * 1024;

/// Read a manifest without trusting its size.
pub(crate) fn read_limited(path: &Path) -> Result<Vec<u8>> {
    let file = File::open(path).with_context(|| format!("open {}", path.display()))?;
    ensure!(
        file.metadata()?.is_file(),
        "expected a regular source manifest file"
    );
    let mut bytes = Vec::new();
    file.take(SIZE_LIMIT as u64 + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= SIZE_LIMIT, "source manifest exceeds 4 MiB");
    Ok(bytes)
}

/// A migration manifest also describes stores and namespaces, which this check does not need.
#[derive(Deserialize)]
struct Document {
    format_version: u32,
    projects: Vec<Project>,
}

/// Unknown record types fail to parse, so a manifest cannot require something nobody checks.
#[derive(Deserialize)]
struct Project {
    source_project: i64,
    relations: BTreeMap<Object, Expected>,
    /// Record counts of export files that GitCrab does not import, acknowledged by the operator.
    #[serde(default)]
    untracked: BTreeMap<String, usize>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Expected {
    records: usize,
    identities_sha256: String,
    #[serde(default)]
    accepted: Vec<Accepted>,
}

/// An explained loss. The count must match exactly.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Accepted {
    action: AcceptedAction,
    reason: String,
    count: usize,
}

/// Only records that were never importable can be explained away.
#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AcceptedAction {
    Skipped,
    Unsupported,
}

impl From<AcceptedAction> for Action {
    fn from(action: AcceptedAction) -> Self {
        match action {
            AcceptedAction::Skipped => Self::Skipped,
            AcceptedAction::Unsupported => Self::Unsupported,
        }
    }
}

#[derive(Debug, PartialEq, Eq, Serialize)]
pub(super) struct Problem {
    relation: String,
    problem: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    action: Option<Action>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reason: Option<String>,
    expected: usize,
    actual: usize,
}

pub(super) struct Manifest {
    pub sha256: String,
    project: Project,
}

impl Manifest {
    pub fn includes(&self, object: Object) -> bool {
        self.project.relations.contains_key(&object)
    }

    pub fn read(path: &Path, source_project: i64) -> Result<Self> {
        Self::parse(&read_limited(path)?, source_project)
    }

    fn parse(bytes: &[u8], source_project: i64) -> Result<Self> {
        let document: Document = serde_json::from_slice(bytes).context("read source manifest")?;
        ensure!(
            document.format_version == FORMAT_VERSION,
            "unsupported source manifest version {}",
            document.format_version
        );
        let mut projects = document
            .projects
            .into_iter()
            .filter(|project| project.source_project == source_project);
        let project = projects
            .next()
            .with_context(|| format!("source manifest does not list project {source_project}"))?;
        ensure!(
            projects.next().is_none(),
            "source manifest lists project {source_project} more than once"
        );
        Ok(Self {
            sha256: HEXLOWER.encode(&Sha256::digest(bytes)),
            project,
        })
    }

    /// Everything that keeps the target from being an explained copy of the source.
    pub fn problems(
        &self,
        summaries: &BTreeMap<Object, Summary>,
        untracked: &BTreeMap<String, usize>,
    ) -> Result<Vec<Problem>> {
        let mut problems = Vec::new();
        for (object, summary) in summaries {
            let relation = relation_name(*object)?;
            let expected = self.project.relations.get(object);
            if expected.is_none() && summary.records == 0 && summary.source != Presence::Unreadable
            {
                continue;
            }
            check_relation(&relation, expected, summary, &mut problems);
        }
        for object in self.project.relations.keys() {
            if !summaries.contains_key(object) {
                let relation = relation_name(*object)?;
                problems.push(Problem::count(relation, "relation_not_checked", 1, 0));
            }
        }
        let names = self.project.untracked.keys().chain(untracked.keys());
        for name in names.collect::<std::collections::BTreeSet<_>>() {
            let expected = self.project.untracked.get(name).copied().unwrap_or(0);
            let actual = untracked.get(name).copied().unwrap_or(0);
            if expected != actual {
                problems.push(Problem::count(
                    name.clone(),
                    "untracked_records_differ",
                    expected,
                    actual,
                ));
            }
        }
        Ok(problems)
    }
}

impl Problem {
    fn count(relation: String, problem: &'static str, expected: usize, actual: usize) -> Self {
        Self {
            relation,
            problem,
            action: None,
            reason: None,
            expected,
            actual,
        }
    }
}

fn relation_name(object: Object) -> Result<String> {
    let name = serde_json::to_value(object)?;
    Ok(name.as_str().context("record type name")?.to_owned())
}

fn check_relation(
    relation: &str,
    expected: Option<&Expected>,
    summary: &Summary,
    problems: &mut Vec<Problem>,
) {
    let records = expected.map_or(0, |expected| expected.records);
    if summary.source == Presence::Unreadable {
        // The reason explains the failed read. It cannot be accepted as a skipped record.
        let mut problem = Problem::count(relation.to_owned(), "source_unreadable", records, 0);
        problem.reason = summary.source_reason.map(str::to_owned);
        problems.push(problem);
        return;
    }
    let mut count = |problem, expected, actual| {
        problems.push(Problem::count(
            relation.to_owned(),
            problem,
            expected,
            actual,
        ));
    };
    if expected.is_none() {
        count("not_in_manifest", 0, summary.records);
    } else if summary.source == Presence::Absent && records != 0 {
        count("source_absent", records, 0);
        return;
    } else if records != summary.records {
        count("record_count_differs", records, summary.records);
    } else if expected.is_some_and(|value| value.identities_sha256 != summary.identities_sha256) {
        count("identities_differ", records, summary.records);
    }

    let mut accepted: BTreeMap<(Action, &str), usize> = BTreeMap::new();
    for entry in expected.iter().flat_map(|expected| &expected.accepted) {
        *accepted
            .entry((entry.action.into(), &entry.reason))
            .or_default() += entry.count;
    }
    let actual = summary.outcomes.iter().flat_map(|(action, reasons)| {
        reasons
            .iter()
            .map(|(reason, count)| ((*action, *reason), *count))
    });
    let mut unexplained = |(action, reason): (Action, &str), expected, actual| {
        problems.push(Problem {
            relation: relation.to_owned(),
            problem: "unexplained_outcome",
            action: Some(action),
            reason: Some(reason.to_owned()),
            expected,
            actual,
        });
    };
    for (key, count) in actual {
        let explained = accepted.remove(&key).unwrap_or(0);
        if key.0 != Action::Verified && explained != count {
            unexplained(key, explained, count);
        }
    }
    for (key, count) in accepted.into_iter().filter(|(_, count)| *count != 0) {
        unexplained(key, count, 0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::import_outcomes::{Ledger, identities_sha256};
    use serde_json::{Value, json};

    fn manifest(relations: Value) -> Result<Manifest> {
        let document = json!({
            "format_version": 1,
            "projects": [{"source_project": 42, "relations": relations, "untracked": {"boards": 1}}],
        });
        Manifest::parse(document.to_string().as_bytes(), 42)
    }

    fn problems(relations: Value, ledger: &Ledger) -> Vec<&'static str> {
        let untracked = BTreeMap::from([("boards".to_owned(), 1)]);
        manifest(relations)
            .unwrap()
            .problems(&ledger.summaries(), &untracked)
            .unwrap()
            .into_iter()
            .map(|problem| problem.problem)
            .collect()
    }

    fn skipped(ids: &[&str]) -> Ledger {
        let mut ledger = Ledger::default();
        ledger.source(&[Object::Labels], Presence::Present);
        for id in ids {
            ledger.classify(
                Object::Labels,
                Some((*id).to_owned()),
                Action::Skipped,
                "outside_source_project",
            );
        }
        ledger
    }

    fn labels(ids: Vec<&str>, accepted: usize) -> Value {
        json!({"labels": {
            "records": ids.len(),
            "identities_sha256": identities_sha256(ids),
            "accepted": [{"action": "skipped", "reason": "outside_source_project", "count": accepted}],
        }})
    }

    #[test]
    fn unreadable_history_uses_only_typed_reasons() {
        let user = 9_876_543_210_123_i64;
        let message = |id| format!("no local username mapped for source user {id}");
        let missing = |id| crate::import_export::records::actor(&BTreeMap::new(), id).map(|_| ());
        let source = manifest(json!({"issues": {
            "records": 1, "identities_sha256": identities_sha256(vec!["1"]),
            "accepted": [{"action":"unsupported","reason":"unmapped_user","count":1}]
        }}))
        .unwrap();
        let untracked = BTreeMap::from([("boards".to_owned(), 1)]);
        // An identical message from an unrelated parser must never be classified.
        for (id, result, reason) in [
            (user, missing(user), Some("unmapped_user")),
            (0, missing(0), None),
            (-1, missing(-1), None),
            (user, Err(anyhow::anyhow!(message(user))), None),
        ] {
            let mut ledger = Ledger::default();
            let parsed = result.context("export line 2");
            assert!(ledger.accept(&[Object::Issues], parsed).is_none());
            let summaries = ledger.summaries();
            let problems = source.problems(&summaries, &untracked).unwrap();
            assert_eq!(problems.len(), 1);
            let problem = &problems[0];
            assert_eq!(problem.problem, "source_unreadable");
            assert_eq!(problem.reason.as_deref(), reason);
            assert_eq!((problem.expected, problem.actual), (1, 0));
            assert!(problem.action.is_none());
            let shared = serde_json::to_string(&(summaries, problems)).unwrap();
            assert!(!shared.contains("export line") && !shared.contains(&user.to_string()));
            let private = String::from_utf8(ledger.details().unwrap()).unwrap();
            assert!(!shared.contains(&message(id)));
            assert!(private.contains(&message(id)));
        }
    }

    #[test]
    fn accepts_only_exactly_explained_losses() {
        let ledger = skipped(&["1", "2"]);
        assert!(problems(labels(vec!["1", "2"], 2), &ledger).is_empty());
        for count in [0, 1, 3] {
            assert_eq!(
                problems(labels(vec!["1", "2"], count), &ledger),
                ["unexplained_outcome"]
            );
        }
        assert_eq!(
            problems(labels(vec!["1", "3"], 2), &ledger),
            ["identities_differ"]
        );
        assert_eq!(
            problems(labels(vec!["1"], 2), &ledger),
            ["record_count_differs"]
        );
        assert_eq!(
            problems(json!({}), &ledger),
            ["not_in_manifest", "unexplained_outcome"]
        );
    }

    #[test]
    fn distinguishes_absent_and_empty_sources() {
        let mut absent = Ledger::default();
        absent.source(&[Object::Labels], Presence::Absent);
        assert_eq!(problems(labels(vec!["1"], 0), &absent), ["source_absent"]);
        assert!(problems(labels(vec![], 0), &absent).is_empty());
        assert_eq!(
            problems(labels(vec!["1"], 0), &skipped(&[])),
            ["record_count_differs"]
        );
    }

    #[test]
    fn rejects_unknown_types_and_unexplainable_actions() {
        let expected = json!({"records": 0, "identities_sha256": ""});
        assert!(manifest(json!({"epics": expected})).is_err());
        let accepted = json!([{"action": "absent", "reason": "no_import_receipt", "count": 1}]);
        let relation = json!({"records": 1, "identities_sha256": "", "accepted": accepted});
        assert!(manifest(json!({"labels": relation})).is_err());
    }
}
