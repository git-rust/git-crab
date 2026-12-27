//! The approved manifest and the snapshot files that it lists.

use crate::migration_plan::{
    Findings, Namespace, NamespaceType, Store, StoredFile, Support, repositories, sha256,
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io,
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
struct Document {
    format_version: u32,
    source: SourceInstance,
    stores: Vec<Store>,
    #[serde(default)]
    repositories: Vec<repositories::Repository>,
    namespaces: Vec<Namespace>,
    projects: Vec<Project>,
    findings: Vec<Finding>,
}

/// Work or loss that requires an explicit operator decision.
#[derive(Clone, Deserialize, Serialize)]
pub(crate) struct Finding {
    pub code: String,
    pub subject: String,
    action: String,
}

#[derive(Deserialize)]
struct SourceInstance {
    source_instance: String,
}

#[derive(Clone, Deserialize)]
pub(super) struct Relation {
    records: usize,
    identities_sha256: String,
}

#[derive(Clone, Deserialize)]
pub(crate) struct Project {
    pub source_project: i64,
    pub path: String,
    pub records: BTreeMap<String, u64>,
    #[serde(default)]
    relations: BTreeMap<String, Relation>,
    pub target_path: String,
    pub namespace_id: i64,
    pub forked_from: Option<i64>,
    pub support: BTreeMap<String, Support>,
}

impl Project {
    pub(super) fn version_inventory(&self) -> Option<&Relation> {
        self.relations.get("merge_request_diff_versions")
    }

    /// Namespace and name on the target.
    pub fn route(&self) -> Result<(&str, &str)> {
        self.target_path
            .rsplit_once('/')
            .context("project target path has no namespace")
    }
}

impl Finding {
    pub(super) fn group_member(group: i64, member: i64, unmapped: Option<i64>) -> Self {
        let (code, action) = match unmapped {
            Some(user) => (
                "unmapped_group_member",
                format!(
                    "Source user {user} has no active account on the target. Review the account \
                     before accepting the loss of this membership"
                ),
            ),
            None => (
                "restricted_group_member",
                "Review the unsupported group membership before accepting its loss".to_owned(),
            ),
        };
        Self {
            code: code.to_owned(),
            subject: format!("{group}/{member}"),
            action,
        }
    }

    /// Whether an operator's `CODE:SUBJECT` names this finding.
    pub fn is(&self, name: &str) -> bool {
        name.split_once(':') == Some((&self.code, &self.subject))
    }
}

/// Snapshot files of the accounts stage.
pub(super) const ACCOUNTS: &str = "accounts.ndjson";
pub(super) const EXISTING_ACCOUNTS: &str = "existing-accounts.tsv";

pub(crate) struct Source {
    /// The approved bytes. The file on disk may change later.
    pub manifest: Vec<u8>,
    pub instance: String,
    pub manifest_sha256: String,
    namespace_count: usize,
    pub namespaces: BTreeMap<i64, Namespace>,
    pub projects: BTreeMap<i64, Project>,
    pub findings: Vec<Finding>,
    root: PathBuf,
    files: BTreeMap<String, StoredFile>,
}

/// Snapshot files that one stage reads, already compared with the manifest.
pub(crate) struct Input {
    pub path: PathBuf,
    pub sha256: String,
}

#[derive(Default, Serialize)]
pub(super) struct NamespaceIds {
    group_collisions: usize,
    personal_id_changes: usize,
    unlisted_accounts: usize,
}

impl NamespaceIds {
    pub(super) fn compatible(&self) -> bool {
        self.group_collisions == 0 && self.personal_id_changes == 0 && self.unlisted_accounts == 0
    }
}

impl Source {
    pub async fn read(manifest: &Path, approved: &str, snapshot: &Path) -> Result<Self> {
        let content = crate::import_inventory::read_limited(manifest)?;
        let manifest_sha256 = sha256(&content);
        ensure!(
            manifest_sha256 == approved,
            "the manifest differs from the approved digest"
        );
        let document: Document = serde_json::from_slice(&content).context("read manifest")?;
        ensure!(
            document.format_version == crate::migration_plan::FORMAT_VERSION,
            "unsupported manifest version {}",
            document.format_version
        );
        let source = Self {
            manifest: content,
            instance: document.source.source_instance,
            manifest_sha256,
            namespace_count: document.namespaces.len(),
            namespaces: document
                .namespaces
                .into_iter()
                .map(|row| (row.id, row))
                .collect(),
            projects: document
                .projects
                .into_iter()
                .map(|row| (row.source_project, row))
                .collect(),
            findings: document.findings,
            root: snapshot.canonicalize().context("open snapshot directory")?,
            files: document
                .stores
                .iter()
                .flat_map(|store| &store.files)
                .map(|file| (file.path.clone(), file.clone()))
                .collect(),
        };
        for project in source.projects.values() {
            if let Some(expected) = project.version_inventory() {
                source.check_review_versions(project, expected)?;
            }
        }
        crate::migration_plan::files::check(
            &source.root,
            &source.instance,
            &document.stores,
            source
                .projects
                .iter()
                .map(|(id, project)| (*id, &project.records))
                .collect(),
        )?;
        source
            .verify_repositories(&document.stores, &document.repositories)
            .await?;
        Ok(source)
    }

    /// Check the independent inventory before importing even the first account.
    /// A truncated export can still have consistent inline_diffs and inline_diff_ids.
    fn check_review_versions(&self, project: &Project, expected: &Relation) -> Result<()> {
        // An absent array is different from an explicit null in CE exports.
        fn array<'de, D, T>(d: D) -> Result<Option<Vec<T>>, D::Error>
        where
            D: serde::Deserializer<'de>,
            T: Deserialize<'de>,
        {
            Vec::deserialize(d).map(Some)
        }

        #[derive(Deserialize)]
        struct Review {
            id: i64,
            source_project_id: Option<i64>,
            state: Option<String>,
            latest_merge_request_diff_id: Option<i64>,
            #[serde(default, deserialize_with = "array")]
            inline_diff_ids: Option<Vec<i64>>,
            #[serde(default, deserialize_with = "array")]
            inline_diffs: Option<Vec<Diff>>,
        }
        #[derive(Deserialize)]
        struct Diff {
            id: i64,
            merge_request_id: i64,
            project_id: i64,
        }

        let id = project.source_project;
        let path = super::steps::relation(id, super::steps::Stage::MergeRequests);
        let mut identities = Vec::new();
        let needs_reviews = project
            .relations
            .get("merge_requests")
            .is_some_and(|reviews| reviews.records > 0);
        if expected.records != 0
            || needs_reviews
            || self.has(&path)
            || self.root.join(&path).try_exists()?
        {
            let file = self.file(&path)?;
            let mut seen = BTreeSet::new();
            crate::import_export::read_rows(&file.path, |line, _| {
                // The importer accounts for other projects as skipped before reading diffs.
                let scope: crate::import_reviews::Scope = serde_json::from_slice(line)?;
                if scope.target_project_id != Some(id) {
                    return Ok(());
                }
                let row: Review = serde_json::from_slice(line)
                    .map_err(|_| anyhow::anyhow!("invalid merge request diff inventory"))?;
                let Some(diffs) = row.inline_diffs else {
                    ensure!(
                        row.inline_diff_ids.is_none() && row.latest_merge_request_diff_id.is_none(),
                        "missing inline diff history for project {id}"
                    );
                    return Ok(());
                };
                let latest = row
                    .latest_merge_request_diff_id
                    .context("missing latest diff ID")?;
                ensure!(
                    row.id > 0
                        && row.source_project_id == Some(id)
                        && diffs.last().is_some_and(|v| v.id == latest)
                        && (row.inline_diff_ids.is_some()
                            || row.state.as_deref() == Some("opened")),
                    "invalid merge request diff inventory for project {id}"
                );
                let ids = row.inline_diff_ids.unwrap_or_else(|| vec![latest]);
                ensure!(
                    ids.into_iter().eq(diffs.iter().map(|v| v.id))
                        && diffs.windows(2).all(|pair| pair[0].id < pair[1].id),
                    "inline diff IDs differ from the exported versions for project {id}"
                );
                for version in diffs {
                    ensure!(
                        version.project_id == id
                            && version.merge_request_id == row.id
                            && (1..i64::MAX).contains(&version.id)
                            && seen.insert(version.id),
                        "invalid merge request diff in project {id}"
                    );
                    identities.push(format!("{}:{}", row.id, version.id));
                }
                Ok(())
            })?;
        }
        ensure!(
            identities.len() == expected.records,
            "merge request diff version count differs from the approved manifest for project {id}"
        );
        let ids = identities.iter().map(String::as_str).collect();
        ensure!(
            crate::import_outcomes::identities_sha256(ids) == expected.identities_sha256,
            "merge request diff version identities differ from the approved manifest for project {id}"
        );
        Ok(())
    }

    /// Recompute the graph even for a newly approved digest. This must precede schema setup.
    async fn verify_repositories(
        &self,
        stores: &[Store],
        approved: &[repositories::Repository],
    ) -> Result<()> {
        for file in self.files.values().filter(|file| {
            repositories::is_bundle(&file.path) || repositories::is_metadata(&file.path)
        }) {
            self.verify(file)?;
        }
        for (id, project) in &self.projects {
            // The execution plan and remaining-work report both use support. A
            // missing or edited classification must never silently omit history.
            for name in ["lfs_objects", "wiki", "snippets"] {
                let expected = project
                    .records
                    .get(name)
                    .map(|&count| crate::migration_plan::classify(name, count).0);
                ensure!(
                    project.support.get(name).copied() == expected,
                    "repository stage {name} disagrees with the approved counts for project {id}"
                );
            }
            let path = format!("projects/{id}/lfs");
            if self.has_directory(&path) {
                self.directory(&path)?;
            }
        }
        let mut findings = Findings::default();
        let actual = repositories::inspect(
            &self.root,
            stores,
            self.projects
                .iter()
                .map(|(id, project)| (*id, &project.records))
                .collect(),
            &mut findings,
        )
        .await;
        if let Some(code) = findings.blocked_code() {
            anyhow::bail!(
                "repository graph failed preflight ({code}). Check the snapshot with plan-migration"
            );
        }
        ensure!(
            actual == approved,
            "repository graph differs from the approved manifest. Repeat plan-migration with the frozen snapshot"
        );
        Ok(())
    }

    pub fn has_directory(&self, path: &str) -> bool {
        let prefix = format!("{path}/");
        self.files
            .range(prefix.clone()..)
            .next()
            .is_some_and(|(key, _)| key.starts_with(&prefix))
    }

    pub fn has(&self, path: &str) -> bool {
        self.files.contains_key(path)
    }

    /// Verify one listed file.
    pub fn file(&self, path: &str) -> Result<Input> {
        let file = self
            .files
            .get(path)
            .with_context(|| format!("{path} is not listed in the approved manifest"))?;
        self.verify(file)?;
        Ok(Input {
            path: self.root.join(path),
            sha256: file.sha256.clone(),
        })
    }

    /// Count project-local export rows before any of the importers can skip
    /// a record from a different project or accept an incomplete export.
    pub fn check_rows(&self, project: &Project, kind: &str, path: &Path) -> Result<()> {
        let mut count = 0;
        crate::import_export::read_rows(path, |line, _| {
            #[derive(Deserialize)]
            struct Scope {
                project_id: i64,
            }
            let scope: Scope = serde_json::from_slice(line)
                .map_err(|_| anyhow::anyhow!("invalid project scope in {kind}"))?;
            ensure!(
                scope.project_id == project.source_project,
                "foreign project in {kind}"
            );
            count += 1;
            Ok(())
        })?;
        ensure!(
            project.records.get(kind) == Some(&count),
            "{kind} count differs from the approved manifest"
        );
        Ok(())
    }

    /// A source user ID can equal a group ID. Only the generated personal
    /// namespace ID competes with that group in the namespaces table.
    pub(super) fn namespace_ids(&self) -> Result<NamespaceIds> {
        ensure!(
            self.namespace_count == self.namespaces.len(),
            "duplicate namespace ID"
        );
        if self.has(EXISTING_ACCOUNTS) {
            let file = self.file(EXISTING_ACCOUNTS)?;
            ensure!(
                std::fs::metadata(&file.path)?.len() == 0,
                "existing accounts require a target-specific namespace check"
            );
        }
        let file = self.file(ACCOUNTS)?;
        let users = crate::import_accounts::fresh_namespace_owners(&file.path)
            .map_err(|_| anyhow::anyhow!("need valid accounts without explicit mappings"))?;
        ensure!(!users.is_empty(), "empty source account inventory");
        let mut report = NamespaceIds::default();
        let mut owners = BTreeSet::new();
        for row in self.namespaces.values() {
            ensure!(row.id > 0 && row.id < i64::MAX, "invalid namespace ID");
            match row.kind {
                NamespaceType::Group => {
                    ensure!(row.owner_id.is_none(), "unexpected group owner ID");
                    report.group_collisions += usize::from(row.id <= users.len() as i64);
                }
                NamespaceType::User => {
                    let owner = row.owner_id.context("missing personal namespace owner")?;
                    let pos = users
                        .binary_search_by_key(&owner, |entry| entry.0)
                        .map_err(|_| anyhow::anyhow!("missing personal namespace account"))?;
                    let target = users[pos]
                        .1
                        .as_deref()
                        .context("inactive namespace owner")?;
                    ensure!(
                        row.parent_id.is_none()
                            && owners.insert(owner)
                            && row.target_path.as_deref() == Some(target),
                        "ambiguous personal namespace mapping"
                    );
                    report.personal_id_changes += usize::from(row.id != pos as i64 + 1);
                }
            }
        }
        report.unlisted_accounts = users.len() - owners.len();
        Ok(report)
    }

    /// Verify the account export together with the optional mapping to existing accounts.
    pub fn accounts(&self) -> Result<String> {
        self.file(ACCOUNTS)?;
        self.digest(
            [ACCOUNTS, EXISTING_ACCOUNTS]
                .iter()
                .filter_map(|name| self.files.get(*name)),
        )
    }

    /// Verify files and combine their digests.
    fn digest<'a>(&self, files: impl Iterator<Item = &'a StoredFile>) -> Result<String> {
        let mut hash = Sha256::new();
        for file in files {
            self.verify(file)?;
            hash.update(format!("{}  {}\n", file.sha256, file.path));
        }
        Ok(format!("{:x}", hash.finalize()))
    }

    /// Verify a directory. Its content must be exactly what the manifest lists below it.
    pub fn directory(&self, path: &str) -> Result<Input> {
        let prefix = format!("{path}/");
        let mut listed: BTreeMap<&str, &StoredFile> = self
            .files
            .range(prefix.clone()..)
            .take_while(|(name, _)| name.starts_with(&prefix))
            .map(|(name, file)| (name.as_str(), file))
            .collect();
        ensure!(
            !listed.is_empty(),
            "{path} has no files in the approved manifest"
        );
        let sha256 = self.digest(listed.values().copied())?;
        let mut pending = vec![path.to_owned()];
        while let Some(directory) = pending.pop() {
            for entry in std::fs::read_dir(self.root.join(&directory))? {
                let entry = entry?;
                let name = entry.file_name();
                let name = format!("{directory}/{}", name.to_string_lossy());
                if entry.file_type()?.is_dir() {
                    pending.push(name);
                } else {
                    ensure!(
                        listed.remove(name.as_str()).is_some(),
                        "{name} is not listed in the approved manifest"
                    );
                }
            }
        }
        Ok(Input {
            path: self.root.join(path),
            sha256,
        })
    }

    fn verify(&self, file: &StoredFile) -> Result<()> {
        let path = self.root.join(&file.path);
        ensure!(
            path.starts_with(&self.root)
                && path.canonicalize().is_ok_and(|real| real == path)
                && path.is_file(),
            "{} is missing or a link",
            file.path
        );
        let mut input = File::open(&path)?;
        ensure!(
            input.metadata()?.len() == file.size,
            "{} changed since the manifest was approved",
            file.path
        );
        let mut hash = Sha256::new();
        io::copy(&mut input, &mut hash)?;
        ensure!(
            format!("{:x}", hash.finalize()) == file.sha256,
            "{} changed since the manifest was approved",
            file.path
        );
        Ok(())
    }

    /// The parent of a fork, if this migration imports it as well.
    pub fn planned_parent(&self, project: &Project) -> Option<i64> {
        project
            .forked_from
            .filter(|parent| self.projects.contains_key(parent))
    }

    /// Every group with its top-level group. The export of the latter contains the whole tree.
    pub fn groups(&self) -> impl Iterator<Item = (i64, i64)> {
        self.namespaces
            .values()
            .filter(|row| row.kind == NamespaceType::Group)
            .map(|row| {
                let mut root = row;
                // The planner allows only parents with a shorter path.
                while let Some(parent) = root.parent_id.and_then(|id| self.namespaces.get(&id)) {
                    root = parent;
                }
                (row.id, root.id)
            })
    }

    pub fn is_personal(&self, project: &Project) -> bool {
        self.namespaces
            .get(&project.namespace_id)
            .is_some_and(|namespace| namespace.kind == NamespaceType::User)
    }
}
