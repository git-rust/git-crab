use crate::{import_export, merge_method::Method, squash::Policy};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use std::{fs, io::Read, path::PathBuf};

#[derive(clap::Args)]
pub struct MergeSettingsOptions {
    #[command(flatten)]
    target: import_export::Options,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    /// Print the changes and roll the transaction back.
    #[arg(long)]
    dry_run: bool,
}

impl MergeSettingsOptions {
    pub fn read_only(&self) -> bool {
        self.dry_run
    }
}

#[derive(Deserialize)]
struct Export {
    merge_method: Option<Method>,
    merge_requests_ff_only_enabled: Option<bool>,
    merge_requests_rebase_enabled: Option<bool>,
    id: Option<i64>,
    squash_option: Option<Policy>,
    only_allow_merge_if_all_discussions_are_resolved: Option<bool>,
    only_allow_merge_if_pipeline_succeeds: Option<bool>,
}

#[derive(sqlx::FromRow)]
struct Receipt {
    merge_method: Option<Method>,
    source_project: i64,
    squash_option: Option<Policy>,
    require_resolved_discussions: Option<bool>,
}

pub async fn run(db: &sqlx::PgPool, options: MergeSettingsOptions) -> Result<()> {
    let target = options.target;
    let meta = fs::symlink_metadata(&target.source)?;
    ensure!(
        meta.is_file() && meta.len() <= 4 * 1024 * 1024,
        "expected a GitLab project JSON file up to 4 MiB"
    );
    let file = fs::File::open(&target.source)?;
    let source: Export = serde_json::from_reader(file.take(4 * 1024 * 1024 + 1))
        .context("read exported project settings")?;
    ensure!(
        source.id.is_none_or(|id| id == target.source_project),
        "source project ID does not match --source-project"
    );
    ensure!(
        source.only_allow_merge_if_pipeline_succeeds != Some(true),
        "unsupported source merge requirement only_allow_merge_if_pipeline_succeeds"
    );
    let flags = match (
        source.merge_requests_ff_only_enabled,
        source.merge_requests_rebase_enabled,
    ) {
        (Some(true), _) => Some(Method::Ff),
        (Some(false), Some(true)) => Some(Method::RebaseMerge),
        (Some(false), Some(false)) => Some(Method::Merge),
        _ => None,
    };
    ensure!(
        source.merge_method.zip(flags).is_none_or(|(a, b)| a == b),
        "inconsistent GitLab merge method and legacy flags"
    );
    let mut method = source.merge_method.or(flags);
    let mut squash = source.squash_option;
    let mut resolved = source.only_allow_merge_if_all_discussions_are_resolved;
    ensure!(
        squash.is_some() || resolved.is_some() || method.is_some(),
        "project JSON contains no supported merge settings"
    );
    // Take the same file lock as the settings API and before its DB locks. This
    // orders both writers with the final check and publication of a live merge.
    let id: uuid::Uuid =
        sqlx::query_scalar("SELECT id FROM forge_projects WHERE owner=$1 AND name=$2 AND ready")
            .bind(&target.owner)
            .bind(&target.name)
            .fetch_optional(db)
            .await?
            .context("target project not found")?;
    // A preview publishes nothing and must not create the lock file.
    let _guard = if options.dry_run {
        None
    } else {
        Some(
            crate::discussion_policy::guard(&options.repos.join(format!("{id}.git")), false)
                .await
                .map_err(|e| anyhow::anyhow!(e.1))?,
        )
    };
    let mut tx = db.begin().await?;
    ensure!(
        id == target.target(&mut tx).await?,
        "target project moved during import"
    );
    let prev: Option<Receipt> = sqlx::query_as(
        "SELECT source_project,squash_option,require_resolved_discussions,merge_method
        FROM gitlab_project_merge_settings WHERE project_id=$1",
    )
    .bind(id)
    .fetch_optional(&mut *tx)
    .await?;
    if let Some(prev) = prev {
        ensure!(
            prev.source_project == target.source_project,
            "target already has settings from a different source project"
        );
        if let (Some(old), Some(incoming)) = (prev.merge_method, method) {
            ensure!(
                old == incoming,
                "source merge method changed since import; review local settings"
            );
            method = None;
        }
        if let (Some(old), Some(incoming)) = (prev.squash_option, squash) {
            ensure!(
                old == incoming,
                "source squash policy changed since import; review local settings"
            );
            squash = None;
        }
        if let (Some(old), Some(incoming)) = (prev.require_resolved_discussions, resolved) {
            ensure!(
                old == incoming,
                "source discussion policy changed since import; review local settings"
            );
            resolved = None;
        }
    }
    if squash.is_none() && resolved.is_none() && method.is_none() {
        println!("Previously imported. Local settings preserved.");
        return Ok(());
    }
    let (before_policy, before_discussions, before_method): (Policy, bool,Option<Method>) = sqlx::query_as(
        "SELECT squash_option,require_resolved_discussions,merge_method FROM forge_projects WHERE id=$1",
    )
    .bind(id)
    .fetch_one(&mut *tx)
    .await?;
    sqlx::query(
        "UPDATE forge_projects SET squash_option=coalesce($2,squash_option),
        require_resolved_discussions=coalesce($3,require_resolved_discussions), merge_method=coalesce($4,merge_method) WHERE id=$1",
    )
    .bind(id)
    .bind(squash)
    .bind(resolved).bind(method)
    .execute(&mut *tx)
    .await?;
    sqlx::query("INSERT INTO gitlab_project_merge_settings(project_id,source_project,squash_option,require_resolved_discussions,merge_method)
        VALUES($1,$2,$3,$4,$5) ON CONFLICT(project_id) DO UPDATE SET
        merge_method=coalesce(excluded.merge_method,gitlab_project_merge_settings.merge_method),
        squash_option=coalesce(excluded.squash_option,gitlab_project_merge_settings.squash_option),
        require_resolved_discussions=coalesce(excluded.require_resolved_discussions,gitlab_project_merge_settings.require_resolved_discussions)")
        .bind(id).bind(target.source_project).bind(squash).bind(resolved).bind(method).execute(&mut *tx).await?;
    if options.dry_run {
        tx.rollback().await?;
    } else {
        tx.commit().await?;
    }
    println!(
        "{}",
        serde_json::json!({"dry_run":options.dry_run,"source_project":target.source_project,
        "before":{"merge_method":before_method,"squash_option":before_policy,"only_allow_merge_if_all_discussions_are_resolved":before_discussions},
        "after":{"merge_method":method.or(before_method),"squash_option":squash.unwrap_or(before_policy),
                 "only_allow_merge_if_all_discussions_are_resolved":resolved.unwrap_or(before_discussions)}})
    );
    Ok(())
}
