use super::{Action, authorized};
use crate::{
    App,
    access::{WebError, WebResult, internal},
    v4::{
        Pagination, Project, bad_request,
        input::{Input, WriteError, WriteResult},
        issues,
    },
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashSet;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/feature_flags_user_lists",
            get(list).post(create),
        )
        .route(
            "/projects/{id}/feature_flags_user_lists/{iid}",
            get(detail).put(update).delete(remove),
        )
}

#[derive(sqlx::FromRow)]
struct UserList {
    id: i64,
    iid: i64,
    name: String,
    user_xids: String,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl UserList {
    fn value(&self, project: &Project) -> Value {
        let path = format!(
            "/{}/{}/-/feature_flags_user_lists/{}",
            project.owner, project.name, self.iid
        );
        json!({
            "id":self.id,"iid":self.iid,"name":self.name,"user_xids":self.user_xids,
            "project_id":project.api_id,"created_at":self.created_at,"updated_at":self.updated_at,
            "path":path,"edit_path":format!("{path}/edit")
        })
    }
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
}

#[derive(Deserialize)]
struct Changes {
    name: Option<String>,
    user_xids: Option<String>,
}

pub(super) fn valid_xids(value: &str) -> bool {
    let mut seen = HashSet::new();
    value.is_empty()
        || value.split(',').all(|id| {
            !id.is_empty()
                && id.trim() == id
                && id.chars().count() <= 256
                && !id.chars().any(char::is_control)
                && seen.insert(id)
        })
}

impl Changes {
    fn validate(&self) -> WebResult<()> {
        if self
            .name
            .as_deref()
            .is_some_and(|s| s.trim().is_empty() || s.chars().count() > 255 || s.contains('\0'))
        {
            return Err(bad_request("Invalid user list name"));
        }
        if self.user_xids.as_deref().is_some_and(|s| !valid_xids(s)) {
            return Err(bad_request("Invalid user_xids"));
        }
        Ok(())
    }
}

fn save_error(error: sqlx::Error) -> WriteError {
    if error
        .as_database_error()
        .is_some_and(|err| err.is_unique_violation())
    {
        (
            StatusCode::BAD_REQUEST,
            Json(json!({"message":["Name has already been taken"]})),
        )
            .into()
    } else {
        internal(error).into()
    }
}

async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::ReadLists).await?;
    let page = q.pagination.validate()?;
    let search = q.search.as_deref().unwrap_or_default();
    if search.contains('\0') {
        return Err(bad_request("Invalid search"));
    }
    let terms = search.split_whitespace().collect::<Vec<_>>();
    const FILTER: &str = "FROM feature_flag_user_lists WHERE project_id=$1
        AND NOT EXISTS (SELECT FROM unnest($2::text[]) words(term) WHERE strpos(lower(name),lower(term))=0)";
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FILTER}"))
        .bind(project.id)
        .bind(&terms)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<UserList> = sqlx::query_as(&format!(
        "SELECT * {FILTER} ORDER BY iid LIMIT $3 OFFSET $4"
    ))
    .bind(project.id)
    .bind(&terms)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.iter().map(|row| row.value(&project)).collect(),
        total as u64,
    )
}

async fn detail(
    State(app): State<App>,
    Path((id, iid)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::ReadLists).await?;
    let row: UserList =
        sqlx::query_as("SELECT * FROM feature_flag_user_lists WHERE project_id=$1 AND iid=$2")
            .bind(project.id)
            .bind(iid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(issues::item_missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.value(&project)))
}

async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Input(input): Input<Changes>,
) -> WriteResult<(StatusCode, Json<Value>)> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Manage).await?;
    input.validate()?;
    let name = input.name.ok_or_else(|| bad_request("name is missing"))?;
    let ids = input
        .user_xids
        .ok_or_else(|| bad_request("user_xids is missing"))?;
    let row: UserList = sqlx::query_as(
        "WITH counter AS (
            INSERT INTO feature_flag_user_list_counters(project_id,last_iid) VALUES($1,1)
            ON CONFLICT(project_id) DO UPDATE SET last_iid=feature_flag_user_list_counters.last_iid+1
            RETURNING last_iid
        ) INSERT INTO feature_flag_user_lists(project_id,iid,name,user_xids)
          SELECT $1,last_iid,$2,$3 FROM counter RETURNING *",
    )
    .bind(project.id)
    .bind(name)
    .bind(ids)
    .fetch_one(&mut *tx)
    .await
    .map_err(save_error)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row.value(&project))))
}

async fn update(
    State(app): State<App>,
    Path((id, iid)): Path<(String, i64)>,
    headers: HeaderMap,
    Input(input): Input<Changes>,
) -> WriteResult<Json<Value>> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Manage).await?;
    input.validate()?;
    let row: UserList = sqlx::query_as(
        "UPDATE feature_flag_user_lists SET name=coalesce($3,name), user_xids=coalesce($4,user_xids),
         updated_at=CASE WHEN name<>$3 OR user_xids<>$4 THEN now() ELSE updated_at END
         WHERE project_id=$1 AND iid=$2 RETURNING *",
    )
    .bind(project.id)
    .bind(iid)
    .bind(input.name)
    .bind(input.user_xids)
    .fetch_optional(&mut *tx)
    .await
    .map_err(save_error)?
    .ok_or_else(issues::item_missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.value(&project)))
}

async fn remove(
    State(app): State<App>,
    Path((id, iid)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (project, _, mut tx) = authorized(&app, &headers, &id, Action::Manage).await?;
    sqlx::query("DELETE FROM feature_flag_user_lists WHERE project_id=$1 AND iid=$2 RETURNING id")
        .bind(project.id)
        .bind(iid)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|error| match error {
            sqlx::Error::Database(err) if err.is_foreign_key_violation() => WebError(
                StatusCode::CONFLICT,
                "User list is associated with a strategy",
            ),
            error => internal(error),
        })?
        .ok_or_else(issues::item_missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
