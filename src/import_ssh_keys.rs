use crate::{import_accounts, import_export, ssh_keys};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use clap::Args;
use russh::keys::{HashAlg, PublicKey};
use serde::Deserialize;
use sqlx::PgPool;
use std::{collections::BTreeMap, fs, path::PathBuf};
use uuid::Uuid;

#[derive(Args)]
pub struct Options {
    /// Identifier used when importing accounts from this GitLab instance.
    #[arg(long)]
    source_instance: String,
    /// Public key records created by scripts/export-account-ssh-keys.sql.
    #[arg(long)]
    source: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExportedKey {
    id: i64,
    user_id: i64,
    title: Option<String>,
    key: Option<String>,
    fingerprint_sha256: Option<String>,
    usage_type: i16,
    r#type: Option<String>,
    created_at: Option<DateTime<Utc>>,
    expires_at: Option<DateTime<Utc>>,
    last_used_at: Option<DateTime<Utc>>,
    state: Option<String>,
    user_type: Option<i16>,
    external: Option<bool>,
    isolated_organization: bool,
}

impl ExportedKey {
    fn eligible(&self) -> bool {
        self.r#type.as_deref().is_none_or(|kind| kind == "Key")
            && !self.isolated_organization
            && self.external != Some(true)
            && import_accounts::active_human(self.state.as_deref(), self.user_type)
    }

    fn usage(&self) -> Result<ssh_keys::Usage> {
        Ok(match self.usage_type {
            0 => ssh_keys::Usage::AuthAndSigning,
            1 => ssh_keys::Usage::Auth,
            2 => ssh_keys::Usage::Signing,
            _ => anyhow::bail!("unsupported source SSH usage for key {}", self.id),
        })
    }

    fn material(&self) -> Result<(String, String)> {
        let key = self
            .key
            .as_deref()
            .with_context(|| format!("missing source SSH key {}", self.id))?;
        ensure!(key.len() <= 8192, "source SSH key {} is too long", self.id);
        let parsed = PublicKey::from_openssh(key.trim())
            .with_context(|| format!("invalid OpenSSH public key {}", self.id))?;
        ensure!(
            ssh_keys::supported(&parsed),
            "unsupported algorithm for source SSH key {}",
            self.id
        );
        let fingerprint = parsed.fingerprint(HashAlg::Sha256).to_string();
        let expected = self
            .fingerprint_sha256
            .as_deref()
            .with_context(|| format!("missing fingerprint for source SSH key {}", self.id))?;
        ensure!(
            fingerprint.strip_prefix("SHA256:") == Some(expected.trim_end_matches('=')),
            "fingerprint mismatch for source SSH key {}",
            self.id
        );
        let public = ssh_keys::material(&parsed).map_err(|error| anyhow::anyhow!(error.1))?;
        Ok((public, fingerprint))
    }
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    import_export::validate_source_instance(&options.source_instance)?;
    ensure!(
        fs::symlink_metadata(&options.source)?.is_file(),
        "expected a regular SSH key snapshot"
    );
    let mut keys = BTreeMap::new();
    import_export::read_rows(&options.source, |line, _| {
        let key: ExportedKey = serde_json::from_slice(line)?;
        ensure!(
            key.id > 0 && key.user_id > 0 && !keys.contains_key(&key.id),
            "invalid or duplicate source key ID"
        );
        keys.insert(key.id, key);
        Ok(())
    })?;

    let mut tx = db.begin().await?;
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('forge-import-ssh-keys',0))")
        .execute(&mut *tx)
        .await?;
    let (mut imported, mut previous, mut removed, mut restricted) = (0, 0, 0, 0);
    for (source_key, key) in keys {
        if !key.eligible() {
            restricted += 1;
            continue;
        }
        let (public, fingerprint) = key.material()?;
        let usage = key.usage()?;
        let title = key.title.as_deref().unwrap_or_default().trim();
        ensure!(
            !title.is_empty()
                && title.chars().count() <= 255
                && !title.chars().any(char::is_control),
            "invalid title for source SSH key {source_key}"
        );
        let existing: Option<(i64, String, Option<Uuid>)> = sqlx::query_as(
            "SELECT source_user,fingerprint,key_id FROM gitlab_ssh_key_imports WHERE source_instance=$1 AND source_key=$2"
        ).bind(&options.source_instance).bind(source_key).fetch_optional(&mut *tx).await?;
        if let Some((user, old_fingerprint, key_id)) = existing {
            ensure!(
                user == key.user_id && old_fingerprint == fingerprint,
                "source SSH key {source_key} changed identity"
            );
            if key_id.is_some() {
                previous += 1;
            } else {
                removed += 1;
            }
            continue;
        }
        let username =
            import_accounts::credential_owner(&mut tx, &options.source_instance, key.user_id)
                .await?
                .with_context(|| format!("import account {} before its SSH keys", key.user_id))?;
        let id = Uuid::new_v4();
        let created = sqlx::query(
            "INSERT INTO ssh_keys(id,username,title,fingerprint,public_key,created_at,last_used_at,expires_at,usage_type)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT(fingerprint) DO NOTHING"
        ).bind(id).bind(username).bind(title).bind(&fingerprint).bind(public).bind(key.created_at)
            .bind(key.last_used_at).bind(key.expires_at).bind(usage).execute(&mut *tx).await?;
        ensure!(
            created.rows_affected() == 1,
            "source SSH key {source_key} conflicts with a local key"
        );
        sqlx::query("INSERT INTO gitlab_ssh_key_imports(source_instance,source_key,source_user,fingerprint,key_id) VALUES ($1,$2,$3,$4,$5)")
            .bind(&options.source_instance).bind(source_key).bind(key.user_id).bind(fingerprint).bind(id).execute(&mut *tx).await?;
        imported += 1;
    }
    tx.commit().await?;
    eprintln!(
        "SSH keys: {imported} imported, {previous} previously imported, {removed} kept removed, {restricted} restricted."
    );
    Ok(())
}
