use crate::{container_registry::valid_repository, import_export};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Repository {
    id: i64,
    project_id: i64,
    name: String,
    created_at: DateTime<Utc>,
}

pub(super) fn load(path: &Path, spec: &import_export::Options) -> Result<Vec<Repository>> {
    ensure!(
        std::fs::symlink_metadata(path)?.is_file(),
        "expected a regular registry repository inventory file"
    );
    let mut ids = BTreeSet::new();
    let mut names = BTreeSet::new();
    let mut records: Vec<Repository> = Vec::new();
    import_export::read_rows(path, |line, _| {
        let row: Repository = serde_json::from_slice(line)?;
        ensure!(
            row.project_id == spec.source_project,
            "registry repository has a different source project ID"
        );
        ensure!(
            (1..i64::MAX).contains(&row.id),
            "invalid registry repository ID"
        );
        ensure!(
            row.created_at.timestamp_subsec_nanos().is_multiple_of(1000),
            "registry repository creation time must have PostgreSQL microsecond precision"
        );
        ensure!(
            ids.insert(row.id),
            "duplicate registry repository ID {}",
            row.id
        );
        let full_path = if row.name.is_empty() {
            format!("{}/{}", spec.owner, spec.name)
        } else {
            ensure!(
                row.name.split('/').count() <= 2,
                "invalid relative registry repository name"
            );
            format!("{}/{}/{}", spec.owner, spec.name, row.name)
        };
        ensure!(
            valid_repository(&full_path),
            "invalid target registry repository path"
        );
        ensure!(
            names.insert(row.name.clone()),
            "duplicate registry repository name"
        );
        records.push(row);
        Ok(())
    })?;
    Ok(records)
}

#[derive(sqlx::FromRow)]
struct Local {
    id: i64,
    project_id: Uuid,
    name: String,
    created_at: DateTime<Utc>,
}

pub(super) async fn apply(
    db: &mut PgConnection,
    project: Uuid,
    records: Vec<Repository>,
) -> Result<Value> {
    let active: bool =
        sqlx::query_scalar("SELECT deletion_marked_at IS NULL FROM forge_projects WHERE id=$1")
            .bind(project)
            .fetch_one(&mut *db)
            .await?;
    ensure!(
        active,
        "cannot import inventory into a project pending deletion"
    );
    if records.is_empty() {
        return Ok(json!({"source":0,"matched":0,"inserted":0}));
    }
    // Ordinary grant registration acquires its table write lock before evaluating DEFAULT IDs.
    sqlx::query("LOCK TABLE container_registry_repositories IN SHARE ROW EXCLUSIVE MODE")
        .execute(&mut *db)
        .await?;
    let ids: Vec<_> = records.iter().map(|row| row.id).collect();
    let names: Vec<_> = records.iter().map(|row| row.name.as_str()).collect();
    let installed: Vec<Local> = sqlx::query_as(
        "SELECT id,project_id,name,created_at FROM container_registry_repositories
         WHERE id=ANY($1) OR (project_id=$2 AND name=ANY($3))",
    )
    .bind(ids)
    .bind(project)
    .bind(names)
    .fetch_all(&mut *db)
    .await?;
    let by_id: BTreeMap<_, _> = installed.iter().map(|row| (row.id, row)).collect();
    let target_names: BTreeSet<_> = installed
        .iter()
        .filter(|row| row.project_id == project)
        .map(|row| row.name.as_str())
        .collect();
    let source = records.len();
    let mut ids = Vec::new();
    let mut names = Vec::new();
    let mut created = Vec::new();
    for row in records {
        if let Some(local) = by_id.get(&row.id) {
            ensure!(
                local.project_id == project
                    && local.name == row.name
                    && local.created_at == row.created_at,
                "registry repository ID {} conflicts with the target inventory",
                row.id
            );
        } else {
            ensure!(
                !target_names.contains(row.name.as_str()),
                "target registry repository name already has a different ID"
            );
            ids.push(row.id);
            names.push(row.name);
            created.push(row.created_at);
        }
    }

    let inserted = ids.len();
    if inserted != 0 {
        sqlx::query(
            "INSERT INTO container_registry_repositories(project_id,id,name,created_at)
             OVERRIDING SYSTEM VALUE
             SELECT $1,entry.id,entry.name,entry.created_at
             FROM unnest($2::bigint[],$3::text[],$4::timestamptz[]) AS entry(id,name,created_at)",
        )
        .bind(project)
        .bind(ids)
        .bind(names)
        .bind(created)
        .execute(&mut *db)
        .await?;
        advance_sequence(db).await?;
    }
    Ok(json!({"source":source,"matched":source-inserted,"inserted":inserted}))
}

async fn advance_sequence(db: &mut PgConnection) -> Result<()> {
    let largest: i64 = sqlx::query_scalar("SELECT max(id) FROM container_registry_repositories")
        .fetch_one(&mut *db)
        .await?;
    let (last, called): (i64, bool) =
        sqlx::query_as("SELECT last_value,is_called FROM container_registry_repositories_id_seq")
            .fetch_one(&mut *db)
            .await?;
    let current_next = last
        .checked_add(i64::from(called))
        .context("registry repository IDs exhausted")?;
    let required = largest
        .checked_add(1)
        .context("registry repository IDs exhausted")?;
    if required > current_next {
        sqlx::query(&format!(
            "ALTER SEQUENCE container_registry_repositories_id_seq RESTART WITH {required}"
        ))
        .execute(db)
        .await?;
    }
    Ok(())
}
