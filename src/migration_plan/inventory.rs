//! Namespaces and projects of the source, with the number of records and bytes each one owns.

use super::{
    Findings,
    capture::{StoreKind, valid_digest},
    support::{self, Support},
};
use crate::{
    access::valid_name,
    import_export::read_rows,
    import_inventory::AcceptedAction,
    namespaces::{group_slug, valid_path},
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

/// Record types that `audit-project-export --manifest` can compare one by one.
const RECONCILED: [&str; 16] = [
    "issue_links",
    "issue_notes",
    "issue_state_events",
    "issues",
    "labels",
    "merge_request_approvals",
    "merge_request_diff_versions",
    "merge_request_links",
    "merge_request_notes",
    "merge_request_state_events",
    "merge_requests",
    "milestones",
    "project_members",
    "project_policies",
    "release_links",
    "releases",
];

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Row {
    Namespace(Namespace),
    Project(Project),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum NamespaceType {
    Group,
    User,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Namespace {
    pub id: i64,
    #[serde(rename = "type")]
    pub kind: NamespaceType,
    pub path: String,
    /// Path on the target. Defaults to the source name below the target of the parent.
    #[serde(default)]
    pub target_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parent_id: Option<i64>,
    /// Source user who owns a personal namespace.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_id: Option<i64>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Project {
    #[serde(rename(deserialize = "id"))]
    pub source_project: i64,
    pub path: String,
    /// Path on the target. Defaults to the source name below the target of the namespace.
    #[serde(default)]
    pub target_path: Option<String>,
    pub namespace_id: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forked_from: Option<i64>,
    pub repository_bytes: u64,
    /// Types that can be compared record by record after the import.
    #[serde(default)]
    pub relations: BTreeMap<String, Relation>,
    /// Counts of all other types.
    #[serde(default)]
    pub records: BTreeMap<String, u64>,
    /// Records in export files that no importer reads.
    #[serde(default, rename(serialize = "untracked"))]
    pub unread_export_files: BTreeMap<String, u64>,
    #[serde(default)]
    pub stores: BTreeMap<StoreKind, Usage>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Relation {
    pub records: u64,
    pub identities_sha256: String,
    /// Losses that the operator accepts, passed on to the strict audit unchanged.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    accepted: Vec<Accepted>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Accepted {
    action: AcceptedAction,
    reason: String,
    count: u64,
}

#[derive(Clone, Copy, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Usage {
    pub objects: u64,
    pub bytes: u64,
}

impl Project {
    /// Every counted type with its support status.
    pub fn support(&self) -> BTreeMap<&str, Support> {
        self.counts()
            .map(|(name, records)| (name, support::classify(name, records).0))
            .collect()
    }

    fn counts(&self) -> impl Iterator<Item = (&str, u64)> {
        let relations = self
            .relations
            .iter()
            .map(|(name, relation)| (name.as_str(), relation.records));
        let records = self
            .records
            .iter()
            .map(|(name, records)| (name.as_str(), *records));
        relations.chain(records)
    }

    pub fn bytes(&self) -> u64 {
        let stores: u64 = self.stores.values().map(|usage| usage.bytes).sum();
        self.repository_bytes.saturating_add(stores)
    }
}

#[derive(Default)]
pub(crate) struct Inventory {
    pub namespaces: BTreeMap<i64, Namespace>,
    pub projects: BTreeMap<i64, Project>,
}

impl Inventory {
    pub fn read(path: &Path, findings: &mut Findings) -> Result<Self> {
        let mut inventory = Self::default();
        read_rows(path, |line, _| {
            let (id, duplicate) = match serde_json::from_slice(line)? {
                Row::Namespace(row) => {
                    ensure!(row.id > 0, "invalid namespace ID");
                    (row.id, inventory.namespaces.insert(row.id, row).is_some())
                }
                Row::Project(row) => {
                    let id = row.source_project;
                    ensure!(id > 0, "invalid project ID");
                    (id, inventory.projects.insert(id, row).is_some())
                }
            };
            if duplicate {
                findings.blocked(
                    "duplicate_source_id",
                    id,
                    "Export the inventory again. Each ID must appear once",
                );
            }
            Ok(())
        })
        .context("read migration inventory")?;
        inventory.check_namespaces(findings);
        inventory.check_forks(findings);
        inventory.resolve_targets();
        inventory.check_paths(findings);
        inventory.check_targets(findings);
        for project in inventory.projects.values() {
            inventory.check_owner(project, findings);
            check_records(project, findings);
            check_stores(project, findings);
        }
        Ok(inventory)
    }

    /// Objects and bytes per store over all projects.
    pub fn usage(&self) -> BTreeMap<StoreKind, Usage> {
        let mut total: BTreeMap<StoreKind, Usage> = BTreeMap::new();
        for (kind, usage) in self.projects.values().flat_map(|project| &project.stores) {
            let sum = total.entry(*kind).or_default();
            sum.objects = sum.objects.saturating_add(usage.objects);
            sum.bytes = sum.bytes.saturating_add(usage.bytes);
        }
        total
    }

    /// Fill in the target path of every row, so that later steps need no naming rules.
    fn resolve_targets(&mut self) {
        // Parents have shorter paths than their children and are resolved first.
        let mut order: Vec<_> = self
            .namespaces
            .values()
            .map(|row| (row.path.len(), row.id))
            .collect();
        order.sort_unstable();
        for (_, id) in order {
            let row = &self.namespaces[&id];
            let target = row.target_path.clone().unwrap_or_else(|| {
                let parent = row.parent_id.and_then(|parent| self.target_of(parent));
                target_below(parent, &row.path)
            });
            if let Some(row) = self.namespaces.get_mut(&id) {
                row.target_path = Some(target);
            }
        }
        let targets: Vec<_> = self
            .projects
            .iter()
            .filter(|(_, row)| row.target_path.is_none())
            .map(|(id, row)| {
                (
                    *id,
                    target_below(self.target_of(row.namespace_id), &row.path),
                )
            })
            .collect();
        for (id, target) in targets {
            if let Some(row) = self.projects.get_mut(&id) {
                row.target_path = Some(target);
            }
        }
    }

    fn target_of(&self, namespace: i64) -> Option<&str> {
        self.namespaces.get(&namespace)?.target_path.as_deref()
    }

    fn check_paths(&self, findings: &mut Findings) {
        let namespaces = self.namespaces.values().map(|row| {
            let target = row.target_path.as_deref().unwrap_or(&row.path);
            let valid = match (row.kind, row.parent_id) {
                (NamespaceType::Group, None) => group_slug(target, true),
                (NamespaceType::Group, Some(_)) => valid_path(target),
                (NamespaceType::User, _) => valid_name(target),
            };
            (&row.path, target, valid)
        });
        let projects = self.projects.values().map(|row| {
            let target = row.target_path.as_deref().unwrap_or(&row.path);
            let valid = target
                .rsplit_once('/')
                .is_some_and(|(namespace, name)| valid_path(namespace) && valid_name(name));
            (&row.path, target, valid)
        });
        let mut routes = BTreeSet::new();
        for (path, target, valid) in namespaces.chain(projects) {
            if !valid {
                findings.blocked(
                    "invalid_path",
                    path,
                    "Set target_path to a lowercase path that GitCrab accepts",
                );
            }
            if !routes.insert(target) {
                findings.blocked(
                    "duplicate_path",
                    path,
                    "Set target_path so that every namespace and project has its own path",
                );
            }
        }
    }

    /// Every target must lie directly below the target of its parent, as the importers create it.
    /// They can rename projects and top-level groups, but a subgroup keeps its own name.
    fn check_targets(&self, findings: &mut Findings) {
        let namespaces = self.namespaces.values().map(|row| {
            let target = row.target_path.as_deref().unwrap_or(&row.path);
            let consistent = match row.parent_id.map(|parent| self.target_of(parent)) {
                None => !target.contains('/'),
                Some(Some(parent)) => target == target_below(Some(parent), &row.path),
                // The missing parent is reported on its own.
                Some(None) => true,
            };
            (&row.path, consistent)
        });
        let projects = self.projects.values().map(|row| {
            let target = row.target_path.as_deref().unwrap_or(&row.path);
            let parent = self.target_of(row.namespace_id);
            (
                &row.path,
                parent.is_none_or(|parent| is_child(target, parent)),
            )
        });
        for (path, consistent) in namespaces.chain(projects) {
            if !consistent {
                findings.blocked(
                    "target_outside_namespace",
                    path,
                    "Set target_path directly below the target of the namespace. A subgroup keeps its own name",
                );
            }
        }
    }

    fn check_namespaces(&self, findings: &mut Findings) {
        let mut owners = BTreeSet::new();
        for row in self.namespaces.values() {
            let consistent = match (row.kind, row.parent_id) {
                (NamespaceType::User, None) => {
                    row.owner_id.is_some_and(|id| id > 0) && !row.path.contains('/')
                }
                (NamespaceType::User, Some(_)) => false,
                // The owner marks a personal namespace.
                (NamespaceType::Group, _) if row.owner_id.is_some() => false,
                (NamespaceType::Group, None) => !row.path.contains('/'),
                // A parent path is strictly shorter, so a chain of parents cannot form a cycle.
                (NamespaceType::Group, Some(parent)) => {
                    self.namespaces.get(&parent).is_some_and(|parent| {
                        parent.kind == NamespaceType::Group && is_child(&row.path, &parent.path)
                    })
                }
            };
            if !consistent {
                findings.blocked(
                    "ambiguous_namespace",
                    &row.path,
                    "Include every parent group and the owner of each personal namespace. Remove owner_id from groups",
                );
            }
            // An account has one personal namespace, named after the account.
            if row.kind == NamespaceType::User
                && row.owner_id.is_some_and(|owner| !owners.insert(owner))
            {
                findings.blocked(
                    "duplicate_namespace_owner",
                    &row.path,
                    "Correct owner_id. A source user owns exactly one personal namespace",
                );
            }
        }
    }

    fn check_owner(&self, project: &Project, findings: &mut Findings) {
        let owned = self
            .namespaces
            .get(&project.namespace_id)
            .is_some_and(|namespace| is_child(&project.path, &namespace.path));
        if !owned {
            findings.blocked(
                "ambiguous_owner",
                &project.path,
                "Include the project's namespace with a matching path",
            );
        }
    }

    /// The parent of a fork, if the plan contains it.
    fn planned_parent(&self, project: i64) -> Option<i64> {
        self.projects
            .get(&project)?
            .forked_from
            .filter(|parent| self.projects.contains_key(parent))
    }

    fn check_forks(&self, findings: &mut Findings) {
        for project in self.projects.values() {
            if project.forked_from.is_some()
                && self.planned_parent(project.source_project).is_none()
            {
                findings.needs_action(
                    "fork_parent_outside_plan",
                    &project.path,
                    "Add the parent project to the plan, or accept that the fork link is lost",
                );
            }
        }
        for id in self.fork_cycles() {
            findings.blocked(
                "invalid_fork",
                &self.projects[&id].path,
                "Correct the fork parents in the inventory. A project cannot descend from itself",
            );
        }
    }

    /// Projects that are their own ancestor. Visits every project once.
    fn fork_cycles(&self) -> BTreeSet<i64> {
        let mut visited = BTreeSet::new();
        let mut cyclic = BTreeSet::new();
        for start in self.projects.keys() {
            let mut chain = Vec::new();
            let mut next = Some(*start);
            while let Some(id) = next {
                if !visited.insert(id) {
                    let entry = chain.iter().position(|seen| *seen == id);
                    cyclic.extend(entry.into_iter().flat_map(|entry| &chain[entry..]));
                    break;
                }
                chain.push(id);
                next = self.planned_parent(id);
            }
        }
        cyclic
    }
}

/// The last segment of `path` below `parent`, or the whole path if there is no parent.
fn target_below(parent: Option<&str>, path: &str) -> String {
    match (parent, path.rsplit_once('/')) {
        (Some(parent), Some((_, name))) => format!("{parent}/{name}"),
        _ => path.to_owned(),
    }
}

fn is_child(path: &str, parent: &str) -> bool {
    path.rsplit_once('/')
        .is_some_and(|(prefix, _)| prefix == parent)
}

/// Records without their objects, or objects without records, would be lost without a trace.
fn check_stores(project: &Project, findings: &mut Findings) {
    let counts: BTreeMap<_, _> = project.counts().collect();
    for (kind, types) in support::STORED {
        let records: u64 = types.iter().filter_map(|name| counts.get(name)).sum();
        let objects = project.stores.get(&kind).map_or(0, |usage| usage.objects);
        if records > objects || (records == 0 && objects != 0) {
            findings.blocked(
                "store_usage_mismatch",
                format!("{}:{kind:?}", project.path),
                "Count the records and the objects they keep in this store from the same snapshot",
            );
        }
    }
}

fn check_records(project: &Project, findings: &mut Findings) {
    let subject = |name: &str| format!("{}:{name}", project.path);
    for (name, records) in project.counts() {
        let (support, action) = support::classify(name, records);
        match (support, action) {
            (Support::Blocked, Some(action)) => {
                findings.blocked("unsupported_records", subject(name), action);
            }
            (Support::NeedsAction, Some(action)) => {
                findings.needs_action("records_need_action", subject(name), action);
            }
            _ => {}
        }
    }
    for (name, relation) in &project.relations {
        if !valid_digest(&relation.identities_sha256) || !RECONCILED.contains(&name.as_str()) {
            findings.blocked(
                "relation_not_reconcilable",
                subject(name),
                "List only comparable types under relations, each with its lowercase identities_sha256",
            );
        }
    }
    for name in project.records.keys() {
        if RECONCILED.contains(&name.as_str()) {
            findings.blocked(
                "relation_without_identities",
                subject(name),
                "Move the type to relations and add its identities_sha256",
            );
        }
    }
    for (name, records) in &project.unread_export_files {
        if *records != 0 {
            findings.needs_action(
                "unread_export_file",
                subject(name),
                "Review the file. No importer reads it, so its records stay on the source",
            );
        }
    }
}
