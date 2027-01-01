mod expiry;
mod registry;

use crate::{
    ci::OverrideRole, import_export, package_policy::Level,
    v4::ci_visibility::Level as ContainerLevel,
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool};
use std::{
    fs,
    path::{Path, PathBuf},
};
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct ProjectPolicyOptions {
    #[command(flatten)]
    target: import_export::Options,
    /// Optional GET /api/v4/projects/:id from the frozen source. Includes the independent packages_enabled flag.
    #[arg(long)]
    project_api: Option<PathBuf>,
    /// Trusted NDJSON inventory of CE Rails container repositories for the source project.
    #[arg(long)]
    registry_repositories: Option<PathBuf>,
    /// Retain the source's disabled container expiration policy as read-only project metadata.
    #[arg(long)]
    retain_disabled_container_expiration_policy: bool,
    /// Print the changes and roll the transaction back.
    #[arg(long)]
    dry_run: bool,
}

impl ProjectPolicyOptions {
    pub(crate) fn read_only(&self) -> bool {
        self.dry_run
    }
}

#[derive(Clone, Default, Serialize, Deserialize, sqlx::FromRow)]
pub(crate) struct Fields {
    #[serde(rename = "package_registry_access_level")]
    package_registry_level: Option<Level>,
    container_registry_access_level: Option<ContainerLevel>,
    #[serde(rename = "ci_pipeline_variables_minimum_override_role")]
    pipeline_variable_role: Option<OverrideRole>,
    packages_enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    lfs_enabled: Option<bool>,
}
#[derive(Deserialize)]
struct Details {
    id: i64,
    container_expiration_policy: Option<Value>,
    #[serde(flatten)]
    fields: Fields,
}
#[derive(Deserialize)]
struct Feature {
    project_id: Option<i64>,
    package_registry_access_level: Option<i64>,
    container_registry_access_level: Option<i64>,
}
#[derive(Deserialize)]
struct Ci {
    project_id: Option<i64>,
    pipeline_variables_minimum_override_role: Option<OverrideRole>,
}

fn combine<T: Copy + Eq>(a: Option<T>, b: Option<T>, label: &str) -> Result<Option<T>> {
    ensure!(
        a.zip(b).is_none_or(|(a, b)| a == b),
        "source policy disagrees for {label}"
    );
    Ok(a.or(b))
}

fn relation<T: serde::de::DeserializeOwned>(dir: &Path, name: &str) -> Result<Option<T>> {
    let path = dir.join(name);
    if !path.try_exists()? {
        return Ok(None);
    }
    let mut row = None;
    import_export::read_rows(&path, |line, _| {
        let item: Option<T> = serde_json::from_slice(line)?;
        if item.is_some() {
            ensure!(row.is_none(), "duplicate {name} settings");
            row = item;
        }
        Ok(())
    })?;
    Ok(row)
}

fn read_details(api: Option<&Path>) -> Result<Option<Details>> {
    api.map(|path| -> Result<Details> {
        let meta = fs::symlink_metadata(path)?;
        ensure!(
            meta.is_file() && meta.len() <= 4 * 1024 * 1024,
            "expected a regular project API snapshot up to 4 MiB"
        );
        Ok(serde_json::from_slice(&fs::read(path)?)?)
    })
    .transpose()
}

pub(crate) fn load(dir: &Path, api: Option<&Path>, project: i64) -> Result<Fields> {
    load_fields(dir, read_details(api)?.as_ref(), project)
}

fn load_fields(dir: &Path, api: Option<&Details>, project: i64) -> Result<Fields> {
    let feature = relation::<Feature>(dir, "project_feature.ndjson")?;
    let ci = relation::<Ci>(dir, "ci_cd_settings.ndjson")?;
    let anchors = [
        feature.as_ref().and_then(|v| v.project_id),
        ci.as_ref().and_then(|v| v.project_id),
        api.map(|v| v.id),
    ];
    ensure!(
        anchors.iter().flatten().all(|id| *id == project),
        "exported project ID disagrees with --source-project"
    );
    if feature.is_some() || ci.is_some() || api.is_some() {
        ensure!(
            anchors.iter().any(Option::is_some),
            "source settings missing project identity; supply --project-api"
        );
    }
    let level = feature
        .as_ref()
        .and_then(|f| f.package_registry_access_level)
        .map(|v| Level::exported(v).context("unrecognized exported package registry level"))
        .transpose()?;
    let container_level = feature
        .and_then(|f| f.container_registry_access_level)
        .map(|level| match level {
            0 => Ok(ContainerLevel::Disabled),
            10 => Ok(ContainerLevel::Private),
            20 => Ok(ContainerLevel::Enabled),
            _ => anyhow::bail!("unrecognized exported container registry level"),
        })
        .transpose()?;
    let role = ci.and_then(|f| f.pipeline_variables_minimum_override_role);
    let saved = api.map(|a| a.fields.clone()).unwrap_or_default();
    Ok(Fields {
        package_registry_level: combine(
            level,
            saved.package_registry_level,
            "package_registry_access_level",
        )?,
        container_registry_access_level: combine(
            container_level,
            saved.container_registry_access_level,
            "container_registry_access_level",
        )?,
        pipeline_variable_role: combine(
            role,
            saved.pipeline_variable_role,
            "ci_pipeline_variables_minimum_override_role",
        )?,
        packages_enabled: saved.packages_enabled,
        lfs_enabled: saved.lfs_enabled,
    })
}

#[derive(sqlx::FromRow)]
struct Receipt {
    source_project: i64,
    container_expiration_policy: Option<Value>,
    #[sqlx(flatten)]
    fields: Fields,
}

async fn receipt(conn: &mut PgConnection, project: Uuid, source: i64) -> Result<Option<Receipt>> {
    let record: Option<Receipt> = sqlx::query_as(
        "SELECT source_project,package_registry_level,pipeline_variable_role,packages_enabled,
                lfs_enabled,container_registry_access_level,container_expiration_policy
         FROM gitlab_project_policy_imports WHERE target_project=$1",
    )
    .bind(project)
    .fetch_optional(conn)
    .await?;
    record
        .map(|row| {
            ensure!(
                source == row.source_project,
                "target already has a receipt for a different source project"
            );
            Ok(row)
        })
        .transpose()
}

pub(crate) async fn audit(
    conn: &mut PgConnection,
    project: Uuid,
    source: i64,
    wanted: &Fields,
) -> Result<Value> {
    let recorded = receipt(conn, project, source)
        .await?
        .map(|receipt| receipt.fields)
        .unwrap_or_default();
    let current: Fields = sqlx::query_as(
        "SELECT package_registry_level,pipeline_variable_role,packages_enabled,
        forge_lfs_enabled(id) AS lfs_enabled,container_registry_access_level FROM forge_projects WHERE id=$1",
    )
    .bind(project)
    .fetch_one(conn)
    .await?;
    let fields = serde_json::to_value(wanted)?;
    let receipts = serde_json::to_value(recorded)?;
    let local = serde_json::to_value(current)?;
    let mut report = json!({});
    for (name, value) in fields.as_object().context("expected policy fields")? {
        let state = if value.is_null() {
            "source_value_absent"
        } else if receipts[name].is_null() {
            "no_import_receipt"
        } else if receipts[name] != *value {
            "source_value_changed"
        } else if local[name] != *value {
            "local_value_changed"
        } else {
            "matched"
        };
        report[name] = json!({"source":value,"target":local[name],"status":state});
    }
    Ok(report)
}

pub(crate) async fn run(db: &PgPool, options: ProjectPolicyOptions) -> Result<()> {
    let spec = options.target;
    let api = read_details(options.project_api.as_deref())?;
    let wanted = load_fields(&spec.source, api.as_ref(), spec.source_project)?;
    let expiry = options
        .retain_disabled_container_expiration_policy
        .then(|| {
            expiry::load(
                &spec.source,
                api.as_ref()
                    .and_then(|details| details.container_expiration_policy.as_ref()),
                spec.source_project,
            )
        })
        .transpose()?;
    let registry_inventory = options
        .registry_repositories
        .as_deref()
        .map(|path| registry::load(path, &spec))
        .transpose()?;
    let mut tx = db.begin().await?;
    let project = spec.target(&mut tx).await?;
    let previous = receipt(&mut tx, project, spec.source_project).await?;
    let previous_expiry = previous
        .as_ref()
        .and_then(|row| row.container_expiration_policy.as_ref());
    ensure!(
        expiry
            .as_ref()
            .zip(previous_expiry)
            .is_none_or(|(new, saved)| new == saved),
        "previously retained container expiration policy differs"
    );
    let retained = expiry.is_some() && previous_expiry.is_none();
    let previous = previous.map(|row| row.fields).unwrap_or_default();
    combine(
        previous.package_registry_level,
        wanted.package_registry_level,
        "previously imported registry level",
    )?;
    combine(
        previous.container_registry_access_level,
        wanted.container_registry_access_level,
        "previously imported container registry level",
    )?;
    combine(
        previous.packages_enabled,
        wanted.packages_enabled,
        "previously imported packages_enabled",
    )?;
    combine(
        previous.pipeline_variable_role,
        wanted.pipeline_variable_role,
        "previously imported pipeline role",
    )?;
    // A registry feature level alone cannot tell whether legacy CE package access was switched off.
    let registry_known =
        wanted.packages_enabled.is_some() && wanted.package_registry_level.is_some();
    let enabled = wanted
        .packages_enabled
        .filter(|_| registry_known && previous.packages_enabled.is_none());
    combine(
        previous.lfs_enabled,
        wanted.lfs_enabled,
        "previously imported lfs_enabled",
    )?;
    let lfs = wanted
        .lfs_enabled
        .filter(|_| previous.lfs_enabled.is_none());
    let level = wanted
        .package_registry_level
        .filter(|_| registry_known && previous.package_registry_level.is_none());
    let container_level = wanted
        .container_registry_access_level
        .filter(|_| previous.container_registry_access_level.is_none());
    let role = wanted
        .pipeline_variable_role
        .filter(|_| previous.pipeline_variable_role.is_none());
    ensure!(
        registry_known
            || wanted.lfs_enabled.is_some()
            || wanted.container_registry_access_level.is_some()
            || wanted.pipeline_variable_role.is_some()
            || registry_inventory.is_some()
            || expiry.is_some(),
        "no complete supported policy in source; include GET /projects/:id with --project-api"
    );
    if registry_known
        || lfs.is_some()
        || wanted.pipeline_variable_role.is_some()
        || container_level.is_some()
    {
        sqlx::query("UPDATE forge_projects SET package_registry_level=coalesce($2,package_registry_level),packages_enabled=coalesce($3,packages_enabled),
        pipeline_variable_role=coalesce($4,pipeline_variable_role),container_registry_access_level=coalesce($5,container_registry_access_level),lfs_enabled=coalesce($6,lfs_enabled) WHERE id=$1")
            .bind(project).bind(level).bind(enabled).bind(role).bind(container_level).bind(lfs).execute(&mut *tx).await?;
    }
    sqlx::query("INSERT INTO gitlab_project_policy_imports(target_project,source_project,package_registry_level,packages_enabled,pipeline_variable_role,container_expiration_policy,container_registry_access_level,lfs_enabled)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(target_project) DO UPDATE SET
        lfs_enabled=coalesce(gitlab_project_policy_imports.lfs_enabled,EXCLUDED.lfs_enabled),
        package_registry_level=coalesce(gitlab_project_policy_imports.package_registry_level,EXCLUDED.package_registry_level),
        packages_enabled=coalesce(gitlab_project_policy_imports.packages_enabled,EXCLUDED.packages_enabled),
        pipeline_variable_role=coalesce(gitlab_project_policy_imports.pipeline_variable_role,EXCLUDED.pipeline_variable_role),
        container_expiration_policy=coalesce(gitlab_project_policy_imports.container_expiration_policy,EXCLUDED.container_expiration_policy),
        container_registry_access_level=coalesce(gitlab_project_policy_imports.container_registry_access_level,EXCLUDED.container_registry_access_level)")
        .bind(project).bind(spec.source_project).bind(level).bind(enabled).bind(role).bind(&expiry).bind(container_level).bind(lfs).execute(&mut *tx).await?;
    let fields = audit(&mut tx, project, spec.source_project, &wanted).await?;
    let mut report =
        json!({"source_project":spec.source_project,"dry_run":options.dry_run,"fields":fields});
    if expiry.is_some() {
        report["container_expiration_policy"] =
            json!({"status":if retained { "retained_disabled" } else { "matched" }});
    }
    if let Some(records) = registry_inventory {
        report["registry_repositories"] = registry::apply(&mut tx, project, records).await?;
    }
    if options.dry_run {
        tx.rollback().await?;
    } else {
        tx.commit().await?;
    }
    println!("{}", serde_json::to_string_pretty(&report)?);
    Ok(())
}
