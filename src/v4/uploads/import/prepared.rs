//! Resolve upload URLs in memory from the original frozen project metadata.
//! The reviewed upload rows bind its digest from the approved capture.
use super::child;
use crate::migration_plan::sha256;
use anyhow::{Context, Result, ensure};
use rustix::fs::OFlags;
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::Read,
    os::unix::fs::PermissionsExt,
    path::Path,
};

const LIMIT: u64 = 32 * 1024 * 1024;

#[derive(Deserialize)]
struct Project {
    project_id: i64,
    uploads: Vec<Upload>,
}

#[derive(Deserialize)]
pub(super) struct Upload {
    id: i64,
    project_id: Option<i64>,
    pub filename: String,
    pub secret: String,
}

pub(super) fn valid(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn open(root: &Path, project: i64) -> Result<File> {
    ensure!(
        root.is_absolute() && root.canonicalize()? == root,
        "Expected a resolved absolute upload metadata root"
    );
    // Walk from / with O_NOFOLLOW, including the operator-supplied ancestors.
    let mut dir = File::open("/")?;
    for part in root.components().skip(1) {
        dir = child(&dir, part.as_os_str(), OFlags::DIRECTORY)?;
    }
    ensure!(
        dir.metadata()?.permissions().mode() & 0o077 == 0,
        "Upload metadata root must be private"
    );
    let projects = child(&dir, "project-files", OFlags::DIRECTORY)?;
    let source = child(&projects, project.to_string(), OFlags::DIRECTORY)?;
    let file = child(&source, "metadata.json", OFlags::empty())?;
    let info = file.metadata()?;
    ensure!(
        info.is_file() && info.len() <= LIMIT && info.permissions().mode() & 0o077 == 0,
        "Expected private regular upload metadata up to 32 MiB"
    );
    Ok(file)
}

pub(super) fn load(
    root: Option<&Path>,
    project: i64,
    expected: &str,
) -> Result<BTreeMap<i64, Upload>> {
    let root = root.context("Prepared uploads require --upload-metadata-root")?;
    let mut bytes = Vec::new();
    open(root, project)?
        .take(LIMIT + 1)
        .read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() as u64 <= LIMIT && sha256(&bytes) == expected,
        "Frozen upload metadata differs from the approved snapshot"
    );
    let original: Project = serde_json::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("Invalid frozen upload metadata"))?;
    ensure!(
        original.project_id == project,
        "Foreign frozen upload metadata"
    );
    let mut by_id = BTreeMap::new();
    let mut links = BTreeSet::new();
    for row in original.uploads {
        ensure!(
            row.project_id.is_none_or(|id| id == project)
                && valid(&row.secret)
                && links.insert((row.secret.clone(), row.filename.clone()))
                && by_id.insert(row.id, row).is_none(),
            "Invalid or repeated frozen upload"
        );
    }
    Ok(by_id)
}
