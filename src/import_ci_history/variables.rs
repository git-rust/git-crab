use super::{CiHistoryOptions, PipelineResult};
use crate::{
    ci::{
        secrets::{Key, Scope},
        valid_variable_key,
    },
    import_export,
    v4::pipeline_variables::{self, Input},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD_NO_PAD};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use std::{
    collections::BTreeSet,
    fs::File,
    io::Read,
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::Path,
};
use uuid::Uuid;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Snapshot {
    pub(super) project_id: i64,
    pub(super) partition_id: i64,
    pub(super) pipeline_id: i64,
    pub(super) sha: String,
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

#[derive(Deserialize)]
#[serde(untagged)]
pub(super) enum Entry {
    Parsed(Snapshot),
    // Only the typed snapshot is eligible for import. A diagnostic link
    // still requires both IDs even if the project or SHA is unreadable.
    Incomplete {
        partition_id: i64,
        pipeline_id: i64,
        #[serde(default, deserialize_with = "diagnostic_field")]
        project_id: Option<i64>,
        #[serde(default, deserialize_with = "diagnostic_field")]
        sha: Option<String>,
    },
    Invalid(serde::de::IgnoredAny),
}

fn diagnostic_field<'de, D, T>(input: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    // The untagged Entry already buffered the field. Keep other readable
    // diagnostics even when this field has an unexpected type.
    Ok(T::deserialize(input).ok())
}

pub(super) fn read(path: &Path) -> Result<Vec<Entry>> {
    const LIMIT: u64 = 8 * 1024 * 1024;
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .context("open historical CI variable snapshot")?;
    let meta = file.metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= LIMIT && meta.permissions().mode() & 0o077 == 0,
        "expected a private regular variable snapshot file up to 8 MiB"
    );
    let mut bytes = Vec::new();
    file.take(LIMIT + 1).read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() as u64 <= LIMIT,
        "variable snapshot exceeds 8 MiB"
    );
    serde_json::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("invalid historical variable snapshot"))
}

impl Snapshot {
    pub(super) fn valid(&self) -> bool {
        let mut keys = BTreeSet::new();
        self.variables.iter().all(|item| {
            valid_variable_key(&item.key)
                && keys.insert(item.key.as_str())
                && matches!(item.variable_type.as_str(), "env_var" | "file")
                && !item.value.contains('\0')
        })
    }

    pub(super) fn unchanged(
        &self,
        project: Uuid,
        instance: &str,
        key: &Key,
        previous: &[u8],
    ) -> Result<bool> {
        let fingerprint = STANDARD_NO_PAD.encode(import_export::fingerprint(self)?);
        let scope = Scope::PipelineImport {
            partition: self.partition_id,
            pipeline: self.pipeline_id,
        };
        Ok(key.open(project, instance, scope, previous)? == fingerprint)
    }
}

pub(super) async fn attach(
    db: &mut PgConnection,
    key: &Key,
    options: &CiHistoryOptions,
    project: Uuid,
    pipeline: &PipelineResult,
    snapshot: Snapshot,
) -> Result<()> {
    let fingerprint = STANDARD_NO_PAD.encode(import_export::fingerprint(&snapshot)?);
    let scope = Scope::PipelineImport {
        partition: snapshot.partition_id,
        pipeline: snapshot.pipeline_id,
    };
    let previous: Option<Vec<u8>> = sqlx::query_scalar(
        "SELECT encrypted_variable_snapshot FROM gitlab_ci_pipeline_imports
         WHERE source_instance=$1 AND source_project=$2 AND source_partition=$3 AND source_id=$4",
    )
    .bind(&options.source_instance)
    .bind(snapshot.project_id)
    .bind(snapshot.partition_id)
    .bind(snapshot.pipeline_id)
    .fetch_one(&mut *db)
    .await?;
    if let Some(previous) = previous {
        ensure!(
            key.open(project, &options.source_instance, scope, &previous)? == fingerprint,
            "historical variable snapshot changed"
        );
        return Ok(());
    }
    let id = pipeline
        .target_id
        .context("cannot attach variables to a removed pipeline")?;
    let existing: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM ci_pipeline_variables WHERE pipeline_id=$1)")
            .bind(id)
            .fetch_one(&mut *db)
            .await?;
    ensure!(
        !existing,
        "historical pipeline already has variables outside this snapshot"
    );

    let encrypted = key.seal(project, &options.source_instance, scope, &fingerprint)?;
    let inputs = snapshot
        .variables
        .into_iter()
        .map(|item| Input {
            key: item.key,
            value: Some(item.value),
            variable_type: Some(item.variable_type),
            raw: item.raw,
        })
        .collect();
    pipeline_variables::save(key, db, project, id, inputs)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
    sqlx::query(
        "UPDATE gitlab_ci_pipeline_imports SET encrypted_variable_snapshot=$5
         WHERE source_instance=$1 AND source_project=$2 AND source_partition=$3 AND source_id=$4",
    )
    .bind(&options.source_instance)
    .bind(snapshot.project_id)
    .bind(snapshot.partition_id)
    .bind(snapshot.pipeline_id)
    .bind(encrypted)
    .execute(&mut *db)
    .await?;
    Ok(())
}
