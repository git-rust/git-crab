pub(crate) mod bundle;
mod identity;

use crate::{access::valid_name, projects::git, protection::import::Policy};
use anyhow::{Context, Result, bail, ensure};
use data_encoding::HEXLOWER;
use identity::Identity;
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::PgPool;
use std::{
    ffi::OsStr,
    fs,
    io::ErrorKind,
    path::{Component, Path, PathBuf},
    process::Stdio,
};
use tokio::process::Command;
use uuid::Uuid;

#[derive(clap::Args)]
pub struct RepositoryOptions {
    #[arg(long)]
    owner: String,
    #[arg(long)]
    name: String,
    #[arg(long, required_unless_present = "verify_target")]
    source: Option<PathBuf>,
    /// Branch to check out when the source bundle has an ambiguous or missing HEAD.
    #[arg(long)]
    default_branch: Option<String>,
    #[command(flatten)]
    protection: crate::protection::import::Options,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    /// Check Git and supplied protection rules in temporary storage and print the import plan.
    #[arg(long)]
    dry_run: bool,
    /// Verify the published repository against a SHA-256 from the import plan.
    #[arg(
        long,
        requires = "expect_snapshot",
        conflicts_with_all = ["source", "default_branch", "dry_run"]
    )]
    verify_target: bool,
    /// Require the Git and protection-rules SHA-256 reported by --dry-run.
    #[arg(long, value_parser = parse_snapshot)]
    expect_snapshot: Option<[u8; 32]>,
    /// Source GitLab instance identifier for an offline import that preserves the project ID.
    #[arg(long, requires = "preserve_source_project_id")]
    preserve_source_instance: Option<String>,
    /// Reserve this source GitLab project ID as the target API ID during the initial import.
    #[arg(long, requires = "preserve_source_instance", value_parser = clap::value_parser!(i64).range(1..i64::MAX))]
    preserve_source_project_id: Option<i64>,
}

impl RepositoryOptions {
    pub fn read_only(&self) -> bool {
        self.dry_run || self.verify_target
    }

    pub fn preserves_id(&self) -> bool {
        self.preserve_source_project_id.is_some() && !self.read_only()
    }
}

/// A personal namespace grants its owner access automatically. Serialize
/// the decision with account restrictions at reservation and publication.
async fn check_owner(db: &mut sqlx::PgConnection, owner: &str) -> Result<()> {
    crate::import_accounts::lock(db).await?;
    let personal: Option<String> =
        sqlx::query_scalar("SELECT personal_owner FROM namespaces WHERE full_path=$1 AND kind IN ('user','group') FOR SHARE")
            .bind(owner)
            .fetch_optional(&mut *db)
            .await?
            .context("unknown owner")?;
    if let Some(personal) = personal {
        ensure!(
            !crate::import_accounts::grants_forbidden(db, &personal).await?,
            "restricted account cannot own an imported project"
        );
    }
    Ok(())
}

fn parse_snapshot(input: &str) -> std::result::Result<[u8; 32], &'static str> {
    HEXLOWER
        .decode(input.as_bytes())
        .ok()
        .and_then(|bytes| bytes.try_into().ok())
        .ok_or("expected a lowercase 64-digit SHA-256 digest")
}

struct Snapshot {
    digest: Vec<u8>,
    branch: String,
    references: usize,
}

impl Snapshot {
    fn report(
        &self,
        action: &str,
        owner: &str,
        name: &str,
        digest: &[u8],
        identity: Option<&Identity>,
    ) {
        let mut report = json!({
            "action": action,
            "project": format!("{owner}/{name}"),
            "default_branch": self.branch,
            "refs": self.references,
            "snapshot_sha256": HEXLOWER.encode(digest),
        });
        if let Some(identity) = identity {
            report["source_instance"] = json!(identity.instance);
            report["project_id"] = json!(identity.id);
        }
        println!("{report}");
    }
}

fn at(repo: &Path) -> Command {
    let mut command = git();
    command
        .env("GIT_NO_REPLACE_OBJECTS", "1")
        .arg("--git-dir")
        .arg(repo)
        .stdin(Stdio::null());
    command
}

async fn checked(command: &mut Command, action: &str) -> Result<Vec<u8>> {
    let output = command
        .output()
        .await
        .with_context(|| format!("run git to {action}"))?;
    ensure!(
        output.status.success(),
        "could not {action}: {}",
        String::from_utf8_lossy(&output.stderr).trim()
    );
    Ok(output.stdout)
}

async fn verify_published(storage: &Path, id: Uuid) -> Result<()> {
    let repository = storage.join(format!("{id}.git"));
    let kind = checked(
        at(&repository).args(["rev-parse", "--is-bare-repository"]),
        "verify the published import",
    )
    .await?;
    ensure!(
        kind == b"true\n",
        "published import must be a bare repository"
    );
    Ok(())
}

async fn validate_repository(repo: &Path) -> Result<()> {
    let flags = checked(
        at(repo).args([
            "rev-parse",
            "--is-bare-repository",
            "--is-shallow-repository",
            "--show-object-format",
        ]),
        "inspect repository format",
    )
    .await?;
    ensure!(
        flags == b"true\nfalse\nsha1\n",
        "expected a full, SHA-1 bare repository"
    );
    Ok(())
}

async fn snapshot(repo: &Path) -> Result<Snapshot> {
    let head = checked(
        at(repo).args(["symbolic-ref", "HEAD"]),
        "read the default branch (symbolic HEAD required)",
    )
    .await?;
    let reference = std::str::from_utf8(&head)?
        .strip_suffix('\n')
        .context("invalid symbolic HEAD")?;
    let branch = reference
        .strip_prefix("refs/heads/")
        .context("HEAD must name a branch")?
        .to_owned();
    checked(
        git().args(["check-ref-format", reference]),
        "validate the default branch",
    )
    .await?;
    let list = checked(
        at(repo).args([
            "for-each-ref",
            "--sort=refname",
            "--format=%(refname)%00%(objectname)",
            "refs/heads/",
            "refs/tags/",
        ]),
        "read branch and tag IDs",
    )
    .await?;
    let mut branches = false;
    let mut has_head = false;
    let mut references = 0;
    for line in list.split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
        let name = line.split(|b| *b == 0).next().context("missing ref name")?;
        branches |= name.starts_with(b"refs/heads/");
        has_head |= name == reference.as_bytes();
        references += 1;
    }
    ensure!(
        !branches || has_head,
        "HEAD points to a missing branch in a nonempty branch list"
    );
    let mut digest = Sha256::new();
    digest.update(&head);
    digest.update([0]);
    digest.update(&list);
    Ok(Snapshot {
        digest: digest.finalize().to_vec(),
        branch,
        references,
    })
}

// Resolve an existing prefix without creating directories in the source or the target.
fn storage_path(requested: &Path) -> Result<PathBuf> {
    let absolute = std::path::absolute(requested)?;
    for ancestor in absolute.ancestors() {
        match fs::canonicalize(ancestor) {
            Ok(directory) => {
                let suffix = absolute.strip_prefix(ancestor)?;
                ensure!(
                    directory.is_dir()
                        && suffix
                            .components()
                            .all(|component| matches!(component, Component::Normal(_))),
                    "invalid repository storage directory"
                );
                return Ok(directory.join(suffix));
            }
            Err(error) if error.kind() == ErrorKind::NotFound && !ancestor.is_symlink() => {}
            Err(error) => return Err(error).context("resolve repository storage"),
        }
    }
    bail!("cannot resolve repository storage directory");
}

async fn verify_staging(
    destination: &Path,
    expected: &Snapshot,
    policy: Option<&Policy>,
) -> Result<()> {
    if let Some(policy) = policy {
        policy.verify(destination)?;
    }
    ensure!(
        snapshot(destination).await?.digest == expected.digest,
        "existing staging result does not match the reserved import"
    );
    verify_objects(destination, "verify a resumed import").await
}

const SELECT_PROJECT: &str = "SELECT id,api_id,ready,import_digest,default_branch FROM forge_projects WHERE owner=$1 AND name=$2";

#[derive(sqlx::FromRow)]
struct Project {
    id: Uuid,
    api_id: i64,
    ready: bool,
    import_digest: Option<Vec<u8>>,
    default_branch: String,
}
impl Project {
    fn matches(&self, digest: &[u8]) -> Result<()> {
        ensure!(
            self.import_digest.as_deref() == Some(digest),
            "project name is already reserved for a different repository"
        );
        Ok(())
    }
}

async fn find_project(db: &PgPool, owner: &str, name: &str) -> Result<Option<Project>> {
    Ok(sqlx::query_as(SELECT_PROJECT)
        .bind(owner)
        .bind(name)
        .fetch_optional(db)
        .await?)
}

fn snapshot_digest(
    snapshot: &Snapshot,
    policy: Option<&Policy>,
    identity: Option<&Identity>,
) -> Result<Vec<u8>> {
    let digest = match policy {
        Some(policy) => policy.reservation(&snapshot.digest)?,
        None => snapshot.digest.clone(),
    };
    Ok(match identity {
        Some(identity) => identity.digest(&digest),
        None => digest,
    })
}

pub(crate) async fn verify_objects(repo: &Path, action: &str) -> Result<()> {
    // Git fsck also accepts objects provided by alternates.
    let alternates = repo.join("objects/info/alternates");
    match fs::symlink_metadata(&alternates) {
        Ok(metadata) if metadata.is_file() && metadata.len() == 0 => {
            fs::File::open(&alternates).context("open target objects/info/alternates")?;
        }
        Ok(_) => {
            bail!("import target requires an absent or empty regular objects/info/alternates file")
        }
        Err(error) if error.kind() == ErrorKind::NotFound => {}
        Err(error) => return Err(error).context("inspect target objects/info/alternates"),
    }
    checked(
        at(repo).args(["fsck", "--strict", "--no-reflogs", "--no-dangling"]),
        action,
    )
    .await?;
    Ok(())
}

async fn verify_target(
    db: &PgPool,
    storage: &Path,
    owner: &str,
    name: &str,
    pin: &[u8; 32],
    policy: Option<&Policy>,
    identity: Option<&Identity>,
) -> Result<()> {
    let project = find_project(db, owner, name)
        .await?
        .filter(|project| project.ready)
        .context("published target project not found")?;
    let repo = storage.join(format!("{}.git", project.id));
    let _guard =
        crate::backup::lock_storage(&repo).context("lock imported repository; check --repos")?;
    let current = find_project(db, owner, name)
        .await?
        .filter(|current| current.ready && current.id == project.id)
        .context("target project changed during verification")?;
    current
        .matches(pin)
        .context("published project has a different import snapshot")?;
    if let Some(identity) = identity {
        identity
            .check(&mut *db.acquire().await?, Some(&current))
            .await?;
    }
    validate_repository(&repo).await?;
    let actual = snapshot(&repo).await?;
    ensure!(
        current.default_branch == actual.branch,
        "database default branch differs from Git HEAD ({:?} vs {:?})",
        current.default_branch,
        actual.branch
    );
    let digest = snapshot_digest(&actual, policy, identity)?;
    ensure!(
        digest.as_slice() == pin.as_slice(),
        "target Git HEAD, refs or supplied protection differ from the expected snapshot"
    );
    if let Some(policy) = policy {
        policy
            .verify_for(
                &repo,
                Some(current.id),
                identity.map(|id| id.instance.as_str()),
            )
            .context("published import protection differs")?;
    }
    verify_objects(&repo, "verify the published Git objects").await?;
    actual.report("verified", owner, name, &digest, identity);
    Ok(())
}

async fn fetch_public(destination: &Path, source: &OsStr, branch: Option<&str>) -> Result<()> {
    let refs = match branch {
        Some(name) => vec![format!("+refs/heads/{name}:refs/heads/{name}")],
        None => vec![
            "+refs/heads/*:refs/heads/*".into(),
            "+refs/tags/*:refs/tags/*".into(),
        ],
    };
    fetch_specs(destination, source, &refs).await
}

pub(crate) async fn fetch_specs(destination: &Path, source: &OsStr, refs: &[String]) -> Result<()> {
    checked(
        at(destination)
            .args([
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.file.allow=always",
                "-c",
                "fetch.fsckObjects=true",
                "-c",
                "gc.auto=0",
                "fetch",
                "--atomic",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-recurse-submodules",
            ])
            .arg(source)
            .args(refs),
        "copy Git objects and public refs",
    )
    .await?;
    Ok(())
}

pub(crate) async fn copy_refs(
    source: &Path,
    destination: &Path,
    branch: &str,
    only: Option<&str>,
) -> Result<()> {
    checked(
        git()
            .args(["init", "--bare", "--template=", "--object-format=sha1"])
            .arg(format!("--initial-branch={branch}"))
            .arg(destination),
        "initialize import staging directory",
    )
    .await?;
    let source_url = url::Url::from_file_path(source)
        .map_err(|_| anyhow::anyhow!("invalid local source path"))?;
    fetch_public(destination, OsStr::new(source_url.as_str()), only).await?;
    verify_objects(destination, "verify the imported objects").await
}

pub async fn run(db: &PgPool, options: RepositoryOptions) -> Result<()> {
    execute(db, options).await.map(drop)
}

/// Check the source without writing to the target and return the digest that pins the import.
pub(crate) async fn preview(db: &PgPool, options: RepositoryOptions) -> Result<String> {
    ensure!(options.dry_run, "a preview requires --dry-run");
    Ok(HEXLOWER.encode(&execute(db, options).await?))
}

/// Returns the digest of the imported or checked snapshot.
async fn execute(db: &PgPool, options: RepositoryOptions) -> Result<Vec<u8>> {
    let RepositoryOptions {
        owner,
        name,
        source,
        default_branch,
        protection,
        repos,
        dry_run,
        verify_target: verify,
        expect_snapshot,
        preserve_source_instance,
        preserve_source_project_id,
    } = options;
    let identity = preserve_source_instance
        .zip(preserve_source_project_id)
        .map(|(instance, id)| Identity { instance, id });
    if let Some(identity) = &identity {
        crate::import_export::validate_source_instance(&identity.instance)?;
        ensure!(
            dry_run || expect_snapshot.is_some(),
            "preserving the source project ID requires --expect-snapshot from --dry-run"
        );
        ensure!(
            protection.source_project.is_none_or(|id| id == identity.id),
            "protection rules belong to a different source project ID"
        );
    }
    let identity = identity.as_ref();
    let (owner, name) = (owner.as_str(), name.as_str());
    ensure!(
        crate::namespaces::valid_path(owner) && valid_name(name),
        "invalid owner or project name"
    );
    if dry_run || verify {
        // A snapshot preview needs no account data. Check owner eligibility
        // under lock on every write, including reservation and publication.
        sqlx::query("SELECT 1 FROM namespaces WHERE full_path=$1 AND kind IN ('user','group')")
            .bind(owner)
            .fetch_optional(db)
            .await?
            .context("unknown owner")?;
    } else {
        let mut tx = db.begin().await?;
        check_owner(&mut tx, owner).await?;
        tx.commit().await?;
    }
    let policy = Policy::from_export(protection).await?;
    let policy = policy.as_ref();
    let storage = storage_path(&repos)?;
    if verify {
        let pin = expect_snapshot
            .as_ref()
            .context("verification requires the SHA-256 from the import plan")?;
        verify_target(db, &storage, owner, name, pin, policy, identity).await?;
        return Ok(pin.to_vec());
    }
    let original_source = source
        .context("import requires a source repository")?
        .canonicalize()
        .context("find source repository")?;
    let metadata = original_source.metadata()?;
    ensure!(
        !storage.starts_with(&original_source),
        "storage must be outside the source repository"
    );
    let preview = if dry_run {
        Some(crate::preview::workspace(&[&original_source, &storage])?)
    } else {
        None
    };
    let workspace = preview.as_ref().map_or(storage.as_path(), |dir| dir.path());
    let scratch = if metadata.is_file() {
        Some(bundle::unpack(&original_source, workspace, default_branch.as_deref()).await?)
    } else {
        ensure!(
            metadata.is_dir(),
            "expected a bare repository directory or a regular Git bundle"
        );
        ensure!(
            default_branch.is_none(),
            "--default-branch applies only to a Git bundle"
        );
        None
    };
    let source = scratch
        .as_ref()
        .map_or(original_source.as_path(), |dir| dir.path());
    validate_repository(source).await?;
    let expected = snapshot(source).await?;
    let check_pin = |digest: &[u8]| {
        ensure!(
            expect_snapshot
                .as_ref()
                .is_none_or(|pin| pin.as_slice() == digest),
            "Git refs, protection rules or source identity differ from the expected snapshot"
        );
        Ok(())
    };
    let digest = snapshot_digest(&expected, policy, identity)?;
    check_pin(&digest)?;
    let existing = find_project(db, owner, name).await?;
    if let Some(identity) = identity {
        identity
            .check(&mut *db.acquire().await?, existing.as_ref())
            .await?;
    }
    if let Some(project) = &existing {
        project.matches(&digest)?;
        if project.ready {
            verify_published(&storage, project.id).await?;
            if !dry_run {
                println!("Already imported {owner}/{name} (ID {})", project.api_id);
                return Ok(digest);
            }
        }
    }

    tokio::fs::create_dir_all(workspace).await?;
    let workspace = workspace.canonicalize()?;
    ensure!(
        !workspace.starts_with(&original_source),
        "storage must be outside the source repository"
    );
    let staging = tempfile::Builder::new()
        .prefix(".import-")
        .tempdir_in(&workspace)?;
    copy_refs(source, staging.path(), &expected.branch, None).await?;
    let staged = snapshot(staging.path()).await?;
    ensure!(
        staged.digest == expected.digest,
        "source refs changed during import; run the command again"
    );
    let digest = snapshot_digest(&staged, policy, identity)?;
    check_pin(&digest)?;

    if let Some(policy) = policy {
        policy.install(staging.path())?;
    }

    if dry_run {
        let action = match existing {
            None => "create",
            Some(project) if project.ready => "already_imported",
            Some(project) => {
                let destination = storage.join(format!("{}.git", project.id));
                if destination.try_exists()? {
                    verify_staging(&destination, &staged, policy).await?;
                }
                "resume"
            }
        };
        staged.report(action, owner, name, &digest, identity);
        return Ok(digest);
    }

    // Persist the reservation before publishing files. A retry can recover after the rename.
    if let Some(identity) = identity {
        identity
            .reserve(db, owner, name, &staged.branch, &digest)
            .await?;
    } else {
        let mut tx = db.begin().await?;
        check_owner(&mut tx, owner).await?;
        sqlx::query(
            "INSERT INTO projects (storage_id,owner,path,default_branch,import_digest,shared_runners_enabled)
                     VALUES ($1,$2,$3,$4,$5,(SELECT shared_runners_enabled FROM namespaces WHERE full_path=$2)) ON CONFLICT (owner,path) DO NOTHING",
        )
        .bind(Uuid::new_v4())
        .bind(owner)
        .bind(name)
        .bind(&staged.branch)
        .bind(&digest)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
    }
    let mut tx = db.begin().await?;
    check_owner(&mut tx, owner).await?;
    let project: Project = sqlx::query_as(&format!("{SELECT_PROJECT} FOR UPDATE"))
        .bind(owner)
        .bind(name)
        .fetch_one(&mut *tx)
        .await?;
    project.matches(&digest)?;
    if let Some(identity) = identity {
        identity.check(&mut tx, Some(&project)).await?;
    }
    if !project.ready {
        let destination = workspace.join(format!("{}.git", project.id));
        if destination.try_exists()? {
            verify_staging(&destination, &staged, policy).await?;
        } else {
            tokio::fs::rename(staging.path(), &destination).await?;
            std::fs::File::open(&workspace)?.sync_all()?;
        }
        sqlx::query("UPDATE forge_projects SET ready=true WHERE id=$1")
            .bind(project.id)
            .execute(&mut *tx)
            .await?;
    } else {
        verify_published(&workspace, project.id).await?;
    }
    tx.commit().await?;
    println!(
        "Imported {owner}/{name} (ID {}, {} refs, default branch {})",
        project.api_id, staged.references, staged.branch
    );
    Ok(digest)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn object_verification_rejects_alternates() -> Result<()> {
        let repo = tempfile::tempdir()?;
        checked(
            git()
                .args(["init", "--bare", "--template="])
                .arg(repo.path()),
            "initialize test repository",
        )
        .await?;
        let alternates = repo.path().join("objects/info/alternates");
        fs::write(&alternates, [])?;
        verify_objects(repo.path(), "verify the test repository").await?;
        fs::write(&alternates, b"/missing-objects\n")?;
        let error = verify_objects(repo.path(), "verify the test repository")
            .await
            .unwrap_err();
        assert!(error.to_string().contains("objects/info/alternates"));
        Ok(())
    }
}
