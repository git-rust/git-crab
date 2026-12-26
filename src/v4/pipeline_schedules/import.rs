use super::{PROJECT_LIMIT, inputs, issues, load, next_run, validate_ref, variables};
use crate::{
    access::{Permission, WebError},
    backup,
    ci::secrets::{Key, Scope},
    import_export::{self, fingerprint, records, validate_source_instance},
    repository::Repo,
};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD_NO_PAD};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::PgPool;
use std::{collections::BTreeSet, path::PathBuf};

#[derive(clap::Args)]
pub struct ScheduleOptions {
    #[command(flatten)]
    export: import_export::Options,
    /// Stable identifier for the source GitLab instance.
    #[arg(long)]
    source_instance: String,
    /// TSV mapping numeric source users to existing local usernames.
    #[arg(long)]
    users: PathBuf,
    #[arg(long, env = "FORGE_REPOS", default_value = "repositories")]
    repos: PathBuf,
    /// Keep numeric GitLab schedule IDs on an offline target.
    #[arg(long)]
    preserve_source_ids: bool,
}

impl ScheduleOptions {
    pub(crate) fn preserves_ids(&self) -> bool {
        self.preserve_source_ids
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    project_id: i64,
    id: i64,
    owner_id: i64,
    description: String,
    #[serde(rename = "ref")]
    reference: String,
    cron: String,
    cron_timezone: String,
    active: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    inputs: Vec<inputs::Entry>,
    variables: Vec<Variable>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Variable {
    key: String,
    value: String,
    variable_type: String,
    raw: bool,
}

fn web_error(error: WebError) -> anyhow::Error {
    anyhow::anyhow!(error.1)
}

pub async fn run(db: &PgPool, options: ScheduleOptions) -> Result<()> {
    validate_source_instance(&options.source_instance)?;
    let users = records::users(&options.users)?;
    let mut batch = Vec::new();
    let mut ids = BTreeSet::new();
    import_export::read_rows(&options.export.source, |line, _| {
        let row: Snapshot = serde_json::from_slice(line).map_err(|error| {
            anyhow::anyhow!("invalid schedule snapshot at column {}", error.column())
        })?;
        ensure!(
            row.project_id == options.export.source_project,
            "schedule belongs to another source project"
        );
        ensure!(
            row.id > 0 && (!options.preserve_source_ids || row.id < i64::MAX) && ids.insert(row.id),
            "invalid or duplicate schedule ID"
        );
        ensure!(
            batch.len() < PROJECT_LIMIT as usize,
            "snapshot exceeds the project schedule limit"
        );
        ensure!(
            row.updated_at >= row.created_at,
            "invalid schedule timestamps"
        );
        ensure!(
            super::qualified_ref(&row.reference).is_some(),
            "schedule requires a full branch or tag ref"
        );
        ensure!(
            row.variables.iter().all(|variable| !variable.raw),
            "raw schedule variables are unsupported"
        );
        issues::validate_text(&row.description, 255, true).map_err(web_error)?;
        let owner = records::actor(&users, row.owner_id)?.username;
        batch.push((row, owner));
        Ok(())
    })?;

    let _storage = backup::lock_storage(&options.repos)?;
    let key = Key::load(&options.repos, db).await?;
    let mut tx = db.begin().await?;
    if options.preserve_source_ids {
        sqlx::query("LOCK TABLE ci_pipeline_schedules IN SHARE ROW EXCLUSIVE MODE")
            .execute(&mut *tx)
            .await?;
    }
    let project = options.export.target(&mut tx).await?;
    let foreign: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM gitlab_ci_schedule_imports
          WHERE target_project=$1 AND (source_instance<>$2 OR source_project<>$3))",
    )
    .bind(project)
    .bind(&options.source_instance)
    .bind(options.export.source_project)
    .fetch_one(&mut *tx)
    .await?;
    ensure!(
        !foreign,
        "target schedules were already imported from another source project"
    );
    let mut count: i64 =
        sqlx::query_scalar("SELECT count(*) FROM ci_pipeline_schedules WHERE project_id=$1")
            .bind(project)
            .fetch_one(&mut *tx)
            .await?;
    let repo_path = options.repos.join(format!("{project}.git"));
    ensure!(repo_path.is_dir(), "target repository is missing");
    let mut output = Vec::new();
    for (row, owner) in batch {
        let signature = STANDARD_NO_PAD.encode(fingerprint(&(&row, &owner))?);
        let previous: Option<(Option<i64>, Vec<u8>)> = sqlx::query_as(
            "SELECT schedule_id,encrypted_fingerprint FROM gitlab_ci_schedule_imports
             WHERE target_project=$1 AND source_instance=$2 AND source_project=$3 AND source_schedule=$4",
        )
        .bind(project)
        .bind(&options.source_instance)
        .bind(row.project_id)
        .bind(row.id)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some((id, previous)) = previous {
            let id = id.context("imported target schedule was deleted")?;
            ensure!(
                !options.preserve_source_ids || row.id == id,
                "source schedule {} was previously imported with target ID {id}",
                row.id
            );
            ensure!(
                key.open(project, "", Scope::ScheduleImport(id), &previous)? == signature,
                "source schedule {} or its owner mapping changed since import",
                row.id
            );
            output.push(json!({"source_schedule":row.id,"schedule_id":id,"source_active":row.active,"action":"unchanged"}));
            continue;
        }
        ensure!(
            count < PROJECT_LIMIT,
            "target project schedule limit reached"
        );
        let permission =
            crate::push_access::lock_level(&mut tx, project, &owner, Permission::Manage)
                .await
                .map_err(web_error)
                .with_context(|| format!("invalid mapped owner for source schedule {}", row.id))?;
        let repo = Repo::for_import(project, repo_path.clone(), owner);
        let reference = validate_ref(&repo, &row.reference, permission)
            .await
            .map_err(web_error)?;
        if !row.variables.is_empty() {
            variables::may_set(&mut tx, project, permission)
                .await
                .map_err(web_error)?;
        }
        let next = next_run(&row.cron, &row.cron_timezone, Utc::now()).map_err(web_error)?;
        let id: i64 = sqlx::query_scalar(
            "INSERT INTO ci_pipeline_schedules(id,project_id,owner,description,reference,cron,cron_timezone,active,next_run_at,created_at,updated_at)
             OVERRIDING SYSTEM VALUE
             VALUES(coalesce($10,nextval('ci_pipeline_schedules_id_seq')),$1,$2,$3,$4,$5,$6,false,$7,$8,$9)
             RETURNING id",
        )
        .bind(project).bind(&repo.actor).bind(&row.description).bind(reference)
        .bind(row.cron.trim()).bind(&row.cron_timezone).bind(next).bind(row.created_at).bind(row.updated_at)
        .bind(options.preserve_source_ids.then_some(row.id))
        .fetch_one(&mut *tx).await.with_context(|| format!("create target schedule for source ID {}", row.id))?;
        if !row.inputs.is_empty() {
            let schedule = load(&mut *tx, project, id, false)
                .await
                .map_err(web_error)?;
            let changes = row
                .inputs
                .into_iter()
                .map(|input| inputs::Change {
                    name: input.name,
                    value: Some(input.value),
                    destroy: false,
                })
                .collect();
            inputs::save(&key, &mut tx, project, &schedule, Some(changes), true)
                .await
                .map_err(web_error)?;
        }
        for variable in row.variables {
            let variable = variables::Create {
                key: variable.key,
                value: variable.value,
                variable_type: Some(variable.variable_type),
            };
            ensure!(
                variables::insert(&key, &mut tx, project, id, &variable)
                    .await
                    .map_err(web_error)?
                    .is_some(),
                "duplicate schedule variable key"
            );
        }
        let encrypted = key.seal(project, "", Scope::ScheduleImport(id), &signature)?;
        sqlx::query("INSERT INTO gitlab_ci_schedule_imports(target_project,source_instance,source_project,source_schedule,source_active,schedule_id,encrypted_fingerprint)
                     VALUES($1,$2,$3,$4,$5,$6,$7)")
            .bind(project).bind(&options.source_instance).bind(row.project_id).bind(row.id)
            .bind(row.active).bind(id).bind(encrypted).execute(&mut *tx).await?;
        count += 1;
        output.push(json!({"source_schedule":row.id,"schedule_id":id,"source_active":row.active,"action":"created"}));
    }
    if let Some(&largest) = ids.last().filter(|_| options.preserve_source_ids) {
        records::advance_identity_sequence(&mut tx, "ci_pipeline_schedules_id_seq", largest)
            .await?;
    }
    tx.commit().await?;
    println!("{}", json!({"schedules":output}));
    Ok(())
}
