mod metadata;
mod prepared;

use super::storage::{LIMIT, Writer};
use anyhow::{Context, Result, ensure};
use futures_util::TryStreamExt;
use rustix::fs::{Dir, Mode, OFlags, openat};
use sha2::{Digest, Sha256};
use sqlx::PgPool;
use std::{
    collections::BTreeSet,
    fs::File,
    io::Read,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
};
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct Options {
    #[arg(long)]
    owner: String,
    #[arg(long)]
    name: String,
    /// Extracted uploads/ directory from the CE project export.
    #[arg(long)]
    source: PathBuf,
    /// Optional scoped NDJSON with the original upload IDs and owners.
    #[arg(long, requires_all = ["source_project", "users"])]
    metadata: Option<PathBuf>,
    /// Private frozen capture root for uploads prepared by prepare_migration_files.py.
    #[arg(long, requires = "metadata")]
    upload_metadata_root: Option<PathBuf>,
    #[arg(long, requires = "metadata")]
    source_project: Option<i64>,
    /// TSV mapping source numeric user IDs to GitCrab usernames.
    #[arg(long, requires = "metadata")]
    users: Option<PathBuf>,
}
fn entries(dir: &File) -> Result<Vec<String>> {
    let mut names = Vec::new();
    for entry in Dir::read_from(dir)? {
        let entry = entry?;
        let name = entry.file_name().to_str()?;
        if name != "." && name != ".." {
            names.push(name.to_owned())
        }
    }
    names.sort();
    Ok(names)
}
fn child(parent: &File, name: impl AsRef<std::ffi::OsStr>, kind: OFlags) -> Result<File> {
    Ok(File::from(openat(
        parent,
        name.as_ref(),
        OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK | kind,
        Mode::empty(),
    )?))
}

/// A receipt proves which snapshot was imported. Re-read the stored chunks
/// before reporting a match, even when the cached checksum is unchanged.
async fn verify_stored(
    db: &mut sqlx::PgConnection,
    project: Uuid,
    id: i64,
    secret: &str,
    name: &str,
    size: u64,
    digest: &[u8],
) -> Result<()> {
    let header: Vec<u8> = sqlx::query_scalar(
        "SELECT file_header FROM project_uploads
         WHERE id=$1 AND project_id=$2 AND secret=$3 AND filename=$4 AND size=$5 AND sha256=$6
         FOR SHARE",
    )
    .bind(id)
    .bind(project)
    .bind(secret)
    .bind(name)
    .bind(size as i64)
    .bind(digest)
    .fetch_optional(&mut *db)
    .await?
    .context("stored upload metadata differs from the export")?;
    let mut rows = sqlx::query_as::<_, (i32, Vec<u8>)>(
        "SELECT chunk_no,contents FROM project_upload_chunks
         WHERE upload_id=$1 ORDER BY chunk_no FOR SHARE",
    )
    .bind(id)
    .fetch(db);
    let mut hash = Sha256::new();
    let mut prefix = Vec::with_capacity(16);
    let mut bytes = 0;
    let mut next = 0;
    while let Some((number, chunk)) = rows.try_next().await? {
        bytes += chunk.len() as u64;
        ensure!(
            bytes <= size && number == next,
            "stored upload chunk sequence differs from the export"
        );
        next += 1;
        prefix.extend_from_slice(&chunk[..chunk.len().min(16 - prefix.len())]);
        hash.update(chunk);
    }
    ensure!(
        bytes == size && prefix == header && hash.finalize().as_slice() == digest,
        "stored upload bytes differ from the export"
    );
    Ok(())
}

pub(crate) fn check_metadata(source: i64, path: &Path, root: Option<&Path>) -> Result<()> {
    metadata::read(source, path, root).map(|_| ())
}

pub(crate) async fn run(db: &PgPool, opts: Options) -> Result<()> {
    let metadata = if let Some(path) = opts.metadata {
        Some(metadata::read(
            opts.source_project
                .context("missing source upload project")?,
            &path,
            opts.upload_metadata_root.as_deref(),
        )?)
    } else {
        None
    };
    let root = File::options()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(opts.source)?;
    let mut tx = db.begin().await?;
    let project: Uuid = sqlx::query_scalar(
        "SELECT id FROM forge_projects WHERE ready AND owner=$1 AND name=$2 FOR UPDATE",
    )
    .bind(opts.owner)
    .bind(opts.name)
    .fetch_optional(&mut *tx)
    .await?
    .context("Ready target project not found")?;
    let mut imported = 0;
    let mut matched = 0;
    let mut deleted = 0;
    let mut buffer = vec![0; 256 * 1024];
    let mut verified = BTreeSet::new();
    if let Some(catalog) = &metadata {
        sqlx::query("LOCK TABLE project_uploads IN SHARE ROW EXCLUSIVE MODE")
            .execute(&mut *tx)
            .await?;
        catalog.reserve(&mut tx).await?;
    }
    for directory in entries(&root)? {
        let dir = child(&root, &directory, OFlags::DIRECTORY)?;
        let names = entries(&dir)?;
        let secret = match &metadata {
            Some(catalog) => catalog.location(directory, &names)?,
            None => directory,
        };
        ensure!(prepared::valid(&secret), "Invalid upload directory");
        for name in names {
            ensure!(
                name.len() <= 255 && !name.chars().any(|c| c.is_control() || c == '\\'),
                "Invalid upload filename"
            );
            let mut file = child(&dir, &name, OFlags::empty())?;
            let meta = file.metadata()?;
            ensure!(
                meta.is_file() && meta.len() <= LIMIT as u64,
                "Expected a regular upload of at most 100 MiB"
            );
            if metadata.is_some() {
                verified.insert((secret.clone(), name.clone()));
            }
            let previous:Option<(Vec<u8>,Option<i64>)>=sqlx::query_as("SELECT sha256,upload_id FROM gitlab_upload_imports WHERE project_id=$1 AND secret=$2 AND filename=$3")
                .bind(project).bind(&secret).bind(&name).fetch_optional(&mut *tx).await?;
            if let Some((expected, id)) = previous {
                let mut hash = Sha256::new();
                let count = std::io::copy(&mut file.take((LIMIT + 1) as u64), &mut hash)?;
                ensure!(
                    count <= LIMIT as u64 && hash.finalize().as_slice() == expected,
                    "Previously imported attachment differs from export"
                );
                if let Some(id) = id {
                    verify_stored(&mut tx, project, id, &secret, &name, count, &expected).await?;
                    matched += 1
                } else {
                    deleted += 1
                }
                continue;
            }
            let mut writer = Writer::new(&mut tx, project, &secret, &name, None).await?;
            let id = writer.id;
            loop {
                let n = file.read(&mut buffer)?;
                if n == 0 {
                    break;
                }
                ensure!(writer.fits(n), "Upload exceeds 100 MiB");
                writer.write(&mut tx, &buffer[..n]).await?;
            }
            writer.finish(&mut tx).await?;
            sqlx::query("INSERT INTO gitlab_upload_imports(project_id,secret,filename,sha256,upload_id) SELECT project_id,secret,filename,sha256,id FROM project_uploads WHERE id=$1")
                .bind(id).execute(&mut *tx).await?;
            imported += 1;
        }
    }
    if let Some(metadata) = metadata {
        metadata::apply(
            &mut tx,
            project,
            metadata.rows,
            &opts.users.context("missing upload user mapping")?,
            &verified,
        )
        .await?;
    }
    tx.commit().await?;
    println!(
        "{}",
        serde_json::json!({"imported":imported,"matched":matched,"locally_deleted":deleted})
    );
    Ok(())
}
