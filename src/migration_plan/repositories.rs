//! Reconcile repository inputs before the target database or storage is opened.
//! The caller verifies file digests and containment before Git sees any path.

use super::{
    Findings,
    capture::{Store, StoreKind},
};
use crate::{import, lfs};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::{BufRead, BufReader, Read},
    path::Path,
};

#[derive(Serialize, Deserialize, Eq, PartialEq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Project,
    Wiki,
    Snippet,
}

#[derive(Serialize, Deserialize, Eq, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Repository {
    storage: String,
    source_project: i64,
    kind: Kind,
    path: String,
    default_branch: String,
    refs: BTreeMap<String, String>,
    reachable_objects: u64,
    object_format: String,
    object_dependencies: String,
    lfs: BTreeMap<String, u64>,
}

/// Classify failures that would otherwise be indistinguishable after the public-only fetch.
/// Only Git can establish whether the pack itself is complete.
fn advertised(
    path: &Path,
    name: &str,
    findings: &mut Findings,
) -> Result<Option<BTreeMap<String, String>>> {
    let file = File::open(path)?.take(crate::import_inventory::SIZE_LIMIT as u64);
    let mut lines = BufReader::new(file).lines();
    if !matches!(
        lines.next().transpose()?.as_deref(),
        Some("# v2 git bundle" | "# v3 git bundle")
    ) {
        findings.blocked(
            "unsupported_repository_format",
            name,
            "Export a complete SHA-1 Git bundle (v2 or v3)",
        );
        return Ok(None);
    }
    let mut refs = BTreeMap::new();
    for line in lines {
        let line = line?;
        if line.is_empty() {
            return Ok(Some(refs));
        }
        if line.starts_with('-') {
            findings.blocked("incremental_bundle", name, "Materialize all prerequisites from the frozen source, including its object pools, and create a full bundle");
            return Ok(None);
        }
        if line.starts_with('@') {
            if line != "@object-format=sha1" {
                findings.blocked(
                    "unsupported_repository_format",
                    name,
                    "Export a full SHA-1 bundle without filters or other capabilities",
                );
                return Ok(None);
            }
            continue;
        }
        let (oid, reference) = line.split_once(' ').context("invalid bundle reference")?;
        if reference != "HEAD"
            && !reference.starts_with("refs/heads/")
            && !reference.starts_with("refs/tags/")
        {
            findings.blocked("private_repository_refs", name, "Reconcile review-only commits and private refs separately before exporting only HEAD, branches and tags. Never publish private refs as branches");
            return Ok(None);
        }
        ensure!(
            refs.insert(reference.to_owned(), oid.to_owned()).is_none(),
            "duplicate reference"
        );
    }
    anyhow::bail!("missing or oversized bundle header")
}

async fn inspect_bundle(
    path: &Path,
    name: &str,
    storage: &str,
    id: i64,
    kind: Kind,
    findings: &mut Findings,
) -> Result<Option<Repository>> {
    let Some(mut refs) = advertised(path, name, findings)? else {
        return Ok(None);
    };
    let head = refs.remove("HEAD");
    if kind == Kind::Project {
        ensure!(head.is_some(), "missing HEAD");
    } else {
        ensure!(
            path.metadata()?.len() <= 128 * 1024 * 1024 && refs.len() == 1,
            "invalid wiki or snippet"
        );
        ensure!(
            kind != Kind::Wiki || refs.contains_key("refs/heads/main"),
            "missing wiki main branch"
        );
    }
    let staging = tempfile::tempdir()?;
    let repo = import::bundle::unpack(path, staging.path(), None).await?;
    let repo = repo.path();
    import::verify_objects(repo, "verify repository history").await?;
    let read = |args: &[&str]| {
        let mut command = crate::projects::git();
        command.current_dir(repo).args(args);
        async move {
            let output = command.output().await?;
            ensure!(output.status.success(), "repository inspection failed");
            Ok::<_, anyhow::Error>(String::from_utf8(output.stdout)?)
        }
    };
    let branch = read(&["symbolic-ref", "HEAD"]).await?;
    let branch = branch.trim_end();
    ensure!(
        refs.contains_key(branch)
            && head
                .as_ref()
                .is_none_or(|oid| refs.get(branch) == Some(oid)),
        "HEAD differs"
    );
    let actual = read(&["for-each-ref", "--format=%(objectname) %(refname)"]).await?;
    ensure!(
        actual.lines().count() == refs.len()
            && actual.lines().all(|line| {
                line.split_once(' ').is_some_and(|(oid, reference)| {
                    refs.get(reference).is_some_and(|found| found == oid)
                })
            }),
        "bundle references differ"
    );
    let count = read(&["rev-list", "--objects", "--all", "--count"]).await?;
    let mut pointers = BTreeMap::new();
    lfs::pointers::visit(repo, None, |oid, bytes| {
        ensure!(
            pointers
                .insert(oid.to_owned(), bytes)
                .is_none_or(|old| old == bytes),
            "inconsistent LFS sizes"
        );
        Ok(())
    })?;
    if kind != Kind::Project && !pointers.is_empty() {
        findings.blocked(
            "unsupported_repository_lfs",
            name,
            "Reconcile LFS objects in wiki or snippet history separately",
        );
        return Ok(None);
    }
    Ok(Some(Repository {
        storage: storage.to_owned(),
        source_project: id,
        kind,
        path: name.to_owned(),
        default_branch: branch
            .strip_prefix("refs/heads/")
            .context("invalid branch")?
            .to_owned(),
        refs,
        reachable_objects: count.trim().parse()?,
        object_format: "sha1".to_owned(),
        object_dependencies: "self_contained".to_owned(),
        lfs: pointers,
    }))
}

fn identify(name: &str) -> Option<(i64, Kind)> {
    let (project, file) = name.strip_prefix("projects/")?.split_once('/')?;
    let id: i64 = project.parse().ok()?;
    if id <= 0 || project != id.to_string() {
        return None;
    }
    let kind = match file {
        "project.bundle" => Kind::Project,
        "project.wiki.bundle" => Kind::Wiki,
        _ => {
            let snippet = file.strip_prefix("snippets/")?.strip_suffix(".bundle")?;
            let number: i64 = snippet.parse().ok()?;
            if number <= 0 || snippet != number.to_string() {
                return None;
            }
            Kind::Snippet
        }
    };
    Some((id, kind))
}

pub(crate) fn is_bundle(name: &str) -> bool {
    name.strip_prefix("projects/")
        .and_then(|path| path.split_once('/'))
        .is_some_and(|(_, file)| {
            file.ends_with(".bundle") && (!file.contains('/') || file.starts_with("snippets/"))
        })
}

pub(crate) fn is_metadata(name: &str) -> bool {
    name.strip_prefix("projects/")
        .and_then(|path| path.split_once('/'))
        .is_some_and(|(_, file)| matches!(file, "snippets.ndjson" | "tree/project_feature.ndjson"))
}

/// Match both directions. An extra bundle without a metadata row would otherwise be
/// ignored, and a row without its bundle would fail only after importing the project.
fn check_metadata(
    root: &Path,
    id: i64,
    records: &BTreeMap<String, u64>,
    files: &BTreeSet<String>,
) -> Result<()> {
    #[derive(Deserialize)]
    struct Wiki {
        project_id: i64,
        wiki_access_level: i64,
    }
    #[derive(Deserialize)]
    struct Snippet {
        project_id: i64,
        id: i64,
        visibility: String,
    }

    if files.contains(&format!("projects/{id}/project.wiki.bundle")) {
        let path = format!("projects/{id}/tree/project_feature.ndjson");
        ensure!(
            files.contains(&path) && records.get("wiki") == Some(&1),
            "missing wiki metadata"
        );
        let mut found = false;
        crate::import_export::read_rows(&root.join(path), |bytes, _| {
            let row: Wiki = serde_json::from_slice(bytes)?;
            ensure!(
                !found && row.project_id == id && matches!(row.wiki_access_level, 0 | 10 | 20),
                "invalid wiki feature"
            );
            found = true;
            Ok(())
        })?;
        ensure!(found, "empty wiki feature");
    }

    let path = format!("projects/{id}/snippets.ndjson");
    let prefix = format!("projects/{id}/snippets/");
    let mut bundles: BTreeSet<_> = files
        .range(prefix.clone()..)
        .take_while(|name| name.starts_with(&prefix))
        .map(String::as_str)
        .collect();
    if files.contains(&path) {
        ensure!(
            records.get("snippets") == Some(&(bundles.len() as u64)),
            "snippet count mismatch"
        );
        crate::import_export::read_rows(&root.join(path), |bytes, _| {
            let row: Snippet = serde_json::from_slice(bytes)?;
            let bundle = format!("{prefix}{}.bundle", row.id);
            ensure!(
                row.project_id == id
                    && row.visibility == "private"
                    && bundles.remove(bundle.as_str()),
                "invalid snippet metadata"
            );
            Ok(())
        })?;
    }
    ensure!(bundles.is_empty(), "unmatched snippet history");
    Ok(())
}

pub(crate) async fn inspect(
    root: &Path,
    stores: &[Store],
    projects: BTreeMap<i64, &BTreeMap<String, u64>>,
    findings: &mut Findings,
) -> Vec<Repository> {
    let mut graph = Vec::new();
    let mut objects = BTreeMap::new();
    let mut missing: BTreeSet<_> = projects.keys().copied().collect();
    let mut files = BTreeSet::new();
    for store in stores {
        for file in &store.files {
            let name = &file.path;
            if (is_bundle(name) || is_metadata(name)) && !files.insert(name.clone()) {
                findings.blocked("duplicate_file", name, "Assign each file to one store");
                continue;
            }
            if name.starts_with("projects/")
                && name.split('/').nth(2) == Some("lfs")
                && (store.kind != StoreKind::Lfs
                    || objects
                        .insert(name.clone(), (file.sha256.as_str(), file.size))
                        .is_some())
            {
                findings.blocked(
                    "repository_lfs_mismatch",
                    name,
                    "List each project-local object exactly once under its LFS store",
                );
            }
            if !is_bundle(name) {
                continue;
            }
            let Some((id, kind)) = identify(name)
                .filter(|(id, _)| store.kind == StoreKind::Gitaly && projects.contains_key(id))
            else {
                findings.blocked(
                    "unknown_repository",
                    name,
                    "List each repository under the Gitaly location of its source project",
                );
                continue;
            };
            if kind == Kind::Project {
                missing.remove(&id);
            }
            let result =
                inspect_bundle(&root.join(name), name, &store.location, id, kind, findings).await;
            match result {
                Ok(Some(repository)) => graph.push(repository),
                Ok(None) => (),
                Err(_) => findings.blocked("invalid_repository_bundle", name, "Check full history, tags and an unambiguous default branch. For empty repositories use the standalone bare repository importer"),
            }
        }
    }
    for id in missing {
        findings.blocked("missing_project_bundle", id, "Supply a complete project.bundle with HEAD or migrate empty bare repositories separately");
    }
    for repo in graph.iter().filter(|repo| repo.kind == Kind::Project) {
        let id = repo.source_project;
        if check_metadata(root, id, projects[&id], &files).is_err() {
            findings.blocked("repository_metadata_mismatch", id, "Match wiki features and private snippet IDs to their source project, inventory counts and bundles");
        }
        let expected = projects[&id]
            .get("lfs_objects")
            .copied()
            .unwrap_or_default();
        let mut valid = repo.lfs.len() as u64 == expected;
        for (oid, &size) in &repo.lfs {
            let path = format!("projects/{id}/lfs/{}/{}/{oid}", &oid[..2], &oid[2..4]);
            valid &= objects.remove(&path) == Some((oid.as_str(), size));
        }
        if !valid {
            findings.blocked("repository_lfs_mismatch", id, "Match each reachable LFS OID and size with its project-local bytes and inventory count");
        }
    }
    for path in objects.keys() {
        findings.blocked(
            "unreferenced_lfs_object",
            path,
            "Supply only the objects reachable in this project's public history",
        );
    }
    graph.sort_by(|a, b| a.path.cmp(&b.path));
    graph
}
