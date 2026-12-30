//! Turns an operator-supplied CE snapshot into a reviewed migration manifest.
//! Reads local files only. It never opens a database or the repository storage.

mod capture;
pub(crate) mod files;
mod inventory;
mod manifest;
pub(crate) mod repositories;
mod support;

pub(crate) use capture::{Store, StoredFile, sha256};
pub(crate) use inventory::{Namespace, NamespaceType};
pub(crate) use manifest::FORMAT_VERSION;
pub(crate) use support::{Support, classify};

use crate::import_inventory::SIZE_LIMIT as MANIFEST_LIMIT;
use anyhow::{Context, Result, ensure};
use capture::Capture;
use inventory::Inventory;
use serde::Serialize;
use std::{
    collections::BTreeMap,
    fs::OpenOptions,
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
};

#[derive(clap::Args)]
pub(crate) struct Options {
    /// Snapshot description (capture.json). Listed files are relative to its directory.
    #[arg(long)]
    capture: PathBuf,
    /// NDJSON inventory of namespaces and projects taken from the same snapshot.
    #[arg(long)]
    inventory: PathBuf,
    /// New private manifest file. Written only if nothing blocks the plan.
    #[arg(long)]
    output: PathBuf,
    /// New private JSON report with paths and source IDs for every finding.
    #[arg(long)]
    details: Option<PathBuf>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Severity {
    NeedsAction,
    Blocked,
}

/// One reason to stop or to act before the migration.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize)]
pub(crate) struct Finding {
    pub severity: Severity,
    pub code: &'static str,
    /// Private: names the store, path or source ID.
    pub subject: String,
    pub action: &'static str,
}

#[derive(Default)]
pub(crate) struct Findings(Vec<Finding>);

impl Findings {
    pub fn blocked(&mut self, code: &'static str, subject: impl ToString, action: &'static str) {
        self.push(Severity::Blocked, code, subject, action);
    }

    pub fn needs_action(
        &mut self,
        code: &'static str,
        subject: impl ToString,
        action: &'static str,
    ) {
        self.push(Severity::NeedsAction, code, subject, action);
    }

    fn push(
        &mut self,
        severity: Severity,
        code: &'static str,
        subject: impl ToString,
        action: &'static str,
    ) {
        self.0.push(Finding {
            severity,
            code,
            subject: subject.to_string(),
            action,
        });
    }

    pub(crate) fn blocked_code(&self) -> Option<&'static str> {
        self.0
            .iter()
            .find(|f| f.severity == Severity::Blocked)
            .map(|finding| finding.code)
    }

    fn sorted(mut self) -> Vec<Finding> {
        self.0.sort();
        self.0
    }
}

/// Counts, codes and actions without names, paths or source IDs.
#[derive(Serialize)]
struct Summary<'a> {
    format_version: u32,
    status: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    manifest_sha256: Option<String>,
    totals: manifest::Totals,
    findings: Vec<FindingCount<'a>>,
    required_preflights: Vec<PreflightCount>,
}

const CI_PREFLIGHT: &str = "ci_history_preflight_required";
const CI_ACTION: &str = "The CI history importer is available. Pipeline counts cannot establish \
    batch eligibility. Run import-ci-history --preflight with the exported records and staged \
    files on the prepared target";

#[derive(Serialize)]
struct PreflightCount {
    code: &'static str,
    projects: usize,
    records: u128,
    action: &'static str,
}

#[derive(Serialize)]
struct FindingCount<'a> {
    severity: Severity,
    code: &'a str,
    count: usize,
    action: &'a str,
}

fn count(findings: &[Finding]) -> Vec<FindingCount<'_>> {
    let mut counts: BTreeMap<_, usize> = BTreeMap::new();
    for finding in findings {
        *counts
            .entry((finding.severity, finding.code, finding.action))
            .or_default() += 1;
    }
    counts
        .into_iter()
        .rev()
        .map(|((severity, code, action), count)| FindingCount {
            severity,
            code,
            count,
            action,
        })
        .collect()
}

pub(crate) fn write_private(path: &Path, content: &[u8]) -> Result<()> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
        .with_context(|| format!("create {}", path.display()))?;
    file.write_all(content)?;
    file.sync_all()?;
    Ok(())
}

pub(crate) async fn run(options: &Options) -> Result<()> {
    let mut findings = Findings::default();
    let capture = Capture::read(&options.capture, &mut findings)?;
    let inventory = Inventory::read(&options.inventory, &mut findings)?;
    capture.check_required(&inventory, &mut findings);
    // A storage inventory can still be planned before any project exports exist.
    let mut graph = Vec::new();
    if findings.blocked_code().is_none() {
        let capture_path = std::path::absolute(&options.capture)?;
        let root = capture_path
            .parent()
            .context("missing capture directory")?
            .canonicalize()?;
        let projects = || {
            inventory
                .projects
                .iter()
                .map(|(id, project)| (*id, &project.records))
                .collect()
        };
        if files::check(
            &root,
            capture.source().source_instance,
            capture.stores(),
            projects(),
        )
        .is_err()
        {
            findings.blocked("file_inventory_mismatch", "file inventory", "Prepare all file inventories and payloads from the same frozen capture and check project identities, counts and digests");
        }
        if capture
            .stores()
            .iter()
            .flat_map(|store| &store.files)
            .any(|file| repositories::is_bundle(&file.path))
        {
            graph = repositories::inspect(&root, capture.stores(), projects(), &mut findings).await;
        }
    }
    let mut manifest = manifest::Manifest::new(&capture, inventory, &mut findings);
    manifest.repositories = graph;
    let mut findings = findings.sorted();
    manifest.findings = findings
        .iter()
        .filter(|finding| finding.severity == Severity::NeedsAction)
        .cloned()
        .collect();
    let content = manifest.canonical()?;
    if content.len() > MANIFEST_LIMIT {
        findings.push(Finding {
            severity: Severity::Blocked,
            code: "manifest_too_large",
            subject: "manifest".to_owned(),
            action: "The limit is 4 MiB. Import this instance with the separate commands, project by project",
        });
    }

    let blocked = findings
        .iter()
        .filter(|finding| finding.severity == Severity::Blocked)
        .count();
    let (projects, records) = manifest
        .pipeline_counts()
        .fold((0, 0_u128), |(projects, total), (_, records)| {
            (projects + 1, total + u128::from(records))
        });
    if let Some(path) = &options.details {
        let required_preflights: Vec<_> = manifest
            .pipeline_counts()
            .map(|(path, records)| {
                serde_json::json!({
                    "code": CI_PREFLIGHT,
                    "subject": format!("{path}:pipelines"),
                    "records": records,
                    "action": CI_ACTION,
                })
            })
            .collect();
        let mut report = serde_json::to_vec_pretty(&serde_json::json!({
            "format_version": manifest::FORMAT_VERSION,
            "findings": findings,
            "required_preflights": required_preflights,
            "largest": manifest.largest(&capture),
        }))?;
        report.push(b'\n');
        write_private(path, &report)?;
    }
    if blocked == 0 {
        write_private(&options.output, &content)?;
    }
    let summary = Summary {
        format_version: manifest::FORMAT_VERSION,
        status: match (blocked, findings.is_empty() && projects == 0) {
            (0, true) => "ready",
            (0, false) => "needs_action",
            _ => "blocked",
        },
        manifest_sha256: (blocked == 0).then(|| sha256(&content)),
        totals: manifest.totals(&capture),
        findings: count(&findings),
        required_preflights: if projects == 0 {
            Vec::new()
        } else {
            vec![PreflightCount {
                code: CI_PREFLIGHT,
                projects,
                records,
                action: CI_ACTION,
            }]
        },
    };
    println!("{}", serde_json::to_string_pretty(&summary)?);
    ensure!(
        blocked == 0,
        "the snapshot cannot be migrated as it is: {blocked} blocking findings"
    );
    Ok(())
}
