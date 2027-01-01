pub(crate) mod reconcile;
pub mod records;

use anyhow::{Context, Result, ensure};
use clap::Args;
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use std::{
    fs::File,
    io::{BufRead, BufReader, Read},
    path::{Path, PathBuf},
};
use uuid::Uuid;

#[derive(Args)]
pub struct Options {
    #[arg(long)]
    pub owner: String,
    #[arg(long)]
    pub name: String,
    /// Numeric project ID in the source GitLab database.
    #[arg(long, value_parser = clap::value_parser!(i64).range(1..))]
    pub source_project: i64,
    /// Source NDJSON snapshot or relation file from a GitLab project export.
    #[arg(long)]
    pub source: PathBuf,
}

impl Options {
    pub async fn target(&self, db: &mut PgConnection) -> Result<Uuid> {
        sqlx::query_scalar(
            "SELECT id FROM forge_projects WHERE owner=$1 AND name=$2 AND ready FOR NO KEY UPDATE",
        )
        .bind(&self.owner)
        .bind(&self.name)
        .fetch_optional(db)
        .await?
        .context("ready target project not found")
    }
}

/// Receipts of every importer share this identifier, so all of them accept the same form.
pub(crate) fn validate_source_instance(source_instance: &str) -> Result<()> {
    ensure!(
        (1..=128).contains(&source_instance.len())
            && source_instance
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b)),
        "invalid source-instance identifier"
    );
    Ok(())
}

pub fn read_rows(path: &Path, mut visit: impl FnMut(&[u8], usize) -> Result<()>) -> Result<()> {
    const LIMIT: u64 = 32 * 1024 * 1024;
    const LINE: u64 = 1024 * 1024;
    let file = File::open(path).with_context(|| format!("open {}", path.display()))?;
    let meta = file.metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= LIMIT,
        "expected regular NDJSON file up to 32 MiB"
    );
    let mut reader = BufReader::new(file);
    let mut line = Vec::new();
    let mut total = 0;
    for number in 1.. {
        line.clear();
        let bytes = reader
            .by_ref()
            .take(LINE + 1)
            .read_until(b'\n', &mut line)? as u64;
        if bytes == 0 {
            return Ok(());
        }
        total += bytes;
        ensure!(
            bytes <= LINE && total <= LIMIT && number <= 50_000,
            "export exceeds size or row limit"
        );
        if !line.iter().all(u8::is_ascii_whitespace) {
            visit(&line, number).with_context(|| format!("export line {number}"))?;
        }
    }
    unreachable!()
}

pub fn fingerprint(value: &impl serde::Serialize) -> Result<Vec<u8>> {
    Ok(Sha256::digest(serde_json::to_vec(value)?).to_vec())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn source_instance_identifiers_keep_one_form() {
        let longest = "a".repeat(128);
        for valid in [
            "a",
            "7",
            "ce-lab",
            "ce_lab",
            "gitlab.example.com",
            "CE",
            &longest,
        ] {
            assert!(validate_source_instance(valid).is_ok(), "{valid:?}");
        }
        let too_long = "a".repeat(129);
        for invalid in [
            "",
            " ",
            "ce lab",
            "ce-lab\n",
            "\tce",
            "ce/lab",
            "ce:80",
            "caf\u{e9}",
            &too_long,
        ] {
            let error = validate_source_instance(invalid).unwrap_err();
            assert_eq!(
                error.to_string(),
                "invalid source-instance identifier",
                "{invalid:?}"
            );
        }
    }
}
