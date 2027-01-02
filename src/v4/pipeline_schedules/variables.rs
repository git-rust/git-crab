use super::{SaveError, Schedule, bad_request, issues, load, pipeline_create, validate_ref, write};
use crate::{
    App,
    access::{self, Permission, WebResult, internal, missing},
    ci::{
        OverrideRole,
        secrets::{Key, Scope},
        valid_variable_key,
    },
    v4::{input::Input, pipeline_variables},
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode, header},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection};
use std::collections::HashSet;
use uuid::Uuid;

#[derive(FromRow)]
struct Variable {
    id: i64,
    schedule_id: i64,
    key: String,
    encrypted_value: Vec<u8>,
    variable_type: String,
}

impl Variable {
    fn plain(&self, app: &App, project: Uuid) -> WebResult<String> {
        app.ci_key
            .open(
                project,
                &self.key,
                Scope::Schedule(self.schedule_id),
                &self.encrypted_value,
            )
            .map_err(internal)
    }

    fn value(&self, app: &App, project: Uuid) -> WebResult<Value> {
        Ok(
            json!({"key":self.key,"value":self.plain(app, project)?,"variable_type":self.variable_type,"raw":false}),
        )
    }
}

#[derive(Deserialize)]
pub(in crate::v4) struct Create {
    pub(in crate::v4) key: String,
    pub(in crate::v4) value: String,
    pub(in crate::v4) variable_type: Option<String>,
}

pub(in crate::v4) struct Change {
    pub(in crate::v4) id: Option<i64>,
    pub(in crate::v4) fields: Create,
    pub(in crate::v4) destroy: bool,
}

pub(in crate::v4) struct StoredVariable {
    pub(in crate::v4) id: i64,
    pub(in crate::v4) key: String,
    pub(in crate::v4) value: String,
    pub(in crate::v4) variable_type: String,
}

#[derive(Deserialize)]
pub(super) struct Edit {
    value: Option<String>,
    variable_type: Option<String>,
}

fn validate(key: &str, value: &str, kind: &str) -> WebResult<()> {
    if !valid_variable_key(key) || value.contains('\0') || !matches!(kind, "env_var" | "file") {
        return Err(bad_request("Invalid pipeline schedule variable"));
    }
    Ok(())
}

pub(super) fn can_read(schedule: &Schedule, actor: &str, role: Permission) -> bool {
    role >= Permission::Maintain || (role >= Permission::Write && schedule.owner == actor)
}

pub(super) async fn may_set(
    db: &mut PgConnection,
    project: Uuid,
    role: Permission,
) -> WebResult<()> {
    let policy: OverrideRole = sqlx::query_scalar(
        "SELECT pipeline_variable_role FROM forge_projects WHERE id=$1 FOR SHARE",
    )
    .bind(project)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    if !policy.allows(role) {
        return Err(issues::forbidden());
    }
    Ok(())
}

pub(super) fn private(value: Value) -> ([(header::HeaderName, &'static str); 1], Json<Value>) {
    ([(header::CACHE_CONTROL, "no-store")], Json(value))
}

async fn by_key(db: &mut PgConnection, number: i64, key: &str) -> WebResult<Variable> {
    sqlx::query_as("SELECT * FROM ci_pipeline_schedule_variables WHERE schedule_id=$1 AND key=$2")
        .bind(number)
        .bind(key)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn all(db: &mut PgConnection, number: i64) -> WebResult<Vec<Variable>> {
    sqlx::query_as("SELECT * FROM ci_pipeline_schedule_variables WHERE schedule_id=$1 ORDER BY id")
        .bind(number)
        .fetch_all(db)
        .await
        .map_err(internal)
}

pub(super) async fn details(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
) -> WebResult<Vec<Value>> {
    all(db, number)
        .await?
        .into_iter()
        .map(|v| v.value(app, project))
        .collect()
}

pub(super) async fn stored(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
) -> WebResult<Vec<StoredVariable>> {
    all(db, number)
        .await?
        .into_iter()
        .map(|row| {
            let value = row.plain(app, project)?;
            Ok(StoredVariable {
                id: row.id,
                key: row.key,
                value,
                variable_type: row.variable_type,
            })
        })
        .collect()
}

pub(super) async fn apply_changes(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
    changes: Vec<Change>,
) -> Result<(), SaveError> {
    let keys = sqlx::query_scalar::<_, String>(
        "SELECT key FROM ci_pipeline_schedule_variables WHERE schedule_id=$1",
    )
    .bind(number)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?
    .into_iter()
    .collect::<HashSet<_>>();
    let duplicate = |key| {
        if keys.contains(&key) {
            SaveError::ExistingVariableKey
        } else {
            SaveError::DuplicateVariable(key)
        }
    };
    for change in changes {
        let Some(id) = change.id else {
            if !change.destroy
                && insert(&app.ci_key, db, project, number, &change.fields)
                    .await?
                    .is_none()
            {
                return Err(duplicate(change.fields.key));
            }
            continue;
        };
        let existing: Option<i64> = sqlx::query_scalar(
            "SELECT id FROM ci_pipeline_schedule_variables WHERE schedule_id=$1 AND id=$2",
        )
        .bind(number)
        .bind(id)
        .fetch_optional(&mut *db)
        .await
        .map_err(internal)?;
        if existing.is_none() {
            return Err(missing().into());
        }
        if change.destroy {
            sqlx::query(
                "DELETE FROM ci_pipeline_schedule_variables WHERE schedule_id=$1 AND id=$2",
            )
            .bind(number)
            .bind(id)
            .execute(&mut *db)
            .await
            .map_err(internal)?;
            continue;
        }
        let input = change.fields;
        let kind = input.variable_type.as_deref().unwrap_or("env_var");
        validate(&input.key, &input.value, kind)?;
        let sealed = app
            .ci_key
            .seal(project, &input.key, Scope::Schedule(number), &input.value)
            .map_err(internal)?;
        let changed = sqlx::query(
            "UPDATE ci_pipeline_schedule_variables SET key=$3, encrypted_value=$4, variable_type=$5
             WHERE schedule_id=$1 AND id=$2 AND NOT EXISTS (
                SELECT FROM ci_pipeline_schedule_variables WHERE schedule_id=$1 AND key=$3 AND id<>$2
             )",
        ).bind(number).bind(id).bind(&input.key).bind(sealed).bind(kind)
            .execute(&mut *db).await.map_err(internal)?;
        if changed.rows_affected() != 1 {
            return Err(duplicate(input.key));
        }
    }
    Ok(())
}

pub(super) async fn for_rules(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
) -> WebResult<std::collections::BTreeMap<String, String>> {
    all(db, number)
        .await?
        .into_iter()
        .map(|row| {
            let value = row.plain(app, project)?;
            Ok((row.key, value))
        })
        .collect()
}

async fn current(db: &mut PgConnection, project: Uuid, schedule: i64) -> WebResult<Vec<Variable>> {
    sqlx::query_as(
        "SELECT v.* FROM ci_pipeline_schedule_variables v JOIN ci_pipeline_schedules s ON s.id=v.schedule_id
         WHERE s.id=$1 AND s.project_id=$2 ORDER BY v.id",
    ).bind(schedule).bind(project).fetch_all(db).await.map_err(internal)
}

pub(crate) async fn for_bridge(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    schedule: i64,
) -> WebResult<Vec<pipeline_variables::Input>> {
    current(db, project, schedule)
        .await?
        .into_iter()
        .map(|row| {
            let value = row.plain(app, project)?;
            Ok(pipeline_variables::Input {
                key: row.key,
                value: Some(value),
                variable_type: Some(row.variable_type),
                raw: false,
            })
        })
        .collect()
}

pub(in crate::v4) async fn for_runner(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    schedule: i64,
) -> WebResult<Vec<Value>> {
    // CE reads current values when a Runner requests the job.
    current(db, project, schedule)
        .await?
        .into_iter()
        .map(|v| {
            Ok(
                json!({"key":v.key,"value":v.plain(app, project)?,"file":v.variable_type=="file",
        "masked":false,"raw":false,"public":false,"internal":false}),
            )
        })
        .collect()
}

pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number, key)): Path<(String, i64, String)>,
) -> WebResult<impl axum::response::IntoResponse> {
    let (actor, digest) = access::authenticated_v4(&app.db, &headers).await?;
    let project = crate::v4::find(&app, &actor, &id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let role = crate::push_access::lock_membership(
        &mut tx,
        project.id,
        &actor,
        Permission::from_role(&project.role)?,
    )
    .await?;
    access::lock_token(&mut tx, &actor, &digest).await?;
    let schedule = load(&mut *tx, project.id, number, true).await?;
    if !can_read(&schedule, &actor, role) {
        return Err(issues::forbidden());
    }
    let value = by_key(&mut tx, number, &key)
        .await?
        .value(&app, project.id)?;
    tx.commit().await.map_err(internal)?;
    Ok(private(value))
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
    Input(input): Input<Create>,
) -> WebResult<impl axum::response::IntoResponse> {
    let (project, repo, digest) = write::writable(&app, &headers, &id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(&app, &repo, &digest).await?;
    let schedule = load(&mut *tx, project.id, number, true).await?;
    may_set(&mut tx, project.id, permission).await?;
    if schedule.owner != repo.actor {
        return Err(issues::forbidden());
    }
    validate_ref(&repo, &schedule.reference, permission).await?;
    let kind = insert(&app.ci_key, &mut tx, project.id, number, &input)
        .await?
        .ok_or_else(|| bad_request("Key has already been taken"))?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        private(json!({"key":input.key,"value":input.value,"variable_type":kind,"raw":false})),
    ))
}

pub(super) async fn insert<'a>(
    key: &Key,
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
    input: &'a Create,
) -> WebResult<Option<&'a str>> {
    let kind = input.variable_type.as_deref().unwrap_or("env_var");
    validate(&input.key, &input.value, kind)?;
    let sealed = key
        .seal(project, &input.key, Scope::Schedule(number), &input.value)
        .map_err(internal)?;
    let result = sqlx::query(
        "INSERT INTO ci_pipeline_schedule_variables(schedule_id,key,encrypted_value,variable_type) VALUES($1,$2,$3,$4)
         ON CONFLICT(schedule_id,key) DO NOTHING",
    ).bind(number).bind(&input.key).bind(sealed).bind(kind).execute(db).await.map_err(internal)?;
    Ok((result.rows_affected() == 1).then_some(kind))
}

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number, key)): Path<(String, i64, String)>,
    Input(input): Input<Edit>,
) -> WebResult<impl axum::response::IntoResponse> {
    let (project, repo, digest) = write::writable(&app, &headers, &id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(&app, &repo, &digest).await?;
    let schedule = load(&mut *tx, project.id, number, true).await?;
    may_set(&mut tx, project.id, permission).await?;
    if schedule.owner != repo.actor {
        return Err(issues::forbidden());
    }
    validate_ref(&repo, &schedule.reference, permission).await?;
    let mut variable = by_key(&mut tx, number, &key).await?;
    let value = match input.value {
        Some(value) => value,
        None => variable.plain(&app, project.id)?,
    };
    variable.variable_type = input.variable_type.unwrap_or(variable.variable_type);
    validate(&key, &value, &variable.variable_type)?;
    let sealed = app
        .ci_key
        .seal(project.id, &key, Scope::Schedule(number), &value)
        .map_err(internal)?;
    sqlx::query("UPDATE ci_pipeline_schedule_variables SET encrypted_value=$3,variable_type=$4 WHERE schedule_id=$1 AND key=$2")
        .bind(number).bind(&key).bind(sealed).bind(&variable.variable_type).execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(private(
        json!({"key":key,"value":value,"variable_type":variable.variable_type,"raw":false}),
    ))
}

pub(super) async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number, key)): Path<(String, i64, String)>,
) -> WebResult<impl axum::response::IntoResponse> {
    let (project, repo, digest) = write::writable(&app, &headers, &id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(&app, &repo, &digest).await?;
    let schedule = load(&mut *tx, project.id, number, true).await?;
    may_set(&mut tx, project.id, permission).await?;
    if !can_read(&schedule, &repo.actor, permission) {
        return Err(issues::forbidden());
    }
    let removed: Variable = sqlx::query_as(
        "DELETE FROM ci_pipeline_schedule_variables WHERE schedule_id=$1 AND key=$2 RETURNING *",
    )
    .bind(number)
    .bind(&key)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let value = removed.value(&app, project.id)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::ACCEPTED, private(value)))
}
