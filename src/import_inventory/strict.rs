//! Opt-in check that every source record is accounted for in the live target.

use super::{manifest::Manifest, receipts};
use crate::{
    import_forks::ProjectMap,
    import_issues, import_labels, import_members, import_milestones,
    import_outcomes::{Action, Ledger, Object, Presence, Receipt, Target},
    import_reviews,
    v4::import_releases,
};
use anyhow::{Context, Result};
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{
    collections::BTreeMap,
    fs::OpenOptions,
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
};
use uuid::Uuid;

/// Files that contain project policies rather than countable records.
const POLICY_FILES: [&str; 2] = ["project_feature", "ci_cd_settings"];

pub(crate) struct Source<'a> {
    pub directory: &'a Path,
    pub project: i64,
    pub users: &'a Path,
    pub projects: Option<&'a ProjectMap>,
    pub external_diffs: Option<&'a Path>,
    pub version_inventory: bool,
}

impl Source<'_> {
    /// The file with these record types, or `None` after noting its absence.
    fn file(&self, name: &str, objects: &[Object], ledger: &mut Ledger) -> Result<Option<PathBuf>> {
        let path = self.directory.join(format!("{name}.ndjson"));
        if path.try_exists()? {
            return Ok(Some(path));
        }
        ledger.source(objects, Presence::Absent);
        Ok(None)
    }

    pub async fn reconcile(&self, db: &mut PgConnection, target: Uuid) -> Result<Ledger> {
        let mut ledger = Ledger::default();
        let log = &mut ledger;
        if let Some(path) = self.file("labels", &[Object::Labels], log)? {
            import_labels::reconcile(db, target, self.project, &path, log).await?;
        }
        if let Some(path) = self.file("milestones", &[Object::Milestones], log)? {
            import_milestones::reconcile(db, target, self.project, &path, log).await?;
        }
        if let Some(path) = self.file("issues", import_issues::reconcile::OBJECTS, log)? {
            import_issues::reconcile::reconcile(db, target, self.project, &path, self.users, log)
                .await?;
        }
        let mut objects = import_reviews::reconcile::OBJECTS.to_vec();
        if self.version_inventory {
            objects.push(Object::MergeRequestDiffVersions);
        }
        if let Some(path) = self.file("merge_requests", &objects, log)? {
            import_reviews::reconcile::reconcile(db, target, &path, self, &objects, log).await?;
        } else if self.external_diffs.is_some() {
            anyhow::bail!("external diff manifest requires merge_requests.ndjson");
        }
        if let Some(path) = self.file("releases", import_releases::OBJECTS, log)? {
            import_releases::reconcile(db, target, self.project, &path, self.users, log).await?;
        }
        if let Some(path) = self.file("project_members", &[Object::ProjectMembers], log)? {
            import_members::reconcile(db, target, self.project, &path, self.users, log).await?;
        }
        // An import from another file, project or user mapping may have added more records.
        ledger.expose(receipts::live(db, target, self.project).await?);
        Ok(ledger)
    }
}

/// Translate the policy audit, which already compares source, receipt and live value per field.
pub(super) fn policies(report: &Value, ledger: &mut Ledger) {
    let objects = &[Object::ProjectPolicies];
    let Some(fields) = report.as_object().filter(|_| report["status"].is_null()) else {
        ledger.source(objects, Presence::Unreadable);
        return;
    };
    ledger.source(objects, Presence::Present);
    for (name, field) in fields {
        let receipt = |source_matches, live| {
            Some(Receipt {
                source_matches,
                live: Some((Target::default(), live)),
            })
        };
        let receipt = match field["status"].as_str() {
            Some("source_value_absent") => continue,
            Some("matched") => receipt(true, true),
            Some("source_value_changed") => receipt(false, false),
            Some("local_value_changed") => receipt(true, false),
            Some("no_import_receipt") => None,
            _ => {
                let source_id = Some(name.clone());
                ledger.classify(
                    Object::ProjectPolicies,
                    source_id,
                    Action::Ambiguous,
                    "unknown_policy_status",
                );
                continue;
            }
        };
        ledger.record(Object::ProjectPolicies, name, None, receipt);
    }
}

pub(super) fn is_policy_file(name: &str) -> bool {
    POLICY_FILES.contains(&name)
}

pub(super) struct Verdict {
    pub report: Value,
    pub problems: usize,
}

pub(super) fn judge(
    manifest: &Manifest,
    ledger: &Ledger,
    untracked: &BTreeMap<String, usize>,
) -> Result<Verdict> {
    let summaries = ledger.summaries();
    let problems = manifest.problems(&summaries, untracked)?;
    Ok(Verdict {
        report: json!({
            "manifest_sha256": manifest.sha256,
            "passed": problems.is_empty(),
            "relations": summaries,
            "untracked": untracked,
            "problems": problems,
        }),
        problems: problems.len(),
    })
}

/// Write the identity map for the operator only. An existing file is never overwritten.
pub(super) fn write_details(path: &Path, ledger: &mut Ledger) -> Result<()> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
        .with_context(|| format!("create private details file {}", path.display()))?;
    file.write_all(&ledger.details()?)?;
    file.sync_all()?;
    Ok(())
}
