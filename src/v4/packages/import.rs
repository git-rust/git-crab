use super::{Address, LIMIT, legacy_sha1, npm, stored_name};
use crate::{
    backup,
    import_export::{self, fingerprint, records, validate_source_instance},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::{DateTime, Utc};
use rustix::fs::{Mode, OFlags, openat};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256, Sha512};
use sqlx::PgPool;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::Read,
    os::unix::fs::OpenOptionsExt,
    path::PathBuf,
};

#[derive(clap::Args)]
pub struct PackageOptions {
    #[command(flatten)]
    export: import_export::Options,
    /// Stable identifier for the source GitLab instance.
    #[arg(long)]
    source_instance: String,
    /// TSV mapping numeric source users to existing local usernames.
    #[arg(long)]
    users: PathBuf,
    /// Directory of immutable file bytes, named by source ID as <id>.bin.
    #[arg(long)]
    files: PathBuf,
    #[arg(long, env = "FORGE_REPOS", default_value = "repositories")]
    repos: PathBuf,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Package {
    project_id: i64,
    id: i64,
    creator_id: Option<i64>,
    name: String,
    version: String,
    package_type: String,
    status: String,
    created_at: DateTime<Utc>,
    last_downloaded_at: Option<DateTime<Utc>>,
    files: Vec<PackageFile>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    npm: Option<Npm>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Npm {
    manifest: Map<String, Value>,
    tags: BTreeSet<String>,
}

impl Npm {
    fn normalize(&mut self, name: &str, version: &str, files: &[PackageFile]) -> Result<()> {
        ensure!(
            npm::valid_name(name)
                && version.len() <= 255
                && semver::Version::parse(version).is_ok()
                && self.manifest.get("name").and_then(Value::as_str) == Some(name)
                && self.manifest.get("version").and_then(Value::as_str) == Some(version),
            "invalid npm package name, version or manifest"
        );
        ensure!(
            self.tags.iter().all(|tag| npm::valid_tag(tag)),
            "invalid npm dist-tag"
        );
        let filename = format!("{name}-{version}.tgz");
        ensure!(
            matches!(files, [file] if file.path == filename && file.file_name == filename && file.size > 0),
            "expected one canonical npm tarball"
        );
        let dist = self
            .manifest
            .get_mut("dist")
            .and_then(Value::as_object_mut)
            .context("missing npm distribution metadata")?;
        ensure!(
            dist.get("shasum").and_then(Value::as_str).is_some(),
            "missing npm tarball shasum"
        );
        // The metadata endpoint reconstructs the download URL on the target.
        dist.remove("tarball");
        Ok(())
    }

    fn verify(&self, name: &str, version: &str, data: &[u8]) -> Result<()> {
        let manifest = npm::read_manifest(data).map_err(|error| anyhow::anyhow!(error.1))?;
        ensure!(
            manifest["name"].as_str() == Some(name)
                && manifest["version"].as_str() == Some(version),
            "npm tarball manifest does not match the snapshot"
        );
        let dist = &self.manifest["dist"];
        ensure!(
            dist["shasum"] == legacy_sha1(data),
            "npm tarball shasum does not match the snapshot"
        );
        if let Some(integrity) = dist.get("integrity") {
            let sha512 = format!("sha512-{}", STANDARD.encode(Sha512::digest(data)));
            ensure!(
                *integrity == sha512,
                "npm tarball integrity does not match the snapshot"
            );
        }
        Ok(())
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PackageFile {
    id: i64,
    package_id: i64,
    path: String,
    file_name: String,
    created_at: DateTime<Utc>,
    size: usize,
    file_sha256: String,
    file_sha1: Option<String>,
    file_md5: Option<String>,
}

impl PackageFile {
    fn verified_bytes(&self, directory: &File) -> Result<Vec<u8>> {
        let fd = openat(
            directory,
            format!("{}.bin", self.id),
            OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK,
            Mode::empty(),
        )
        .with_context(|| format!("open bytes for source package file {}", self.id))?;
        let file = File::from(fd);
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && meta.len() == self.size as u64,
            "source package file {} must be regular and have its declared size",
            self.id
        );
        let mut data = Vec::new();
        file.take((LIMIT + 1) as u64).read_to_end(&mut data)?;
        ensure!(
            data.len() == self.size && format!("{:x}", Sha256::digest(&data)) == self.file_sha256,
            "source package file {} differs from its declared size or SHA-256",
            self.id
        );
        ensure!(
            self.file_sha1
                .as_deref()
                .is_none_or(|sha| sha == legacy_sha1(&data)),
            "source package file {} differs from its declared SHA-1",
            self.id
        );
        Ok(data)
    }
}

pub async fn run(db: &PgPool, options: PackageOptions, package_type: &str) -> Result<()> {
    validate_source_instance(&options.source_instance)?;
    let users = records::users(&options.users)?;
    let mut batch = BTreeMap::new();
    let mut names = BTreeSet::new();
    let mut file_ids = BTreeSet::new();
    import_export::read_rows(&options.export.source, |line, _| {
        let mut package: Package = serde_json::from_slice(line).map_err(|error| {
            anyhow::anyhow!("invalid package snapshot at column {}", error.column())
        })?;
        ensure!(
            package.project_id == options.export.source_project,
            "package belongs to another source project"
        );
        ensure!(
            package.package_type == package_type
                && matches!(
                    package.status.as_str(),
                    "default" | "hidden" | "deprecated" | "error"
                ),
            "expected a completed {package_type} package"
        );
        ensure!(
            package.id > 0 && !batch.contains_key(&package.id),
            "invalid or duplicate source package ID"
        );
        ensure!(
            names.insert((package.name.clone(), package.version.clone())),
            "duplicate source package name and version"
        );
        ensure!(!package.files.is_empty(), "package has no files");
        match (&mut package.npm, package_type) {
            (Some(metadata), "npm") => {
                metadata.normalize(&package.name, &package.version, &package.files)?;
            }
            (None, "generic") => (),
            _ => anyhow::bail!("npm metadata is required only for npm packages"),
        }
        for file in &package.files {
            ensure!(
                file.package_id == package.id,
                "file belongs to another source package"
            );
            ensure!(
                file.id > 0 && file_ids.insert(file.id),
                "invalid or duplicate source package file ID"
            );
            ensure!(file.size <= LIMIT, "package file exceeds the upload limit");
            ensure!(
                file.file_md5.is_none(),
                "source package file has unsupported MD5 metadata"
            );
            if package_type == "generic" {
                Address {
                    id: String::new(),
                    name: package.name.clone(),
                    version: package.version.clone(),
                    file: file.path.clone(),
                }
                .validate()
                .map_err(|error| anyhow::anyhow!(error.1))?;
                ensure!(
                    file.file_name == stored_name(&file.path),
                    "package file name does not match its registry path"
                );
            }
        }
        // The normal download uses the newest local file ID for a path.
        package.files.sort_by_key(|file| file.id);
        let creator = package
            .creator_id
            .map(|id| records::actor(&users, id).map(|actor| actor.username))
            .transpose()?;
        batch.insert(package.id, (package, creator));
        Ok(())
    })?;

    let directory = File::options()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(&options.files)
        .context("open staged package files directory")?;
    let _storage = backup::lock_storage(&options.repos)?;
    let mut tx = db.begin().await?;
    let project = options.export.target(&mut tx).await?;
    let source_instance = &options.source_instance;
    let source_project = options.export.source_project;
    let foreign: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM gitlab_generic_package_imports
          WHERE target_project=$1 AND (source_instance<>$2 OR source_project<>$3))",
    )
    .bind(project)
    .bind(source_instance)
    .bind(source_project)
    .fetch_one(&mut *tx)
    .await?;
    ensure!(
        !foreign,
        "target packages were already imported from another source project"
    );
    let mut output = Vec::new();
    for (source_package, (package, creator)) in batch {
        let signature = fingerprint(&(&package, &creator))?;
        let previous: Option<(Option<i64>, Vec<u8>)> = sqlx::query_as(
            "SELECT package_id,fingerprint FROM gitlab_generic_package_imports
             WHERE target_project=$1 AND source_instance=$2 AND source_project=$3 AND source_package=$4",
        )
        .bind(project).bind(source_instance).bind(source_project).bind(source_package)
        .fetch_optional(&mut *tx).await?;
        let npm_manifest = package.npm.as_ref().map(|npm| json!(npm.manifest));
        let (package_id, receipts) = if let Some((id, previous)) = previous {
            let id = id.context("imported target package was deleted")?;
            ensure!(
                signature == previous,
                "source package {source_package} or its creator mapping changed since import"
            );
            let unchanged = sqlx::query_scalar::<_, i64>(
                "SELECT id FROM generic_packages WHERE id=$1 AND project_id=$2 AND name=$3 AND version=$4
                 AND creator IS NOT DISTINCT FROM $5 AND status=$6 AND created_at=$7 AND package_type=$8
                 AND npm_manifest IS NOT DISTINCT FROM $9 FOR UPDATE",
            )
            .bind(id).bind(project).bind(&package.name).bind(&package.version).bind(&creator)
            .bind(&package.status).bind(package.created_at).bind(package_type).bind(&npm_manifest)
            .fetch_optional(&mut *tx).await?.is_some();
            ensure!(
                unchanged,
                "target {package_type} package metadata changed since import"
            );
            let rows: Vec<(i64, Option<i64>)> = sqlx::query_as(
                "SELECT source_file,file_id FROM gitlab_generic_package_file_imports
                 WHERE target_project=$1 AND source_instance=$2 AND source_project=$3 AND source_package=$4",
            )
            .bind(project).bind(source_instance).bind(source_project).bind(source_package).fetch_all(&mut *tx).await?;
            ensure!(
                rows.len() == package.files.len(),
                "target package has incomplete file receipts"
            );
            ensure!(
                rows.iter().all(|(_, id)| id.is_some()),
                "imported target package file was deleted"
            );
            let count: i64 = sqlx::query_scalar(
                "SELECT count(*) FROM generic_package_files WHERE package_id=$1 AND pending_delete_at IS NULL",
            )
            .bind(id)
            .fetch_one(&mut *tx)
            .await?;
            ensure!(
                count == rows.len() as i64,
                "target package files changed since import"
            );
            (id, Some(rows.into_iter().collect::<BTreeMap<_, _>>()))
        } else {
            let id: i64 = sqlx::query_scalar(
                "INSERT INTO generic_packages(project_id,name,version,creator,status,created_at,last_downloaded_at,package_type,npm_manifest)
                 VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
                 ON CONFLICT(project_id,package_type,name,version) WHERE status<>'pending_destruction'
                 DO NOTHING RETURNING id",
            )
            .bind(project).bind(&package.name).bind(&package.version).bind(&creator)
            .bind(&package.status).bind(package.created_at).bind(package.last_downloaded_at)
            .bind(package_type).bind(&npm_manifest)
            .fetch_optional(&mut *tx).await?.context("source package conflicts with an existing target package")?;
            sqlx::query("INSERT INTO gitlab_generic_package_imports(target_project,source_instance,source_project,source_package,package_id,fingerprint)
                         VALUES($1,$2,$3,$4,$5,$6)")
                .bind(project).bind(source_instance).bind(source_project).bind(source_package)
                .bind(id).bind(signature).execute(&mut *tx).await?;
            (id, None)
        };
        let mut files = Vec::new();
        for file in package.files {
            let data = file.verified_bytes(&directory)?;
            if let Some(npm) = &package.npm {
                npm.verify(&package.name, &package.version, &data)?;
            }
            let id: i64 = if let Some(receipts) = &receipts {
                let id = receipts
                    .get(&file.id)
                    .copied()
                    .flatten()
                    .context("missing imported package file receipt")?;
                let unchanged: bool = sqlx::query_scalar(
                    "SELECT EXISTS(SELECT FROM generic_package_files
                     WHERE id=$1 AND package_id=$2 AND pending_delete_at IS NULL
                     AND path=$3 AND data=$4 AND sha256=$5 AND sha1 IS NOT DISTINCT FROM $6 AND created_at=$7)",
                )
                .bind(id).bind(package_id).bind(&file.path).bind(data)
                .bind(&file.file_sha256).bind(&file.file_sha1).bind(file.created_at)
                .fetch_one(&mut *tx).await?;
                ensure!(unchanged, "target {package_type} file changed since import");
                id
            } else {
                let id = sqlx::query_scalar(
                    "INSERT INTO generic_package_files(package_id,path,data,sha256,sha1,created_at)
                     VALUES($1,$2,$3,$4,$5,$6) RETURNING id",
                )
                .bind(package_id)
                .bind(&file.path)
                .bind(data)
                .bind(&file.file_sha256)
                .bind(&file.file_sha1)
                .bind(file.created_at)
                .fetch_one(&mut *tx)
                .await?;
                sqlx::query("INSERT INTO gitlab_generic_package_file_imports(target_project,source_instance,source_project,source_package,source_file,file_id)
                             VALUES($1,$2,$3,$4,$5,$6)")
                    .bind(project).bind(source_instance).bind(source_project).bind(source_package)
                    .bind(file.id).bind(id).execute(&mut *tx).await
                    .with_context(|| format!("record source package file {}", file.id))?;
                id
            };
            files.push(json!({"source_file":file.id,"file_id":id}));
        }
        if let Some(npm) = &package.npm {
            if receipts.is_some() {
                let tags: Vec<String> =
                    sqlx::query_scalar("SELECT tag FROM npm_package_tags WHERE package_id=$1")
                        .bind(package_id)
                        .fetch_all(&mut *tx)
                        .await?;
                ensure!(
                    tags.into_iter().collect::<BTreeSet<_>>() == npm.tags,
                    "target npm dist-tags changed since import"
                );
            } else {
                let tags = npm.tags.iter().collect::<Vec<_>>();
                sqlx::query(
                    "INSERT INTO npm_package_tags(project_id,package_name,tag,package_id)
                     SELECT $1,$2,tag,$3 FROM unnest($4::text[]) AS tag",
                )
                .bind(project)
                .bind(&package.name)
                .bind(package_id)
                .bind(tags)
                .execute(&mut *tx)
                .await
                .context("import npm dist-tags without overwriting existing tags")?;
            }
        }
        let action = if receipts.is_some() {
            "unchanged"
        } else {
            "created"
        };
        output.push(json!({"source_package":source_package,"package_id":package_id,"action":action,"files":files}));
    }
    tx.commit().await?;
    println!("{}", json!({"packages":output}));
    Ok(())
}
