use anyhow::{Context, Result, bail, ensure};
use percent_encoding::percent_decode_str;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::{PgPool, Postgres, pool::PoolConnection};
use std::{
    collections::BTreeSet,
    ffi::OsString,
    fs,
    io::{self, Read},
    os::unix::{ffi::OsStrExt, fs::DirBuilderExt},
    path::Path,
};
use tokio::process::Command;
use url::Url;
use uuid::Uuid;

// Shared by CLI tools and the HTTP process. An offline backup or restore needs exclusive access.
pub(crate) const MAINTENANCE_KEY: i64 = 0x466f726765;
pub async fn lease(db: &PgPool, exclusive: bool) -> Result<PoolConnection<Postgres>> {
    let mut conn = db.acquire().await?;
    let query = if exclusive {
        "SELECT pg_try_advisory_lock($1)"
    } else {
        "SELECT pg_try_advisory_lock_shared($1)"
    };
    let acquired: bool = sqlx::query_scalar(query)
        .bind(MAINTENANCE_KEY)
        .fetch_one(&mut *conn)
        .await?;
    ensure!(
        acquired,
        "database is busy; stop the serving process before an offline operation"
    );
    conn.close_on_drop();
    Ok(conn)
}

/// Serving requires a live connection holding the shared database maintenance lock.
pub async fn monitor_lease(
    conn: &mut PoolConnection<Postgres>,
    heartbeat: &crate::health::workers::Heartbeat,
) -> Result<()> {
    let mut interval = tokio::time::interval(std::time::Duration::from_secs(5));
    interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        interval.tick().await;
        tokio::time::timeout(
            std::time::Duration::from_secs(3),
            sqlx::query("SELECT 1").execute(&mut **conn),
        )
        .await
        .context("database maintenance connection timed out")?
        .context("database maintenance connection lost")?;
        heartbeat.record(true);
    }
}

pub fn lock_storage(root: &Path) -> Result<fs::File> {
    let dir = fs::File::open(root).context("open repository directory")?;
    dir.try_lock().context("repository directory is in use")?;
    Ok(dir)
}

#[derive(Serialize, Deserialize)]
struct Snapshot {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    ssh_host_key_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    ci_key_sha256: Option<String>,
    version: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    database_schema: Option<i64>,
    database_sha256: String,
    repositories: Vec<RepositoryCopy>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pending_reviews: Vec<RepositoryCopy>,
}
#[derive(Serialize, Deserialize)]
struct RepositoryCopy {
    id: Uuid,
    sha256: String,
}

fn digest_file(path: &Path) -> Result<[u8; 32]> {
    ensure!(
        fs::symlink_metadata(path)?.is_file(),
        "expected a regular file"
    );
    let mut file = fs::File::open(path)?;
    let mut hash = Sha256::new();
    io::copy(&mut file, &mut hash)?;
    Ok(hash.finalize().into())
}
fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|v| format!("{v:02x}")).collect()
}

// Hash names and object types as well as contents so renaming a ref changes the digest.
fn check_tree(src: &Path, dest: Option<&Path>) -> Result<[u8; 32]> {
    ensure!(
        fs::symlink_metadata(src)?.is_dir(),
        "expected a repository directory"
    );
    if let Some(dest) = dest {
        create_private_dir(dest)?;
    }
    let mut entries = fs::read_dir(src)?.collect::<io::Result<Vec<_>>>()?;
    entries.sort_by_key(|entry| entry.file_name());
    let mut tree = Sha256::new();
    for entry in entries {
        let name = entry.file_name();
        let target = dest.map(|dir| dir.join(&name));
        let ty = entry.file_type()?;
        let (kind, digest) = if ty.is_dir() {
            (b'd', check_tree(&entry.path(), target.as_deref())?)
        } else if ty.is_file() {
            let file = entry.path();
            if let Some(target) = &target {
                fs::copy(&file, target)?;
            }
            (b'f', digest_file(target.as_ref().unwrap_or(&file))?)
        } else {
            bail!("unsupported filesystem entry in repository snapshot")
        };
        tree.update([kind]);
        tree.update((name.as_bytes().len() as u64).to_be_bytes());
        tree.update(name.as_bytes());
        tree.update(digest);
    }
    Ok(tree.finalize().into())
}

/// Hash all durable files, including unregistered bytes. Hooks are regenerated
/// from the running executable and empty staging directories carry no data.
pub(crate) fn storage_watermark(root: &Path) -> Result<String> {
    let mut entries = fs::read_dir(root)?.collect::<io::Result<Vec<_>>>()?;
    entries.sort_by_key(|entry| entry.file_name());
    let mut tree = Sha256::new();
    for entry in entries {
        let path = entry.path();
        let kind = entry.file_type()?;
        let (tag, digest) = if kind.is_dir() {
            if path == crate::protection::hook_path(root) {
                continue;
            }
            if path.extension().is_some_and(|v| v == "git") {
                // A receive-pack child can outlive its HTTP or SSH process.
                fs::File::open(&path)?.lock()?;
                ensure!(path.join("HEAD").is_file(), "incomplete repository");
            } else if fs::read_dir(&path)?.next().is_none() {
                continue;
            }
            (b'd', check_tree(&path, None)?)
        } else {
            (b'f', digest_file(&path)?)
        };
        let name = entry.file_name();
        tree.update([tag]);
        tree.update((name.as_bytes().len() as u64).to_be_bytes());
        tree.update(name.as_bytes());
        tree.update(digest);
    }
    Ok(hex(&tree.finalize()))
}

// libpq parses a URI passed to --dbname. Keep the password out of the child argument list.
fn postgres_tool(name: &str, dsn: &str) -> Result<Command> {
    let mut url = Url::parse(dsn).context("invalid PostgreSQL URL")?;
    let mut command = Command::new(name);
    let mut password = url
        .password()
        .map(|value| {
            percent_decode_str(value)
                .decode_utf8()
                .map(|s| s.into_owned())
        })
        .transpose()?;
    url.set_password(None)
        .map_err(|_| anyhow::anyhow!("invalid PostgreSQL URL authority"))?;
    if url.query_pairs().any(|(k, _)| k == "password") {
        let mut clean = Vec::new();
        for (key, value) in url.query_pairs() {
            if key == "password" {
                password = Some(value.into_owned());
            } else {
                clean.push((key.into_owned(), value.into_owned()));
            }
        }
        url.set_query(None);
        url.query_pairs_mut().extend_pairs(clean);
    }
    if let Some(password) = password {
        command.env("PGPASSWORD", password);
    }
    command
        .args(["--no-password", "--dbname", url.as_str()])
        .kill_on_drop(true);
    Ok(command)
}

fn separate_paths(source: &Path, target: &Path) -> Result<()> {
    let parent = target
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    ensure!(
        !parent.canonicalize()?.starts_with(source.canonicalize()?),
        "destination must be outside the source directory"
    );
    Ok(())
}

fn create_private_dir(path: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .mode(0o700)
        .create(path)
        .context("destination must be a new directory with an existing parent")
}

fn copy_secret(
    root: &Path,
    name: &str,
    destination: &Path,
    filename: &str,
) -> Result<Option<String>> {
    use std::os::unix::fs::PermissionsExt;
    let path = root.join(name);
    if !maybe_present(&path)? {
        return Ok(None);
    }
    ensure!(
        fs::symlink_metadata(&path)?.is_file(),
        "expected a regular {filename}"
    );
    let copied = destination.join(filename);
    fs::copy(path, &copied)?;
    fs::set_permissions(&copied, fs::Permissions::from_mode(0o600))?;
    Ok(Some(hex(&digest_file(&copied)?)))
}

pub async fn backup(db: &PgPool, dsn: &str, repos: &Path, destination: &Path) -> Result<()> {
    separate_paths(repos, destination)?;
    let _lock = lock_storage(repos)?;
    let mut registered: Vec<(Uuid, bool)> =
        sqlx::query_as("SELECT storage_id,ready FROM public.projects ORDER BY storage_id")
            .fetch_all(db)
            .await?;
    let (current, legacy): (bool, bool) = sqlx::query_as(
        "SELECT to_regclass('public.snippets') IS NOT NULL,
                to_regclass('public.personal_snippets') IS NOT NULL",
    )
    .fetch_one(db)
    .await?;
    let inventory = match (current, legacy) {
        (true, _) => Some("SELECT repo_id,true FROM snippets"),
        (false, true) => Some("SELECT repo_id,true FROM personal_snippets"),
        (false, false) => None,
    };
    if let Some(inventory) = inventory {
        let snippets: Vec<(Uuid, bool)> = sqlx::query_as(inventory).fetch_all(db).await?;
        registered.extend(snippets);
        registered.sort_unstable_by_key(|(id, _)| *id);
    }
    create_private_dir(destination)?;
    let archives = destination.join("repositories");
    create_private_dir(&archives)?;
    let mut records = Vec::new();
    for (id, ready) in registered {
        let name = format!("{id}.git");
        let mut source = repos.join(&name);
        if !ready && !source.try_exists()? {
            source = crate::v4::forks::prepared(repos, id);
            if !source.try_exists()? {
                continue;
            }
        }
        ensure!(
            source.join("HEAD").is_file(),
            "storage is missing repository {id}"
        );
        // A Git child can finish just after its HTTP/SSH parent stops.
        let repository = fs::File::open(&source)?;
        repository
            .lock()
            .context("wait for repository writes before copying")?;
        let hash = check_tree(&source, Some(&archives.join(name)))?;
        records.push(RepositoryCopy {
            id,
            sha256: hex(&hash),
        });
    }
    let pending: Vec<Uuid> = sqlx::query_scalar(
        "SELECT review_id FROM review_sources WHERE initial_sha IS NOT NULL ORDER BY review_id",
    )
    .fetch_all(db)
    .await?;
    let mut pending_reviews = Vec::new();
    if !pending.is_empty() {
        let dir = destination.join("pending-reviews");
        create_private_dir(&dir)?;
        for id in pending {
            let hash = check_tree(
                &crate::review_sources::pending(repos, id),
                Some(&dir.join(id.to_string())),
            )?;
            pending_reviews.push(RepositoryCopy {
                id,
                sha256: hex(&hash),
            });
        }
    }
    let dump = destination.join("database.dump");
    let status = postgres_tool("pg_dump", dsn)?
        .args([
            "--format=custom",
            "--no-owner",
            "--no-privileges",
            "--exclude-table-data=public.browser_sessions",
            "--exclude-table-data=public.account_password_resets",
            "--exclude-table-data=public.account_totp_challenges",
            "--file",
        ])
        .arg(&dump)
        .status()
        .await?;
    ensure!(status.success(), "pg_dump failed");
    let ssh_host_key_sha256 =
        copy_secret(repos, crate::ssh::HOST_KEY, destination, "ssh-host-key")?;
    let ci_key_sha256 = copy_secret(
        repos,
        crate::ci::secrets::KEY_FILE,
        destination,
        "ci-variable-key",
    )?;
    // Older databases can be backed up offline before their first migration.
    let has_key_table: bool =
        sqlx::query_scalar("SELECT to_regclass('public.ci_variable_key_state') IS NOT NULL")
            .fetch_one(db)
            .await?;
    if has_key_table {
        let expected: Option<String> = sqlx::query_scalar(
            "SELECT encode(fingerprint,'hex') FROM ci_variable_key_state WHERE singleton",
        )
        .fetch_optional(db)
        .await?;
        if let Some(expected) = expected {
            ensure!(
                ci_key_sha256.as_ref() == Some(&expected),
                "CI variable key missing or mismatched in backup"
            );
        }
    }
    let database_schema =
        sqlx::query_scalar("SELECT max(version) FROM _sqlx_migrations WHERE success")
            .fetch_one(db)
            .await?;
    let snapshot = Snapshot {
        database_schema,
        ssh_host_key_sha256,
        ci_key_sha256,
        version: if pending_reviews.is_empty() { 1 } else { 2 },
        pending_reviews,
        database_sha256: hex(&digest_file(&dump)?),
        repositories: records,
    };
    // Publish the marker last. Incomplete directories are never accepted for restore.
    let marker = destination.join("manifest.tmp");
    fs::write(&marker, serde_json::to_vec_pretty(&snapshot)?)?;
    fs::rename(marker, destination.join("manifest.json"))?;
    Ok(())
}

fn read_manifest(source: &Path) -> Result<Snapshot> {
    let path = source.join("manifest.json");
    let meta = fs::symlink_metadata(&path).context("backup completion manifest is missing")?;
    ensure!(
        meta.is_file() && meta.len() <= 16 * 1024 * 1024,
        "invalid backup completion manifest"
    );
    let marker = fs::File::open(path)?;
    let snapshot: Snapshot = serde_json::from_reader(marker.take(16 * 1024 * 1024))?;
    ensure!(
        (snapshot.version == 1 && snapshot.pending_reviews.is_empty())
            || (snapshot.version == 2 && !snapshot.pending_reviews.is_empty()),
        "unsupported snapshot version"
    );
    ensure!(
        snapshot.database_schema.is_none_or(|n| n > 0),
        "invalid snapshot database schema"
    );
    Ok(snapshot)
}

fn check_entries(dir: &Path, names: impl Iterator<Item = String>) -> Result<()> {
    let mut expected = BTreeSet::new();
    for name in names {
        ensure!(
            expected.insert(OsString::from(name)),
            "duplicate snapshot manifest entry"
        );
    }
    ensure!(
        fs::symlink_metadata(dir)?.is_dir(),
        "expected a snapshot directory"
    );
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        ensure!(
            expected.remove(&entry.file_name()),
            "unlisted entry in {}",
            dir.display()
        );
    }
    ensure!(
        expected.is_empty(),
        "entries are missing from {}",
        dir.display()
    );
    Ok(())
}

fn maybe_present(path: &Path) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(err) => Err(err),
    }
}

fn verify_contents(source: &Path, snapshot: &Snapshot, dest: Option<&Path>) -> Result<()> {
    let dump = source.join("database.dump");
    ensure!(
        snapshot.database_sha256 == hex(&digest_file(&dump)?),
        "database dump checksum mismatch"
    );
    let repositories = source.join("repositories");
    check_entries(
        &repositories,
        snapshot
            .repositories
            .iter()
            .map(|r| format!("{}.git", r.id)),
    )?;
    let pending = source.join("pending-reviews");
    if !snapshot.pending_reviews.is_empty() || maybe_present(&pending)? {
        check_entries(
            &pending,
            snapshot.pending_reviews.iter().map(|r| r.id.to_string()),
        )?;
    }
    if let Some(root) = dest
        && !snapshot.pending_reviews.is_empty()
    {
        create_private_dir(&root.join(crate::v4::forks::STAGING))?;
    }
    for entry in &snapshot.pending_reviews {
        let directory = dest.map(|r| crate::review_sources::pending(r, entry.id));
        let digest = check_tree(&pending.join(entry.id.to_string()), directory.as_deref())?;
        ensure!(
            hex(&digest) == entry.sha256,
            "pending review checksum mismatch for {}",
            entry.id
        );
    }
    for (name, filename, expected) in [
        (
            crate::ssh::HOST_KEY,
            "ssh-host-key",
            snapshot.ssh_host_key_sha256.as_ref(),
        ),
        (
            crate::ci::secrets::KEY_FILE,
            "ci-variable-key",
            snapshot.ci_key_sha256.as_ref(),
        ),
    ] {
        let path = source.join(filename);
        if let Some(expected) = expected {
            ensure!(
                fs::symlink_metadata(&path)?.is_file(),
                "expected a regular {filename}"
            );
            let copy = dest.map(|root| root.join(name));
            if let Some(copy) = &copy {
                use std::os::unix::fs::PermissionsExt;
                fs::copy(&path, copy)?;
                fs::set_permissions(copy, fs::Permissions::from_mode(0o600))?;
            }
            ensure!(
                hex(&digest_file(copy.as_ref().unwrap_or(&path))?) == *expected,
                "{filename} checksum mismatch"
            );
        } else {
            ensure!(!maybe_present(&path)?, "unlisted {filename} in snapshot");
        }
    }
    for entry in &snapshot.repositories {
        let name = format!("{}.git", entry.id);
        let target = dest.map(|r| r.join(&name));
        let digest = check_tree(&repositories.join(&name), target.as_deref())?;
        ensure!(
            entry.sha256 == hex(&digest),
            "checksum mismatch in repository {}",
            entry.id
        );
    }
    Ok(())
}

async fn verify_dump(source: &Path) -> Result<()> {
    // Rendering the custom archive to /dev/null decompresses the data sections
    // without connecting to PostgreSQL or executing any SQL.
    let status = Command::new("pg_restore")
        .arg("--file=/dev/null")
        .arg(source.join("database.dump").canonicalize()?)
        .kill_on_drop(true)
        .status()
        .await?;
    ensure!(status.success(), "cannot read PostgreSQL archive");
    Ok(())
}

pub async fn verify(source: &Path, git_fsck: bool) -> Result<()> {
    let snapshot = read_manifest(source)?;
    verify_contents(source, &snapshot, None)?;
    verify_dump(source).await?;
    if git_fsck {
        for path in snapshot
            .repositories
            .iter()
            .map(|r| source.join("repositories").join(format!("{}.git", r.id)))
            .flat_map(|repo| {
                let wiki = repo.join("forge-wiki.git");
                std::iter::once(repo).chain(wiki.is_dir().then_some(wiki))
            })
            .chain(
                snapshot
                    .pending_reviews
                    .iter()
                    .map(|r| source.join("pending-reviews").join(r.id.to_string())),
            )
        {
            let status = crate::projects::git()
                .arg("--git-dir")
                .arg(&path)
                .args(["fsck", "--full", "--no-dangling"])
                .stdout(std::process::Stdio::null())
                .status()
                .await?;
            ensure!(
                status.success(),
                "Git integrity check failed for {}",
                path.display()
            );
        }
    }
    println!(
        "{}",
        serde_json::json!({"version":snapshot.version,"database_schema":snapshot.database_schema,
        "repositories":snapshot.repositories.len(),"pending_reviews":snapshot.pending_reviews.len(),
        "ssh_host_key":snapshot.ssh_host_key_sha256.is_some(),"ci_variable_key":snapshot.ci_key_sha256.is_some(),"git_fsck":git_fsck})
    );
    Ok(())
}

async fn require_empty(db: &PgPool) -> Result<()> {
    let used:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','p','S','v','m','f'))")
        .fetch_one(db).await?;
    ensure!(!used, "restore requires an empty database");
    Ok(())
}

fn verify_published(root: &Path, snapshot: &Snapshot) -> Result<()> {
    let names = snapshot
        .repositories
        .iter()
        .map(|repo| format!("{}.git", repo.id))
        .chain(
            snapshot
                .ssh_host_key_sha256
                .as_ref()
                .map(|_| crate::ssh::HOST_KEY.to_owned()),
        )
        .chain(
            snapshot
                .ci_key_sha256
                .as_ref()
                .map(|_| crate::ci::secrets::KEY_FILE.to_owned()),
        )
        .chain(
            (!snapshot.pending_reviews.is_empty()).then(|| crate::v4::forks::STAGING.to_owned()),
        );
    check_entries(root, names)?;
    if let Some(hash) = &snapshot.ci_key_sha256 {
        ensure!(
            hex(&digest_file(&root.join(crate::ci::secrets::KEY_FILE))?) == *hash,
            "published CI variable key differs from snapshot"
        );
    }
    if let Some(hash) = &snapshot.ssh_host_key_sha256 {
        ensure!(
            hex(&digest_file(&root.join(crate::ssh::HOST_KEY))?) == *hash,
            "published SSH host key differs from snapshot"
        );
    }
    for repo in &snapshot.repositories {
        let digest = check_tree(&root.join(format!("{}.git", repo.id)), None)?;
        ensure!(
            hex(&digest) == repo.sha256,
            "published repository {} differs from snapshot",
            repo.id
        );
    }
    if !snapshot.pending_reviews.is_empty() {
        check_entries(
            &root.join(crate::v4::forks::STAGING),
            snapshot
                .pending_reviews
                .iter()
                .map(|r| format!("pending-review-{}", r.id)),
        )?;
        for review in &snapshot.pending_reviews {
            let digest = check_tree(&crate::review_sources::pending(root, review.id), None)?;
            ensure!(
                hex(&digest) == review.sha256,
                "published pending review {} differs from snapshot",
                review.id
            );
        }
    }
    Ok(())
}

pub async fn restore(
    db: &PgPool,
    dsn: &str,
    source: &Path,
    repos: &Path,
    resume: bool,
) -> Result<()> {
    require_empty(db).await?;
    separate_paths(source, repos)?;
    let snapshot = read_manifest(source)?;
    if let Some(schema) = snapshot.database_schema {
        let latest = gitcrab_schema::migrator()
            .iter()
            .map(|migration| migration.version)
            .max()
            .unwrap_or(0);
        ensure!(
            schema <= latest,
            "snapshot database schema {schema} needs a newer GitCrab server"
        );
    }
    let guard = if resume {
        ensure!(
            fs::symlink_metadata(repos)?.is_dir(),
            "expected an existing restore directory"
        );
        let lock = lock_storage(repos)?;
        // The previous client may have finished SQL while this caller was opening the tree.
        require_empty(db).await?;
        verify_contents(source, &snapshot, None)?;
        verify_published(repos, &snapshot)?;
        verify_dump(source).await?;
        lock
    } else {
        ensure!(
            !maybe_present(repos)?,
            "destination repository directory already exists"
        );
        let parent = repos
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        use std::os::unix::fs::PermissionsExt;
        let staging = tempfile::Builder::new()
            .permissions(fs::Permissions::from_mode(0o700))
            .prefix(".forge-restore-")
            .tempdir_in(parent)?;
        let guard = lock_storage(staging.path())?;
        verify_contents(source, &snapshot, Some(staging.path()))?;
        verify_dump(source).await?;
        publish_restore(staging.path(), repos)?;
        let _ = staging.keep();
        guard
    };
    let dump = source.join("database.dump");
    // Files are complete before the single database transaction makes metadata visible.
    let mut command = postgres_tool("pg_restore", dsn)?;
    // Keep the storage lock through the database transaction even if the supervisor
    // exits. A fresh restore may only reuse this tree after the old child exits.
    // SAFETY: fcntl(F_SETFD) is async-signal-safe. The closure owns the file until exec.
    unsafe {
        command.pre_exec(move || {
            rustix::io::fcntl_setfd(&guard, rustix::io::FdFlags::empty()).map_err(Into::into)
        });
    }
    let status = command
        .args([
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "--",
        ])
        .arg(dump)
        .status()
        .await?;
    ensure!(status.success(), "pg_restore failed");
    // pg_dump omits planner statistics. The first project lookup after a restore
    // can otherwise spend seconds planning and compiling the access checks.
    sqlx::query("ANALYZE")
        .execute(db)
        .await
        .context("database restored, but collecting PostgreSQL planner statistics failed")?;
    Ok(())
}

#[cfg(target_os = "linux")]
fn publish_restore(source: &Path, destination: &Path) -> Result<()> {
    use rustix::fs::{CWD, RenameFlags, renameat_with};
    renameat_with(CWD, source, CWD, destination, RenameFlags::NOREPLACE)
        .context("publish restored repositories")?;
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn publish_restore(source: &Path, destination: &Path) -> Result<()> {
    create_private_dir(destination)?;
    fs::rename(source, destination).context("publish restored repositories")?;
    Ok(())
}
