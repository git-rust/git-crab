use super::{Action, authorized, strategies::Strategy};
use crate::{
    App,
    access::{WebError, WebResult, internal},
    v4::{
        Pagination, bad_request,
        input::{NestedInput, WriteResult},
        issues, parameter_error,
    },
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use serde::Deserialize;
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/feature_flags", get(list).post(create))
        .route(
            "/projects/{id}/feature_flags/{name}",
            get(detail).put(update).delete(remove),
        )
}

// Fetch each flag and its current audience in a single snapshot. Never cache
// a copy of the external IDs on the strategy when the user list changes.
const ENTITY: &str = "SELECT jsonb_build_object(
    'name',f.name,'description',f.description,'active',f.active,
    'created_at',f.created_at,'updated_at',f.updated_at,'version','new_version_flag',
    'scopes','[]'::jsonb,
    'strategies',coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'id',s.id,'name',s.name,'parameters',s.parameters,
            'user_list',CASE WHEN l.id IS NOT NULL THEN jsonb_build_object(
                'id',l.id,'iid',l.iid,'name',l.name,'user_xids',l.user_xids) END,
            'scopes',coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                    'id',e.id,'environment_scope',e.environment_scope) ORDER BY e.id)
                FROM feature_flag_scopes e WHERE e.strategy_id=s.id
            ),'[]'::jsonb)
        ) ORDER BY s.id)
        FROM feature_flag_strategies s
        LEFT JOIN feature_flag_user_lists l ON l.id=s.user_list_id AND l.project_id=s.project_id
        WHERE s.flag_id=f.id
    ),'[]'::jsonb)
) FROM project_feature_flags f WHERE f.project_id=$1";

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    pagination: Pagination,
    scope: Option<String>,
}

async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WriteResult<Response> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Read).await?;
    let page = q.pagination.validate()?;
    let active = match q.scope.as_deref() {
        None => None,
        Some("enabled") => Some(true),
        Some("disabled") => Some(false),
        Some(_) => return Err(parameter_error("scope does not have a valid value").into()),
    };
    const FILTER: &str = "AND ($2::boolean IS NULL OR f.active=$2)";
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM project_feature_flags f WHERE f.project_id=$1 {FILTER}"
    ))
    .bind(project.id)
    .bind(active)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Value> = sqlx::query_scalar(&format!(
        "{ENTITY} {FILTER} ORDER BY f.name LIMIT $3 OFFSET $4"
    ))
    .bind(project.id)
    .bind(active)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(page.response(&app.origin, &uri, rows, total as u64)?)
}

async fn get_flag(db: &mut PgConnection, project: Uuid, name: &str) -> WebResult<Value> {
    sqlx::query_scalar(&format!("{ENTITY} AND f.name=$2"))
        .bind(project)
        .bind(name)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(issues::item_missing)
}

async fn detail(
    State(app): State<App>,
    Path((id, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Read).await?;
    let row = get_flag(&mut tx, project.id, &name).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row))
}

#[derive(Deserialize)]
struct Changes {
    name: Option<String>,
    #[serde(default, deserialize_with = "crate::v4::present")]
    description: Option<Option<String>>,
    version: Option<String>,
    #[serde(default, deserialize_with = "crate::v4::optional_boolean")]
    active: Option<bool>,
    strategies: Option<Vec<Strategy>>,
}

impl Changes {
    fn validate(&self) -> WebResult<()> {
        if let Some(name) = &self.name
            && (!(2..=63).contains(&name.len())
                || !name.as_bytes()[0].is_ascii_lowercase()
                || !name.bytes().all(|b| {
                    b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'-' | b'_')
                })
                || name.ends_with(['-', '_']))
        {
            return Err(bad_request("Invalid feature flag name"));
        }
        if self
            .description
            .as_ref()
            .and_then(Option::as_deref)
            .is_some_and(|s| s.chars().count() > 255 || s.contains('\0'))
        {
            return Err(bad_request("Invalid feature flag description"));
        }
        Ok(())
    }
}

fn save_error(error: sqlx::Error) -> WebError {
    match error {
        sqlx::Error::Database(err) if err.is_unique_violation() => {
            bad_request("Name has already been taken")
        }
        error => internal(error),
    }
}

async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    NestedInput(input): NestedInput<Changes>,
) -> WriteResult<(StatusCode, Json<Value>)> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Manage).await?;
    input.validate()?;
    let name = input
        .name
        .ok_or_else(|| parameter_error("name is missing"))?;
    if input
        .version
        .as_deref()
        .is_some_and(|v| v != "new_version_flag")
    {
        return Err(bad_request("Version is invalid").into());
    }
    let flag: i64 = sqlx::query_scalar(
        "INSERT INTO project_feature_flags(project_id,name,description,active)
         VALUES($1,$2,$3,$4) RETURNING id",
    )
    .bind(project.id)
    .bind(&name)
    .bind(input.description.flatten())
    .bind(input.active.unwrap_or(true))
    .fetch_one(&mut *tx)
    .await
    .map_err(save_error)?;
    for strategy in input.strategies.unwrap_or_default() {
        strategy.save(&mut tx, project.id, flag).await?;
    }
    let row = get_flag(&mut tx, project.id, &name).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row)))
}

async fn update(
    State(app): State<App>,
    Path((id, name)): Path<(String, String)>,
    headers: HeaderMap,
    NestedInput(input): NestedInput<Changes>,
) -> WebResult<Json<Value>> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Manage).await?;
    input.validate()?;
    // The parent row serializes all changes to its strategies and scopes.
    let flag: i64 = sqlx::query_scalar(
        "UPDATE project_feature_flags SET name=coalesce($3,name),
         description=CASE WHEN $4 THEN $5 ELSE description END,active=coalesce($6,active),
         updated_at=CASE WHEN name<>$3 OR ($4 AND description IS DISTINCT FROM $5)
                         OR active<>$6 OR $7 THEN now() ELSE updated_at END
         WHERE project_id=$1 AND name=$2 RETURNING id",
    )
    .bind(project.id)
    .bind(&name)
    .bind(&input.name)
    .bind(input.description.is_some())
    .bind(input.description.flatten())
    .bind(input.active)
    .bind(input.strategies.is_some())
    .fetch_optional(&mut *tx)
    .await
    .map_err(save_error)?
    .ok_or_else(issues::item_missing)?;
    for strategy in input.strategies.unwrap_or_default() {
        strategy.save(&mut tx, project.id, flag).await?;
    }
    let row = get_flag(&mut tx, project.id, input.name.as_deref().unwrap_or(&name)).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row))
}

async fn remove(
    State(app): State<App>,
    Path((id, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Manage).await?;
    let row = sqlx::query_scalar(&format!("{ENTITY} AND f.name=$2 FOR UPDATE OF f"))
        .bind(project.id)
        .bind(&name)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(issues::item_missing)?;
    sqlx::query("DELETE FROM project_feature_flags WHERE project_id=$1 AND name=$2")
        .bind(project.id)
        .bind(name)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row))
}
