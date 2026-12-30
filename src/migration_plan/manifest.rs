//! The versioned result of a plan. Later migration steps refer to it by digest.

use super::{
    Finding, Findings,
    capture::{Capture, SourceRecord, Store, StoreKind},
    inventory::{Inventory, Namespace, Project},
    support::Support,
};
use anyhow::Result;
use serde::Serialize;
use std::{cmp::Reverse, collections::BTreeMap};

pub(crate) const FORMAT_VERSION: u32 = 1;
const LARGEST: usize = 5;

#[derive(Serialize)]
pub(crate) struct Manifest<'a> {
    format_version: u32,
    source: SourceRecord<'a>,
    stores: &'a [Store],
    namespaces: Vec<Namespace>,
    projects: Vec<PlannedProject>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub repositories: Vec<super::repositories::Repository>,
    /// Everything the operator still has to decide or do. A blocked plan has no manifest.
    pub findings: Vec<Finding>,
}

#[derive(Serialize)]
struct PlannedProject {
    #[serde(flatten)]
    project: Project,
    /// Support status per source type.
    support: BTreeMap<String, Support>,
}

/// Sizes that help to provision staging. They contain no names.
#[derive(Serialize)]
pub(crate) struct Totals {
    namespaces: usize,
    projects: usize,
    captured_bytes: BTreeMap<StoreKind, u64>,
    /// The snapshot, one unpacked copy of all project data and one spare copy of the largest project.
    staging_bytes: u64,
    largest_project_bytes: u64,
}

#[derive(Serialize)]
pub(crate) struct Largest<'a> {
    files: Vec<Sized<'a>>,
    projects: Vec<Sized<'a>>,
}

#[derive(Serialize)]
struct Sized<'a> {
    path: &'a str,
    bytes: u64,
}

fn top<'a>(entries: impl Iterator<Item = (&'a str, u64)>) -> Vec<Sized<'a>> {
    let mut entries: Vec<_> = entries.collect();
    entries.sort_by_key(|(path, bytes)| (Reverse(*bytes), *path));
    entries
        .into_iter()
        .take(LARGEST)
        .map(|(path, bytes)| Sized { path, bytes })
        .collect()
}

impl<'a> Manifest<'a> {
    pub fn new(capture: &'a Capture, inventory: Inventory, findings: &mut Findings) -> Self {
        if inventory.projects.is_empty() {
            findings.needs_action(
                "no_projects",
                "inventory",
                "Confirm that the source has no projects, or export the inventory again",
            );
        }
        let projects = inventory
            .projects
            .into_values()
            .map(|project| PlannedProject {
                support: project
                    .support()
                    .into_iter()
                    .map(|(name, support)| (name.to_owned(), support))
                    .collect(),
                project,
            })
            .collect();
        Self {
            format_version: FORMAT_VERSION,
            source: capture.source(),
            stores: capture.stores(),
            namespaces: inventory.namespaces.into_values().collect(),
            projects,
            repositories: Vec::new(),
            findings: Vec::new(),
        }
    }

    /// The same input always gives the same bytes: maps and lists are sorted, nothing is timestamped.
    pub fn canonical(&self) -> Result<Vec<u8>> {
        let mut content = serde_json::to_vec_pretty(self)?;
        content.push(b'\n');
        Ok(content)
    }

    pub fn pipeline_counts(&self) -> impl Iterator<Item = (&str, u64)> {
        self.projects.iter().filter_map(|planned| {
            let project = &planned.project;
            let &records = project.records.get("pipelines")?;
            (records > 0).then_some((project.path.as_str(), records))
        })
    }

    pub fn totals(&self, capture: &Capture) -> Totals {
        let captured_bytes = capture.captured_bytes();
        let sizes = || self.projects.iter().map(|planned| planned.project.bytes());
        let largest_project_bytes = sizes().max().unwrap_or(0);
        let staging_bytes = captured_bytes
            .values()
            .copied()
            .chain(sizes())
            .chain([largest_project_bytes])
            .fold(0, u64::saturating_add);
        Totals {
            namespaces: self.namespaces.len(),
            projects: self.projects.len(),
            captured_bytes,
            staging_bytes,
            largest_project_bytes,
        }
    }

    pub fn largest<'b>(&'b self, capture: &'b Capture) -> Largest<'b> {
        let files = capture
            .stores()
            .iter()
            .flat_map(|store| &store.files)
            .map(|file| (file.path.as_str(), file.size));
        let projects = self
            .projects
            .iter()
            .map(|planned| (planned.project.path.as_str(), planned.project.bytes()));
        Largest {
            files: top(files),
            projects: top(projects),
        }
    }
}
