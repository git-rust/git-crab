use super::{Variable, validate};
use crate::{backup, ci::secrets, import_export::validate_source_instance};
use anyhow::{Context, Result, ensure};
use clap::Args;
use serde::Deserialize;
use sqlx::PgPool;
use std::{collections::BTreeSet, io::Read, path::PathBuf};
use uuid::Uuid;

const LIMIT: u64 = 8 * 1024 * 1024;

#[derive(Args)]
pub struct Options {
    #[arg(long)]
    owner: String,
    #[arg(long)]
    name: String,
    #[arg(long)]
    source_instance: String,
    #[arg(long, value_parser = clap::value_parser!(i64).range(1..))]
    source_project: i64,
    #[arg(long, env = "FORGE_REPOS", default_value = "repositories")]
    repos: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    project_id: i64,
    variables: Vec<Exported>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Exported {
    key: String,
    value: Option<String>,
    variable_type: String,
    protected: bool,
    raw: bool,
    masked: bool,
    hidden: bool,
    description: Option<String>,
    environment_scope: String,
}

impl Exported {
    fn into_row(self, index: usize) -> Result<(Variable, String)> {
        let value = self
            .value
            .with_context(|| format!("missing value for variable {} in snapshot", index + 1))?;
        ensure!(
            !self.hidden || self.masked,
            "hidden variable {} must be masked",
            index + 1
        );
        let row = Variable {
            id: 0,
            key: self.key,
            encrypted_value: Vec::new(),
            variable_type: self.variable_type,
            protected: self.protected,
            raw: self.raw,
            masked: self.masked,
            hidden: self.hidden,
            description: self.description,
            environment_scope: self.environment_scope,
        };
        validate(&row, &value, false)
            .map_err(|error| anyhow::anyhow!("invalid variable {}: {}", index + 1, error.1))?;
        Ok((row, value))
    }
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    import_from(db, options, std::io::stdin()).await
}

pub(crate) async fn import_from(db: &PgPool, options: Options, reader: impl Read) -> Result<()> {
    validate_source_instance(&options.source_instance)?;
    let mut bytes = Vec::new();
    reader.take(LIMIT + 1).read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() as u64 <= LIMIT,
        "CI variable snapshot exceeds 8 MiB"
    );
    let snapshot: Snapshot = serde_json::from_slice(&bytes).map_err(|error| {
        anyhow::anyhow!(
            "invalid CI variable snapshot at line {}, column {}",
            error.line(),
            error.column()
        )
    })?;
    ensure!(
        snapshot.project_id == options.source_project,
        "CI variable snapshot has a different source project ID"
    );
    ensure!(
        snapshot.variables.len() <= 1000,
        "too many CI variables in snapshot"
    );
    drop(bytes);

    let _storage = backup::lock_storage(&options.repos)?;
    let encryption_key = secrets::Key::load(&options.repos, db).await?;
    let mut tx = db.begin().await?;
    let project: Uuid = sqlx::query_scalar(
        "SELECT id FROM forge_projects WHERE owner=$1 AND name=$2 AND ready FOR NO KEY UPDATE",
    )
    .bind(&options.owner)
    .bind(&options.name)
    .fetch_optional(&mut *tx)
    .await?
    .context("ready target project not found")?;
    let foreign: bool = sqlx::query_scalar("SELECT EXISTS(SELECT FROM gitlab_ci_variable_imports WHERE target_project=$1 AND (source_instance<>$2 OR source_project<>$3))")
        .bind(project).bind(&options.source_instance).bind(options.source_project).fetch_one(&mut *tx).await?;
    ensure!(
        !foreign,
        "target variables were already imported from a different source project"
    );

    let mut names = BTreeSet::new();
    let (mut created, mut unchanged) = (0, 0);
    for (index, input) in snapshot.variables.into_iter().enumerate() {
        let (row, value) = input.into_row(index)?;
        ensure!(
            names.insert((row.key.clone(), row.environment_scope.clone())),
            "duplicated variable at index {}",
            index + 1
        );
        let previous: bool = sqlx::query_scalar("SELECT EXISTS(SELECT FROM gitlab_ci_variable_imports WHERE target_project=$1 AND variable_key=$2 AND environment_scope=$3)")
            .bind(project).bind(&row.key).bind(&row.environment_scope).fetch_one(&mut *tx).await?;
        if previous {
            unchanged += 1;
            continue;
        }
        let ciphertext = encryption_key.seal(
            project,
            &row.key,
            secrets::Scope::Project(&row.environment_scope),
            &value,
        )?;
        let id: i64 = sqlx::query_scalar("INSERT INTO ci_project_variables(project_id,key,encrypted_value,variable_type,protected,raw,masked,hidden,description,environment_scope)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT(project_id,key,environment_scope) DO NOTHING RETURNING id")
            .bind(project).bind(&row.key).bind(ciphertext).bind(row.variable_type).bind(row.protected).bind(row.raw)
            .bind(row.masked).bind(row.hidden).bind(row.description).bind(&row.environment_scope)
            .fetch_optional(&mut *tx).await?.with_context(|| format!("variable {} conflicts with a local record", index + 1))?;
        sqlx::query("INSERT INTO gitlab_ci_variable_imports(target_project,source_instance,source_project,variable_key,environment_scope,variable_id)
            VALUES($1,$2,$3,$4,$5,$6)").bind(project).bind(&options.source_instance).bind(options.source_project)
            .bind(row.key).bind(row.environment_scope).bind(id).execute(&mut *tx).await?;
        created += 1;
    }
    tx.commit().await?;
    println!("CI variables: {created} imported, {unchanged} previously imported.");
    Ok(())
}
