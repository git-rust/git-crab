use super::{LIMIT, SecureFile, seal, serialize_writes, valid_name};
use crate::ci::secrets::{Key, Scope};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use rustix::fs::{Mode, OFlags, openat};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::PgPool;
use std::{collections::HashSet, fs::File, io::Read, os::unix::fs::OpenOptionsExt, path::PathBuf};
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct Options {
    #[arg(long)]
    owner: String,
    #[arg(long)]
    name: String,
    #[arg(long)]
    repos: PathBuf,
    /// JSON object containing source_instance, project_id and secure_files from the CE project API.
    #[arg(long)]
    source: PathBuf,
    /// Directory of authenticated CE downloads named <secure_file_id>.bin.
    #[arg(long)]
    files: PathBuf,
    #[arg(long)]
    source_instance: String,
    #[arg(long)]
    source_project: i64,
}

#[derive(Deserialize)]
struct Snapshot {
    source_instance: String,
    project_id: i64,
    secure_files: Vec<Record>,
}

#[derive(Deserialize)]
struct Record {
    id: i64,
    name: String,
    checksum: String,
    checksum_algorithm: String,
    created_at: DateTime<Utc>,
    expires_at: Option<DateTime<Utc>>,
    metadata: Option<Value>,
}

#[derive(sqlx::FromRow)]
struct Previous {
    #[sqlx(flatten)]
    info: SecureFile,
    ciphertext: Option<Vec<u8>>,
    source_instance: Option<String>,
    source_project: Option<i64>,
}

pub(crate) async fn run(db: &PgPool, opts: Options) -> Result<()> {
    const MANIFEST_LIMIT: u64 = 8 * 1024 * 1024;
    let manifest = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&opts.source)?;
    let meta = manifest.metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= MANIFEST_LIMIT,
        "Invalid secure-file manifest"
    );
    let mut buffer = Vec::new();
    manifest.take(MANIFEST_LIMIT + 1).read_to_end(&mut buffer)?;
    ensure!(
        buffer.len() <= MANIFEST_LIMIT as usize,
        "Secure-file manifest exceeds its limit"
    );
    let snapshot: Snapshot =
        serde_json::from_slice(&buffer).context("Read secure-file snapshot")?;
    ensure!(
        opts.source_project > 0
            && snapshot.project_id == opts.source_project
            && !opts.source_instance.trim().is_empty()
            && opts.source_instance.len() <= 255
            && !opts.source_instance.chars().any(char::is_control)
            && snapshot.source_instance == opts.source_instance,
        "Secure-file snapshot source does not match the requested project and instance"
    );
    let directory = File::options()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(&opts.files)?;
    let mut tx = db.begin().await?;
    let project: Uuid = sqlx::query_scalar(
        "SELECT id FROM forge_projects WHERE ready AND owner=$1 AND name=$2 FOR SHARE",
    )
    .bind(opts.owner)
    .bind(opts.name)
    .fetch_optional(&mut *tx)
    .await?
    .context("Ready target project not found")?;
    serialize_writes(&mut tx, project).await?;
    let key = Key::load(&opts.repos, db).await?;
    let (mut imported, mut matched, mut deleted) = (0, 0, 0);
    let mut ids = HashSet::new();
    let mut names = HashSet::new();
    for row in &snapshot.secure_files {
        ensure!(
            row.id > 0
                && row.id < i64::MAX
                && ids.insert(row.id)
                && valid_name(&row.name)
                && names.insert(&row.name),
            "Invalid or repeated secure-file ID or name"
        );
        ensure!(
            row.checksum_algorithm == "sha256"
                && row.checksum.len() == 64
                && row.metadata.as_ref().is_none_or(Value::is_object),
            "Invalid secure-file checksum or metadata"
        );
        let filename = format!("{}.bin", row.id);
        let file = File::from(
            openat(
                &directory,
                filename.as_str(),
                OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::NONBLOCK,
                Mode::empty(),
            )
            .with_context(|| format!("Open secure-file download {}", row.id))?,
        );
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && (1..=LIMIT as u64).contains(&meta.len()),
            "Invalid secure-file download size"
        );
        buffer.clear();
        file.take(LIMIT as u64 + 1).read_to_end(&mut buffer)?;
        let expected = Sha256::digest(&buffer);
        ensure!(
            (1..=LIMIT).contains(&buffer.len())
                && data_encoding::HEXLOWER.encode(expected.as_slice()) == row.checksum,
            "Secure-file download {} differs from its manifest",
            row.id
        );

        let previous: Option<Previous> = sqlx::query_as(
            "SELECT id,name,checksum,created_at,expires_at,metadata,ciphertext,source_instance,source_project
             FROM ci_secure_files WHERE project_id=$1 AND id=$2",
        )
        .bind(project)
        .bind(row.id)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(previous) = previous {
            ensure!(
                previous.source_instance.as_deref() == Some(opts.source_instance.as_str())
                    && previous.source_project == Some(opts.source_project)
                    && previous.info.name == row.name
                    && previous.info.checksum.as_slice() == expected.as_slice()
                    && previous.info.created_at == row.created_at
                    && previous.info.expires_at == row.expires_at
                    && previous.info.metadata == row.metadata,
                "Existing secure file {} differs from this snapshot",
                row.id
            );
            if let Some(ciphertext) = previous.ciphertext {
                let existing =
                    key.open_bytes(project, &row.name, Scope::SecureFile(row.id), &ciphertext)?;
                ensure!(
                    existing == buffer,
                    "Existing secure-file contents differ from the snapshot"
                );
                matched += 1;
            } else {
                deleted += 1;
            }
            continue;
        }
        let ciphertext = seal(&key, project, row.id, &row.name, &buffer)?;
        sqlx::query(
            "INSERT INTO ci_secure_files(project_id,id,name,checksum,ciphertext,created_at,expires_at,metadata,source_instance,source_project)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
        )
        .bind(project)
        .bind(row.id)
        .bind(&row.name)
        .bind(expected.as_slice())
        .bind(ciphertext)
        .bind(row.created_at)
        .bind(row.expires_at)
        .bind(&row.metadata)
        .bind(&opts.source_instance)
        .bind(opts.source_project)
        .execute(&mut *tx)
        .await
        .with_context(|| format!("Preserve secure-file ID {}", row.id))?;
        imported += 1;
    }
    tx.commit().await?;
    println!(
        "{}",
        json!({"imported": imported, "matched": matched, "locally_deleted": deleted})
    );
    Ok(())
}
