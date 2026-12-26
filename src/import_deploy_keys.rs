use crate::{import_accounts, import_export, ssh_keys};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use clap::Args;
use serde::{Deserialize, Serialize};
use sqlx::{PgConnection, PgPool};
use std::collections::BTreeMap;
use uuid::Uuid;

#[derive(Args)]
pub struct DeployKeyOptions {
    #[command(flatten)]
    target: import_export::Options,
    /// Identifier used when importing accounts from this GitLab instance.
    #[arg(long)]
    source_instance: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grant {
    project_id: i64,
    id: i64,
    user_id: i64,
    title: String,
    key: String,
    fingerprint_sha256: String,
    created_at: DateTime<Utc>,
    last_used_at: Option<DateTime<Utc>>,
    #[serde(default, deserialize_with = "ssh_keys::expiry")]
    expires_at: Option<DateTime<Utc>>,
    can_push: bool,
}

#[derive(sqlx::FromRow)]
struct KeyReceipt {
    source_user: i64,
    fingerprint: String,
    owner_username: String,
    title: String,
    expires_at: Option<DateTime<Utc>>,
    key_id: Option<Uuid>,
}

#[derive(sqlx::FromRow)]
struct LocalKey {
    id: Uuid,
    api_id: i64,
    username: String,
    title: String,
    fingerprint: String,
    public_key: Option<String>,
    expires_at: Option<DateTime<Utc>>,
    deploy: bool,
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    Imported,
    Matched,
    Removed,
    LocallyModified,
}

#[derive(Serialize)]
struct KeyResult {
    source_id: i64,
    target_id: Option<i64>,
    action: Action,
}

#[derive(Default, Serialize)]
struct Report {
    imported: usize,
    matched: usize,
    removed: usize,
    locally_modified: usize,
    keys: Vec<KeyResult>,
}

async fn bind_project(
    db: &mut PgConnection,
    instance: &str,
    source_project: i64,
    project: Uuid,
) -> Result<()> {
    let mismatched: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM gitlab_repository_import_projects
         WHERE (source_instance=$1 AND source_id=$2 OR target_project=$3)
         AND NOT (source_instance=$1 AND source_id=$2 AND target_project IS NOT DISTINCT FROM $3))",
    )
    .bind(instance)
    .bind(source_project)
    .bind(project)
    .fetch_one(&mut *db)
    .await?;
    ensure!(
        !mismatched,
        "source project conflicts with the repository import receipt"
    );
    sqlx::query(
        "INSERT INTO gitlab_deploy_key_import_projects(source_instance,source_project,target_project)
         VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
    )
    .bind(instance)
    .bind(source_project)
    .bind(project)
    .execute(&mut *db)
    .await?;

    let bound: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM gitlab_deploy_key_import_projects
         WHERE source_instance=$1 AND source_project=$2 AND target_project=$3)",
    )
    .bind(instance)
    .bind(source_project)
    .bind(project)
    .fetch_one(&mut *db)
    .await?;
    ensure!(
        bound,
        "source or target project is already bound to another deploy key import"
    );
    Ok(())
}

async fn record_grant(db: &mut PgConnection, instance: &str, grant: &Grant) -> Result<()> {
    sqlx::query(
        "INSERT INTO gitlab_deploy_key_grant_imports(source_instance,source_project,source_key,can_push)
         VALUES($1,$2,$3,$4)",
    )
    .bind(instance)
    .bind(grant.project_id)
    .bind(grant.id)
    .bind(grant.can_push)
    .execute(db)
    .await?;
    Ok(())
}

/// The local owner of a key that is about to give access to another project.
async fn eligible_owner(db: &mut PgConnection, instance: &str, grant: &Grant) -> Result<String> {
    import_accounts::credential_owner(db, instance, grant.user_id)
        .await?
        .with_context(|| {
            format!(
                "import account {} before deploy key {}",
                grant.user_id, grant.id
            )
        })
}

async fn import_grant(
    db: &mut PgConnection,
    instance: &str,
    project: Uuid,
    grant: Grant,
) -> Result<KeyResult> {
    let id = grant.id;
    let title = grant.title.trim();
    ensure!(
        !title.is_empty() && title.chars().count() <= 255 && !title.chars().any(char::is_control),
        "invalid title for source deploy key {id}"
    );
    let (fingerprint, public) = ssh_keys::validate_public_material(&grant.key, None)
        .map_err(|error| anyhow::anyhow!(error.1))?;
    let claimed = grant.fingerprint_sha256.trim_end_matches('=');
    ensure!(
        fingerprint == claimed || fingerprint.strip_prefix("SHA256:") == Some(claimed),
        "deploy key {id} fingerprint mismatch"
    );

    let receipt: Option<KeyReceipt> = sqlx::query_as(
        "SELECT source_user,fingerprint,owner_username,title,expires_at,key_id
         FROM gitlab_deploy_key_imports WHERE source_instance=$1 AND source_key=$2",
    )
    .bind(instance)
    .bind(id)
    .fetch_optional(&mut *db)
    .await?;
    let previous: Option<bool> = sqlx::query_scalar(
        "SELECT can_push FROM gitlab_deploy_key_grant_imports
         WHERE source_instance=$1 AND source_project=$2 AND source_key=$3",
    )
    .bind(instance)
    .bind(grant.project_id)
    .bind(id)
    .fetch_optional(&mut *db)
    .await?;
    ensure!(
        previous.is_none_or(|can_push| can_push == grant.can_push),
        "source deploy key {id} changed can_push"
    );

    let (key, locally_modified) = if let Some(receipt) = receipt {
        ensure!(
            receipt.source_user == grant.user_id && receipt.fingerprint == fingerprint,
            "source deploy key {id} changed identity"
        );
        ensure!(
            receipt.expires_at == grant.expires_at,
            "source deploy key {id} changed expiration"
        );
        let Some(key_id) = receipt.key_id else {
            if previous.is_none() {
                record_grant(db, instance, &grant).await?;
            }
            return Ok(KeyResult {
                source_id: id,
                target_id: None,
                action: Action::Removed,
            });
        };
        let key: LocalKey = sqlx::query_as(
            "SELECT id,api_id,username,title,fingerprint,public_key,expires_at,deploy
             FROM ssh_keys WHERE id=$1 FOR UPDATE",
        )
        .bind(key_id)
        .fetch_one(&mut *db)
        .await?;
        ensure!(
            key.deploy
                && key.username == receipt.owner_username
                && key.fingerprint == fingerprint
                && key.public_key.as_deref() == Some(public.as_str()),
            "imported deploy key {id} conflicts with its recorded identity"
        );
        if previous.is_none() {
            eligible_owner(db, instance, &grant).await?;
        }
        let changed = key.title != receipt.title || key.expires_at != receipt.expires_at;
        (key, changed)
    } else {
        let username = eligible_owner(db, instance, &grant).await?;
        let key: LocalKey = sqlx::query_as(
            "INSERT INTO ssh_keys(id,username,title,fingerprint,public_key,created_at,last_used_at,expires_at,usage_type,deploy)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8,'auth',true)
             ON CONFLICT(fingerprint) DO NOTHING
             RETURNING id,api_id,username,title,fingerprint,public_key,expires_at,deploy",
        )
        .bind(Uuid::new_v4())
        .bind(&username)
        .bind(title)
        .bind(&fingerprint)
        .bind(public)
        .bind(grant.created_at)
        .bind(grant.last_used_at)
        .bind(grant.expires_at)
        .fetch_optional(&mut *db)
        .await?
        .with_context(|| format!("source deploy key {id} conflicts with a local key"))?;
        sqlx::query(
            "INSERT INTO gitlab_deploy_key_imports
             (source_instance,source_key,source_user,fingerprint,owner_username,title,expires_at,key_id)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8)",
        )
        .bind(instance)
        .bind(id)
        .bind(grant.user_id)
        .bind(fingerprint)
        .bind(username)
        .bind(title)
        .bind(grant.expires_at)
        .bind(key.id)
        .execute(&mut *db)
        .await?;
        (key, false)
    };

    let current: Option<bool> = sqlx::query_scalar(
        "SELECT can_push FROM project_deploy_keys WHERE project_id=$1 AND key_id=$2 FOR UPDATE",
    )
    .bind(project)
    .bind(key.id)
    .fetch_optional(&mut *db)
    .await?;
    let action = match (previous, current) {
        (Some(_), None) => Action::Removed,
        (Some(expected), Some(actual)) if locally_modified || expected != actual => {
            Action::LocallyModified
        }
        (Some(_), Some(_)) => Action::Matched,
        (None, _) => {
            ensure!(
                current.is_none() && !locally_modified,
                "source deploy key {id} conflicts with a locally modified key or grant"
            );
            sqlx::query(
                "INSERT INTO project_deploy_keys(project_id,key_id,can_push) VALUES($1,$2,$3)",
            )
            .bind(project)
            .bind(key.id)
            .bind(grant.can_push)
            .execute(&mut *db)
            .await?;
            record_grant(db, instance, &grant).await?;
            Action::Imported
        }
    };
    Ok(KeyResult {
        source_id: id,
        target_id: Some(key.api_id),
        action,
    })
}

pub async fn run(db: &PgPool, options: DeployKeyOptions) -> Result<()> {
    let instance = &options.source_instance;
    import_export::validate_source_instance(instance)?;
    let mut grants = BTreeMap::new();
    import_export::read_rows(&options.target.source, |line, _| {
        let row: Grant = serde_json::from_slice(line)?;
        ensure!(
            row.project_id == options.target.source_project,
            "unexpected source project"
        );
        ensure!(
            row.id > 0 && row.user_id > 0,
            "invalid source key or owner ID"
        );
        ensure!(
            grants.insert(row.id, row).is_none(),
            "duplicate source deploy key ID"
        );
        Ok(())
    })?;

    let mut tx = db.begin().await?;
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('forge-import-deploy-keys',0))")
        .execute(&mut *tx)
        .await?;
    let project = options.target.target(&mut tx).await?;
    bind_project(&mut tx, instance, options.target.source_project, project).await?;
    let mut report = Report::default();
    for grant in grants.into_values() {
        let result = import_grant(&mut tx, instance, project, grant).await?;
        match result.action {
            Action::Imported => report.imported += 1,
            Action::Matched => report.matched += 1,
            Action::Removed => report.removed += 1,
            Action::LocallyModified => report.locally_modified += 1,
        }
        report.keys.push(result);
    }
    tx.commit().await?;
    println!("{}", serde_json::to_string(&report)?);
    Ok(())
}
