//! Optional file provenance produced by scripts/prepare_migration_files.py.
//! Never expose source filenames, download routes or secure-file contents in findings.
use super::{
    Store,
    capture::{StoreKind, valid_digest},
    sha256,
};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::Read,
    path::Path,
};

#[derive(Deserialize)]
struct Index {
    format_version: u32,
    source_instance: String,
    project_id: i64,
    capture_sha256: String,
    files: Vec<Object>,
}

#[derive(Deserialize)]
struct Object {
    project_id: i64,
    id: i64,
    package_id: Option<i64>,
    owner: Option<i64>,
    #[serde(rename = "type")]
    kind: String,
    visibility: String,
    backend: String,
    size: u64,
    sha256: String,
    path_sha256: String,
}

fn index(name: &str) -> bool {
    name.strip_prefix("projects/")
        .and_then(|path| path.split_once('/'))
        .is_some_and(|(_, suffix)| suffix == "file-inventory.json")
}

/// Every prepared project must originate at the same approved capture. Captures without
/// file inventories still follow the individual importer checks.
pub(crate) fn check(
    root: &Path,
    instance: &str,
    stores: &[Store],
    projects: BTreeMap<i64, &BTreeMap<String, u64>>,
) -> Result<()> {
    let mut indices = BTreeMap::new();
    let mut payloads = BTreeMap::new();
    for store in stores {
        for file in &store.files {
            if index(&file.path) {
                ensure!(
                    store.kind == StoreKind::Postgresql
                        && indices.insert(file.path.clone(), file).is_none(),
                    "invalid file inventory"
                );
            } else if file.path.starts_with("projects/")
                && matches!(
                    file.path.split('/').nth(2),
                    Some("generic-files" | "npm-files" | "uploads" | "secure")
                )
            {
                ensure!(
                    payloads
                        .insert(sha256(file.path.as_bytes()), (store, file))
                        .is_none(),
                    "duplicate payload"
                );
            }
        }
    }
    if indices.is_empty() {
        return Ok(());
    }
    let mut checkpoint = None;
    for (id, records) in projects {
        let path = format!("projects/{id}/file-inventory.json");
        let entry = indices
            .remove(&path)
            .context("missing project file inventory")?;
        let path = root.join(path);
        ensure!(
            path.canonicalize()? == path && path.is_file(),
            "invalid file inventory path"
        );
        let mut bytes = Vec::new();
        File::open(path)?
            .take(16 * 1024 * 1024 + 1)
            .read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() <= 16 * 1024 * 1024
                && bytes.len() as u64 == entry.size
                && sha256(&bytes) == entry.sha256,
            "file inventory changed"
        );
        let index: Index = serde_json::from_slice(&bytes).context("read project file inventory")?;
        ensure!(
            index.format_version == 1
                && index.project_id == id
                && index.source_instance == instance
                && valid_digest(&index.capture_sha256)
                && checkpoint
                    .as_ref()
                    .is_none_or(|previous| previous == &index.capture_sha256),
            "foreign file inventory"
        );
        checkpoint = Some(index.capture_sha256);
        let mut identities = BTreeSet::new();
        let mut counts: BTreeMap<&str, BTreeSet<i64>> = BTreeMap::new();
        for object in index.files {
            let (store, file) = payloads
                .remove(&object.path_sha256)
                .context("unlisted file")?;
            ensure!(
                object.project_id == id
                    && object.id > 0
                    && object.owner.is_none_or(|user| user > 0)
                    && object.size == file.size
                    && object.sha256 == file.sha256
                    && object.backend == store.location,
                "file inventory metadata mismatch"
            );
            let (kind, record, directory, identity) = match object.kind.as_str() {
                "uploads" => (StoreKind::Uploads, "uploads", "uploads", object.id),
                "secure_files" => (StoreKind::SecureFiles, "secure_files", "secure", object.id),
                "generic" => (
                    StoreKind::Packages,
                    "generic_packages",
                    "generic-files",
                    object.package_id.context("missing package")?,
                ),
                "npm" => (
                    StoreKind::Packages,
                    "npm_packages",
                    "npm-files",
                    object.package_id.context("missing package")?,
                ),
                _ => anyhow::bail!("unsupported package type"),
            };
            let prefix = format!("projects/{id}/{directory}/");
            ensure!(
                kind == store.kind
                    && identity > 0
                    && identities.insert((kind, object.id))
                    && file.path.starts_with(&prefix)
                    && (kind == StoreKind::Uploads
                        || file.path == format!("{prefix}{}.bin", object.id)),
                "wrong file inventory identity"
            );
            let visible = match kind {
                StoreKind::SecureFiles => object.visibility == "protected",
                _ => matches!(
                    object.visibility.as_str(),
                    "public" | "internal" | "private"
                ),
            };
            ensure!(visible, "invalid file visibility");
            counts.entry(record).or_default().insert(identity);
        }
        for kind in [
            "uploads",
            "secure_files",
            "generic_packages",
            "npm_packages",
        ] {
            ensure!(
                counts.get(kind).map_or(0, BTreeSet::len) as u64
                    == records.get(kind).copied().unwrap_or_default(),
                "file inventory count mismatch"
            );
        }
    }
    ensure!(
        indices.is_empty() && payloads.is_empty(),
        "unclaimed inventory or payload"
    );
    Ok(())
}
