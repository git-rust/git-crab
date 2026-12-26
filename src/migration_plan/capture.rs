//! The operator's description of the frozen source and the files that belong to it.

use super::{Findings, inventory::Inventory};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use data_encoding::HEXLOWER;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::{self, Read},
    os::unix::fs::OpenOptionsExt,
    path::{Component, Path, PathBuf},
};

const FORMAT_VERSION: u32 = 1;
const SIZE_LIMIT: u64 = 4 * 1024 * 1024;
const CE_VERSION: &str = "19.6.2";
/// CE encrypts CI variables, webhook secrets and integration settings with this key.
const REQUIRED_KEY: &str = "db_key_base";

/// Everything a CE instance stores outside its application code.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StoreKind {
    Postgresql,
    Gitaly,
    ObjectPools,
    Lfs,
    Uploads,
    Packages,
    CiArtifacts,
    CiTraces,
    SecureFiles,
    Redis,
    RegistryMetadata,
    RegistryBlobs,
}

impl StoreKind {
    const ALL: [Self; 12] = [
        Self::Postgresql,
        Self::Gitaly,
        Self::ObjectPools,
        Self::Lfs,
        Self::Uploads,
        Self::Packages,
        Self::CiArtifacts,
        Self::CiTraces,
        Self::SecureFiles,
        Self::Redis,
        Self::RegistryMetadata,
        Self::RegistryBlobs,
    ];

    /// Without these two there is no project to migrate.
    fn mandatory(self) -> bool {
        matches!(self, Self::Postgresql | Self::Gitaly)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StoreState {
    /// The listed files hold the content.
    Captured,
    /// The operator checked the store and found nothing in it.
    Empty,
    /// The feature is off on the source instance.
    Disabled,
    /// Content may exist and is missing from the snapshot.
    NotCaptured,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Document {
    format_version: u32,
    source_instance: String,
    edition: String,
    version: String,
    revision: String,
    schema_version: String,
    freeze: Freeze,
    #[serde(default)]
    features: BTreeSet<String>,
    stores: Vec<Store>,
    keys: Vec<Key>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Freeze {
    pub started_at: DateTime<Utc>,
    pub ended_at: DateTime<Utc>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Store {
    pub kind: StoreKind,
    /// Opaque location ID. The real address stays in the operator's private notes.
    pub location: String,
    pub state: StoreState,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_instance: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub captured_at: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub files: Vec<StoredFile>,
}

#[derive(Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct StoredFile {
    pub path: String,
    pub size: u64,
    pub sha256: String,
}

/// Names where a key is kept. The format has no field for its value.
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Key {
    pub name: String,
    pub reference: String,
}

pub(crate) struct Capture {
    document: Document,
}

/// The part of the snapshot description that goes into the manifest.
#[derive(Serialize)]
pub(crate) struct SourceRecord<'a> {
    pub(super) source_instance: &'a str,
    edition: &'a str,
    version: &'a str,
    revision: &'a str,
    schema_version: &'a str,
    freeze: &'a Freeze,
    features: &'a BTreeSet<String>,
    keys: &'a [Key],
}

pub(crate) fn sha256(content: &[u8]) -> String {
    HEXLOWER.encode(&Sha256::digest(content))
}

fn opaque(value: &str) -> bool {
    (1..=128).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
}

/// The only form that the manifest schema accepts.
pub(super) fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `scheme:location`. The scheme keeps a pasted secret from passing as a reference.
fn valid_reference(value: &str) -> bool {
    value.split_once(':').is_some_and(|(scheme, location)| {
        matches!(scheme, "vault" | "file" | "env" | "op")
            && (1..=256).contains(&location.len())
            && !location.chars().any(char::is_control)
    })
}

impl Capture {
    pub fn read(path: &Path, findings: &mut Findings) -> Result<Self> {
        let mut bytes = Vec::new();
        File::open(path)
            .with_context(|| format!("open {}", path.display()))?
            .take(SIZE_LIMIT + 1)
            .read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() as u64 <= SIZE_LIMIT,
            "snapshot description exceeds 4 MiB"
        );
        let mut document: Document =
            serde_json::from_slice(&bytes).context("read snapshot description")?;
        ensure!(
            document.format_version == FORMAT_VERSION,
            "unsupported snapshot description version {}",
            document.format_version
        );
        ensure!(
            opaque(&document.source_instance)
                && opaque(&document.revision)
                && opaque(&document.schema_version)
                && document.stores.iter().all(|store| opaque(&store.location)),
            "instance, revision, schema and location IDs may contain letters, digits, '.', '-' and '_'"
        );
        document
            .stores
            .sort_by(|a, b| (a.kind, &a.location).cmp(&(b.kind, &b.location)));
        for store in &mut document.stores {
            store.files.sort();
        }
        document.keys.sort();

        let directory = path.parent().unwrap_or(Path::new("."));
        let capture = Self { document };
        capture.check_source(findings);
        capture.check_stores(directory, findings)?;
        capture.check_keys(findings);
        Ok(capture)
    }

    pub fn source(&self) -> SourceRecord<'_> {
        SourceRecord {
            source_instance: &self.document.source_instance,
            edition: &self.document.edition,
            version: &self.document.version,
            revision: &self.document.revision,
            schema_version: &self.document.schema_version,
            freeze: &self.document.freeze,
            features: &self.document.features,
            keys: &self.document.keys,
        }
    }

    pub fn stores(&self) -> &[Store] {
        &self.document.stores
    }

    fn check_source(&self, findings: &mut Findings) {
        if self.document.edition != "ce" {
            findings.blocked(
                "unsupported_edition",
                &self.document.edition,
                "Capture a GitLab CE (FOSS) instance",
            );
        }
        if self.document.version != CE_VERSION {
            findings.blocked(
                "version_drift",
                &self.document.version,
                "Upgrade the source to GitLab CE 19.6.2 and capture it again",
            );
        }
        if self.document.freeze.ended_at < self.document.freeze.started_at {
            findings.blocked(
                "invalid_freeze",
                "freeze",
                "Record when writes stopped and when they resumed",
            );
        }
    }

    fn check_stores(&self, directory: &Path, findings: &mut Findings) -> Result<()> {
        let mut paths = BTreeSet::new();
        let mut locations = BTreeSet::new();
        for store in &self.document.stores {
            let subject = format!("{:?}/{}", store.kind, store.location);
            if !locations.insert((store.kind, &store.location)) {
                findings.blocked("duplicate_store", &subject, "List each store location once");
            }
            if store.state != StoreState::Captured {
                if !store.files.is_empty() {
                    findings.blocked(
                        "store_state_conflict",
                        &subject,
                        "Mark a store with files as captured or remove its files",
                    );
                }
                continue;
            }
            self.check_boundary(store, &subject, findings);
            if store.files.is_empty() {
                findings.blocked(
                    "store_without_files",
                    &subject,
                    "List the captured files, or mark the store as empty",
                );
            }
            for file in &store.files {
                if !paths.insert(&file.path) {
                    findings.blocked(
                        "duplicate_file",
                        &file.path,
                        "Assign each file to one store",
                    );
                }
                check_file(directory, file, findings)?;
            }
        }
        for kind in StoreKind::ALL {
            if !self.document.stores.iter().any(|store| store.kind == kind) {
                findings.blocked(
                    "store_not_declared",
                    format!("{kind:?}"),
                    "Declare every store as captured, empty, disabled or not_captured",
                );
            }
        }
        Ok(())
    }

    /// Files from different write boundaries or instances do not describe one state.
    fn check_boundary(&self, store: &Store, subject: &str, findings: &mut Findings) {
        let freeze = &self.document.freeze;
        let inside = store
            .captured_at
            .is_some_and(|at| (freeze.started_at..=freeze.ended_at).contains(&at));
        let foreign = store
            .source_instance
            .as_ref()
            .is_some_and(|instance| *instance != self.document.source_instance);
        if !inside || foreign {
            findings.blocked(
                "mixed_snapshot",
                subject,
                "Capture all stores of one instance within the same write freeze",
            );
        }
    }

    fn check_keys(&self, findings: &mut Findings) {
        let mut names = BTreeSet::new();
        for key in &self.document.keys {
            if !opaque(&key.name) || !names.insert(&key.name) || !valid_reference(&key.reference) {
                // The entry may hold a pasted secret, so it never reaches a report.
                findings.blocked(
                    "invalid_key_reference",
                    "keys",
                    "Reference each key once as vault:, file:, env: or op: and keep its value out",
                );
            }
        }
        if !self
            .document
            .keys
            .iter()
            .any(|key| key.name == REQUIRED_KEY)
        {
            findings.blocked(
                "missing_key_reference",
                REQUIRED_KEY,
                "Record where db_key_base is kept. CE encrypts variables and hook secrets with it",
            );
        }
    }

    /// Compare the declared stores with what the projects keep in them.
    pub fn check_required(&self, inventory: &Inventory, findings: &mut Findings) {
        let used = inventory.usage();
        for store in &self.document.stores {
            let objects = used.get(&store.kind).map_or(0, |usage| usage.objects);
            let required = store.kind.mandatory() || objects != 0;
            let subject = format!("{:?}/{}", store.kind, store.location);
            match store.state {
                StoreState::Captured => {}
                StoreState::NotCaptured if required => findings.blocked(
                    "required_store_not_captured",
                    subject,
                    "Capture the store within the write freeze and list its files",
                ),
                StoreState::NotCaptured => findings.needs_action(
                    "store_not_captured",
                    subject,
                    "Check the store on the source, then declare it empty, disabled or captured",
                ),
                StoreState::Empty | StoreState::Disabled if required => findings.blocked(
                    "store_contradicts_inventory",
                    subject,
                    "The inventory lists objects in this store. Capture it or correct the inventory",
                ),
                StoreState::Empty | StoreState::Disabled => {}
            }
        }
    }

    pub fn captured_bytes(&self) -> BTreeMap<StoreKind, u64> {
        let mut bytes = BTreeMap::new();
        for store in &self.document.stores {
            let size: u64 = store.files.iter().map(|file| file.size).sum();
            *bytes.entry(store.kind).or_default() += size;
        }
        bytes
    }
}

fn relative(path: &str) -> Option<PathBuf> {
    let path = Path::new(path);
    let normal = path
        .components()
        .all(|component| matches!(component, Component::Normal(_)));
    (normal && !path.as_os_str().is_empty()).then(|| path.to_owned())
}

fn check_file(directory: &Path, file: &StoredFile, findings: &mut Findings) -> Result<()> {
    let Some(path) = relative(&file.path).filter(|_| valid_digest(&file.sha256)) else {
        findings.blocked(
            "invalid_file_entry",
            &file.path,
            "Use a path below the snapshot directory and a lowercase SHA-256",
        );
        return Ok(());
    };
    let path = directory.join(path);
    // Resolve links in parent directories as well, so a listed file cannot leave the snapshot.
    let contained = path.canonicalize().is_ok_and(|real| {
        directory_of(directory).is_some_and(|root| real == root.join(&file.path))
    });
    if !contained {
        findings.blocked(
            "missing_file",
            &file.path,
            "Restore the regular file inside the snapshot directory. Links are not followed",
        );
        return Ok(());
    }
    let mut input = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&path)
        .with_context(|| format!("open {}", path.display()))?;
    let metadata = input.metadata()?;
    let mut hash = Sha256::new();
    let matches = metadata.is_file() && metadata.len() == file.size && {
        io::copy(&mut input, &mut hash)?;
        HEXLOWER.encode(&hash.finalize()) == file.sha256
    };
    if !matches {
        findings.blocked(
            "checksum_mismatch",
            &file.path,
            "Copy the file again from the frozen source and compare its size and SHA-256",
        );
    }
    Ok(())
}

fn directory_of(path: &Path) -> Option<PathBuf> {
    let path = if path.as_os_str().is_empty() {
        Path::new(".")
    } else {
        path
    };
    path.canonicalize().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn references_name_a_location_and_reject_bare_values() {
        for valid in ["vault:gitlab/db_key_base", "env:DB_KEY", "file:/root/key"] {
            assert!(valid_reference(valid), "{valid}");
        }
        for value in ["", "0f3ab7c9", "vault:", "https://example.invalid/key"] {
            assert!(!valid_reference(value), "{value}");
        }
    }

    #[test]
    fn snapshot_paths_stay_below_the_directory() {
        assert!(relative("db/ce.sql").is_some());
        for path in ["", "/etc/passwd", "../ce.sql", "db/../../ce.sql"] {
            assert!(relative(path).is_none(), "{path}");
        }
    }
}
