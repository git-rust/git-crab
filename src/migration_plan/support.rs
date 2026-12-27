//! What GitCrab can do with each type of source record.

use super::capture::StoreKind;
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Support {
    /// An importer transfers the records.
    Supported,
    /// The operator has to do something that no importer can do.
    NeedsAction,
    /// GitCrab would lose the records.
    Blocked,
    /// The source has none.
    Absent,
}

const UNKNOWN_TYPE: &str =
    "Remove or export these records on the source, or wait until GitCrab supports the type";

const SUPPORTED: &[&str] = &[
    "ci_variables",
    "deploy_keys",
    "generic_packages",
    "issue_links",
    "issue_notes",
    "issue_state_events",
    "issues",
    "labels",
    "lfs_objects",
    "merge_request_approvals",
    "merge_request_diff_versions",
    "merge_request_links",
    "merge_request_notes",
    "merge_request_state_events",
    "merge_requests",
    "milestones",
    "npm_packages",
    "pipelines",
    "project_members",
    "project_policies",
    "protected_branches",
    "protected_tags",
    "release_links",
    "releases",
    "secure_files",
    "snippets",
    "uploads",
    "wiki",
];

const NEEDS_ACTION: &[(&str, &str)] = &[
    (
        "container_repositories",
        "Restore the external registry's metadata and blobs, then import the repository list",
    ),
    (
        "deploy_tokens",
        "Issue new deploy tokens on the target and replace them in the clients",
    ),
    (
        "integrations",
        "Configure each integration again with its credentials",
    ),
    (
        "pipeline_schedules",
        "Review the schedules after import and enable them at cutover. They arrive disabled",
    ),
    (
        "project_access_tokens",
        "Issue new project access tokens on the target and replace them in the clients",
    ),
    (
        "project_hooks",
        "Prepare target URLs and secrets for import-project-webhooks",
    ),
    (
        "runners",
        "Create new runners on the target and register them separately",
    ),
];

/// Types whose records keep at least one object each in a store outside PostgreSQL and Gitaly.
pub(crate) const STORED: [(StoreKind, &[&str]); 5] = [
    (StoreKind::Lfs, &["lfs_objects"]),
    (StoreKind::Uploads, &["uploads"]),
    (StoreKind::Packages, &["generic_packages", "npm_packages"]),
    (StoreKind::SecureFiles, &["secure_files"]),
    (StoreKind::RegistryBlobs, &["container_repositories"]),
];

/// Classify a source type and say what the operator has to do about it.
pub(crate) fn classify(name: &str, records: u64) -> (Support, Option<&'static str>) {
    if records == 0 {
        (Support::Absent, None)
    } else if SUPPORTED.contains(&name) {
        (Support::Supported, None)
    } else if let Some((_, action)) = NEEDS_ACTION.iter().find(|(known, _)| *known == name) {
        (Support::NeedsAction, Some(action))
    } else {
        (Support::Blocked, Some(UNKNOWN_TYPE))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unknown_types_block_only_when_they_hold_records() {
        assert_eq!(classify("epics", 0).0, Support::Absent);
        assert_eq!(classify("epics", 1).0, Support::Blocked);
        assert_eq!(classify("issues", 1).0, Support::Supported);
        assert_eq!(classify("project_hooks", 1).0, Support::NeedsAction);
    }
}
