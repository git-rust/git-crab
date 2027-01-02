use super::{bad_request, issues, pipeline_create, refs::write};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    ci::{
        OverrideRole,
        secrets::{Key, Scope},
        valid_variable_key,
    },
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, header},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection};
use std::collections::HashSet;
use uuid::Uuid;

pub(crate) const POLICY_DENIAL: &str = "Insufficient permissions to set pipeline variables";

#[derive(Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Input {
    pub key: String,
    pub value: Option<String>,
    pub(crate) variable_type: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    pub raw: bool,
}

impl Input {
    pub(crate) fn downstream(key: String, value: Option<String>, raw: bool) -> Self {
        Self {
            key,
            value,
            variable_type: Some("env_var".into()),
            raw,
        }
    }

    pub(super) fn trigger_payload(value: String) -> Self {
        Self {
            key: "TRIGGER_PAYLOAD".into(),
            value: Some(value),
            variable_type: Some("file".into()),
            raw: true,
        }
    }
}

pub(crate) fn for_rules(inputs: &[Input]) -> std::collections::BTreeMap<String, String> {
    inputs
        .iter()
        .map(|item| (item.key.clone(), item.value.clone().unwrap_or_default()))
        .collect()
}

pub(crate) async fn validate(
    db: &mut PgConnection,
    project: Uuid,
    role: Permission,
    inputs: &mut [Input],
) -> WebResult<()> {
    if inputs.is_empty() {
        return Ok(());
    }
    // Updating the project policy must conflict with issuing an override.
    let policy: OverrideRole = sqlx::query_scalar(
        "SELECT pipeline_variable_role FROM forge_projects WHERE id=$1 FOR SHARE",
    )
    .bind(project)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    if !policy.allows(role) {
        return Err(bad_request(POLICY_DENIAL));
    }
    let mut keys = HashSet::new();
    for v in inputs {
        v.key = v.key.trim().to_owned();
        if !valid_variable_key(&v.key)
            || !keys.insert(v.key.clone())
            || !matches!(v.variable_type.as_deref(), None | Some("env_var" | "file"))
            || v.value.as_ref().is_some_and(|s| s.contains('\0'))
        {
            return Err(bad_request("Invalid or duplicate pipeline variable"));
        }
    }
    Ok(())
}

pub(crate) async fn save(
    key: &Key,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
    inputs: Vec<Input>,
) -> WebResult<()> {
    for v in inputs {
        let encrypted = v
            .value
            .as_deref()
            .map(|plain| key.seal(project, &v.key, Scope::Pipeline(pipeline), plain))
            .transpose()
            .map_err(internal)?;
        sqlx::query(
            "INSERT INTO ci_pipeline_variables(pipeline_id,key,encrypted_value,variable_type,raw)
                     VALUES($1,$2,$3,$4,$5)",
        )
        .bind(pipeline)
        .bind(v.key)
        .bind(encrypted)
        .bind(v.variable_type.as_deref().unwrap_or("env_var"))
        .bind(v.raw)
        .execute(&mut *db)
        .await
        .map_err(internal)?;
    }
    Ok(())
}

#[derive(FromRow)]
struct Stored {
    key: String,
    encrypted_value: Option<Vec<u8>>,
    variable_type: String,
    raw: bool,
}

async fn load(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
    include_history: bool,
) -> WebResult<Vec<Input>> {
    let rows: Vec<Stored> = sqlx::query_as(
        "SELECT v.key,v.encrypted_value,v.variable_type,v.raw FROM ci_pipeline_variables v
         JOIN ci_pipelines p ON p.id=v.pipeline_id
         WHERE p.id=$1 AND p.project_id=$2 AND ($3 OR NOT p.imported_history) ORDER BY v.id",
    )
    .bind(pipeline)
    .bind(project)
    .bind(include_history)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    rows.into_iter()
        .map(|v| {
            let value = v
                .encrypted_value
                .as_deref()
                .map(|sealed| {
                    app.ci_key
                        .open(project, &v.key, Scope::Pipeline(pipeline), sealed)
                })
                .transpose()
                .map_err(internal)?;
            Ok(Input {
                key: v.key,
                value,
                variable_type: Some(v.variable_type),
                raw: v.raw,
            })
        })
        .collect()
}

pub(crate) async fn for_execution(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
) -> WebResult<Vec<Input>> {
    load(app, db, project, pipeline, false).await
}

pub(super) async fn values(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
    runner: bool,
) -> WebResult<Vec<Value>> {
    Ok(load(app, db, project, pipeline, !runner).await?.into_iter().map(|v| {
        if runner {
            json!({"key":v.key,"value":v.value.unwrap_or_default(),"file":v.variable_type.as_deref()==Some("file"),
                "masked":false,"raw":v.raw,"public":false,"internal":false})
        } else {
            json!({"key":v.key,"value":v.value,"variable_type":v.variable_type,"raw":v.raw})
        }
    }).collect())
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, pipeline)): Path<(String, i64)>,
) -> WebResult<Response> {
    let (project, repo, token) = write::writable(&app, &headers, &id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(&app, &repo, &token).await?;
    let (author, branch, tag): (String, String, bool) =
        sqlx::query_as("SELECT actor,branch,tag FROM ci_pipelines WHERE id=$1 AND project_id=$2")
            .bind(pipeline)
            .bind(project.id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    if permission < Permission::Maintain
        && (repo.actor != author
            || !pipeline_create::ref_allowed(&repo, &branch, tag, permission).await?)
    {
        return Err(issues::forbidden());
    }
    let variables = values(&app, &mut tx, project.id, pipeline, false).await?;
    tx.commit().await.map_err(internal)?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(variables)).into_response())
}
