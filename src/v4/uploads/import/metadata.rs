use super::prepared;
use crate::import_export::{fingerprint, read_rows, records};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};
use uuid::Uuid;

#[derive(Deserialize, Serialize)]
pub(super) struct Metadata {
    project_id: i64,
    id: i64,
    #[serde(default)]
    secret: String,
    // Preserve the receipt fingerprint of the original, resolved metadata.
    #[serde(skip_serializing)]
    source_metadata_sha256: Option<String>,
    filename: String,
    sha256: String,
    created_at: DateTime<Utc>,
    uploaded_by: Option<i64>,
}

pub(super) struct Catalog {
    pub rows: Vec<Metadata>,
    prepared: BTreeMap<String, usize>,
}

impl Catalog {
    pub async fn reserve(&self, db: &mut PgConnection) -> Result<()> {
        if let Some(largest) = self.rows.iter().map(|row| row.id).max() {
            records::advance_identity_sequence(db, "project_uploads_id_seq", largest).await?;
        }
        Ok(())
    }

    pub fn location(&self, directory: String, names: &[String]) -> Result<String> {
        if self.prepared.is_empty() {
            return Ok(directory);
        }
        let index = self
            .prepared
            .get(&directory)
            .context("Unknown prepared upload directory")?;
        let row = &self.rows[*index];
        ensure!(
            names == std::slice::from_ref(&row.filename),
            "Prepared upload filename differs from the approved snapshot"
        );
        Ok(row.secret.clone())
    }
}

pub(super) fn read(source: i64, metadata: &Path, root: Option<&Path>) -> Result<Catalog> {
    let mut ids = BTreeSet::new();
    let mut rows = Vec::new();
    let mut prepared = BTreeMap::new();
    read_rows(metadata, |line, _| {
        let value: Metadata =
            serde_json::from_slice(line).map_err(|_| anyhow::anyhow!("Invalid upload metadata"))?;
        ensure!(
            source > 0
                && value.project_id == source
                && (1..i64::MAX).contains(&value.id)
                && ids.insert(value.id),
            "Invalid or repeated source upload ID or project"
        );
        if value.source_metadata_sha256.is_some() {
            ensure!(value.secret.is_empty(), "Ambiguous upload layout");
            prepared.insert(value.id.to_string(), rows.len());
        } else {
            ensure!(prepared::valid(&value.secret), "Invalid upload secret");
        }
        rows.push(value);
        Ok(())
    })?;
    if !prepared.is_empty() {
        ensure!(prepared.len() == rows.len(), "Mixed upload layouts");
        let digest = rows[0]
            .source_metadata_sha256
            .clone()
            .context("Missing frozen metadata digest")?;
        let mut originals = prepared::load(root, source, &digest)?;
        for row in &mut rows {
            let upload = originals.remove(&row.id).context("Unknown frozen upload")?;
            ensure!(
                row.source_metadata_sha256.as_deref() == Some(digest.as_str())
                    && row.filename == upload.filename,
                "Prepared upload differs from frozen metadata"
            );
            row.secret = upload.secret;
        }
        ensure!(originals.is_empty(), "Missing prepared upload");
    }
    Ok(Catalog { rows, prepared })
}

pub(super) async fn apply(
    db: &mut PgConnection,
    project: Uuid,
    entries: Vec<Metadata>,
    user_mapping: &Path,
    verified: &BTreeSet<(String, String)>,
) -> Result<()> {
    let users = records::users(user_mapping)?;
    for row in entries {
        ensure!(
            verified.contains(&(row.secret.clone(), row.filename.clone())),
            "Upload {} is absent from the verified file snapshot",
            row.id
        );
        let uploader = row
            .uploaded_by
            .map(|id| records::actor(&users, id))
            .transpose()?
            .map(|actor| actor.username);
        let digest = fingerprint(&(&row, &uploader))?;
        let (checksum, target, old_id, old_metadata): (
            Vec<u8>,
            Option<i64>,
            Option<i64>,
            Option<Vec<u8>>,
        ) = sqlx::query_as(
            "SELECT sha256,upload_id,source_upload_id,source_metadata_sha256
                FROM gitlab_upload_imports WHERE project_id=$1 AND secret=$2 AND filename=$3",
        )
        .bind(project)
        .bind(&row.secret)
        .bind(&row.filename)
        .fetch_optional(&mut *db)
        .await?
        .context("Verified attachment has no import receipt")?;
        ensure!(
            data_encoding::HEXLOWER.encode(&checksum) == row.sha256,
            "Upload {} metadata checksum differs from the verified file",
            row.id
        );
        if let Some(old) = old_id {
            ensure!(
                old == row.id && old_metadata.as_deref() == Some(digest.as_slice()),
                "Upload {} identity differs from the recorded snapshot",
                row.id
            );
            continue;
        }
        let conflict: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM project_uploads WHERE project_id=$1 AND id=$2 AND id IS DISTINCT FROM $3)",
        ).bind(project).bind(row.id).bind(target).fetch_one(&mut *db).await?;
        ensure!(
            !conflict,
            "Source upload ID {} identifies another attachment in the target project",
            row.id
        );
        sqlx::query(
            "UPDATE gitlab_upload_imports SET source_upload_id=$4,source_metadata_sha256=$5
                     WHERE project_id=$1 AND secret=$2 AND filename=$3",
        )
        .bind(project)
        .bind(&row.secret)
        .bind(&row.filename)
        .bind(row.id)
        .bind(digest)
        .execute(&mut *db)
        .await
        .with_context(|| format!("Reserve source upload ID {}", row.id))?;
        if let Some(id) = target {
            sqlx::query("UPDATE project_uploads SET created_at=$2,uploaded_by=$3 WHERE id=$1")
                .bind(id)
                .bind(row.created_at)
                .bind(uploader)
                .execute(&mut *db)
                .await
                .with_context(|| format!("Preserve uploader and time for upload {}", row.id))?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::migration_plan::sha256;
    use serde_json::json;
    use std::{
        fs,
        os::unix::fs::{PermissionsExt, symlink},
    };

    #[test]
    fn prepared_uploads_resolve_only_the_approved_private_metadata() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let root = temp.path().canonicalize()?;
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700))?;
        let path = root.join("project-files/42/metadata.json");
        fs::create_dir_all(path.parent().unwrap())?;
        let secret = "a".repeat(32);
        let original = json!({"project_id":42,"uploads":[
            {"id":20,"filename":"same.dat","secret":secret},
            {"id":21,"filename":"same.dat","secret":"b".repeat(32)}
        ]})
        .to_string();
        fs::write(&path, &original)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        let metadata = root.join("uploads.ndjson");
        let row = |id| {
            json!({"project_id":42, "id":id, "filename":"same.dat",
            "source_metadata_sha256":sha256(original.as_bytes()), "sha256":"0".repeat(64),
            "created_at":"2026-01-02T03:04:05Z"})
        };
        let rows = format!("{}\n{}", row(21), row(20));
        fs::write(&metadata, &rows)?;
        let load = || read(42, &metadata, Some(&root));
        assert!(read(42, &metadata, None).is_err());
        let catalog = load()?;
        let names = ["same.dat".to_owned()];
        assert!(catalog.location("20".into(), &names)? == secret);
        assert!(catalog.location("21".into(), &names)? == "b".repeat(32));
        assert!(catalog.location(secret.clone(), &names).is_err());
        assert!(catalog.location("20".into(), &[]).is_err());
        assert!(catalog.location("20".into(), &["other".into()]).is_err());
        fs::write(&metadata, row(20).to_string())?;
        assert!(load().is_err());
        let mut legacy = row(20);
        legacy["secret"] = json!(secret);
        fs::write(&metadata, legacy.to_string())?;
        assert!(load().is_err());
        legacy
            .as_object_mut()
            .unwrap()
            .remove("source_metadata_sha256");
        fs::write(&metadata, format!("{}\n{legacy}", row(21)))?;
        assert!(load().is_err());
        fs::write(&metadata, legacy.to_string())?;
        let direct = read(42, &metadata, None)?;
        assert!(fingerprint(&direct.rows[0])? == fingerprint(&catalog.rows[1])?);
        fs::write(&metadata, rows)?;
        fs::write(&path, format!("{original} "))?;
        assert!(load().is_err());
        fs::write(&path, original)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644))?;
        assert!(load().is_err());
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        fs::set_permissions(&root, fs::Permissions::from_mode(0o755))?;
        assert!(load().is_err());
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700))?;
        let moved = root.join("original.json");
        fs::rename(&path, &moved)?;
        symlink(moved, path)?;
        assert!(load().is_err());
        Ok(())
    }
}
