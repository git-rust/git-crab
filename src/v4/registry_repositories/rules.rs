use super::super::{bad_request, find, groups, input::NestedInput, issues, lifecycle};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    routing::{get, patch},
};
use regex::{Regex, RegexBuilder};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use std::collections::BTreeMap;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/registry/protection/tag/rules",
            get(list).post(create),
        )
        .route(
            "/projects/{id}/registry/protection/tag/rules/{rule}",
            patch(edit).delete(remove),
        )
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Minimum {
    Maintainer,
    Owner,
    Admin,
}

impl Minimum {
    fn level(self) -> i16 {
        match self {
            Self::Maintainer => 40,
            Self::Owner => 50,
            Self::Admin => 60,
        }
    }

    pub(super) fn label(level: i16) -> &'static str {
        match level {
            40 => "maintainer",
            50 => "owner",
            _ => "admin",
        }
    }
}

#[derive(sqlx::FromRow)]
pub(crate) struct Rule {
    id: i64,
    pub(crate) tag_name_pattern: String,
    pub(super) minimum_access_level_for_push: i16,
    pub(super) minimum_access_level_for_delete: i16,
}

impl Rule {
    fn data(&self) -> Value {
        json!({
            "id":self.id,
            "tag_name_pattern":self.tag_name_pattern,
            "minimum_access_level_for_push":Minimum::label(self.minimum_access_level_for_push),
            "minimum_access_level_for_delete":Minimum::label(self.minimum_access_level_for_delete),
        })
    }
}

pub(super) fn pattern(value: &str) -> WebResult<Regex> {
    RegexBuilder::new(value)
        .size_limit(256 * 1024)
        .build()
        .map_err(|_| bad_request("Invalid registry tag pattern"))
}

pub(crate) async fn read(db: &mut PgConnection, id: Uuid) -> WebResult<Vec<Rule>> {
    sqlx::query_as("SELECT id,tag_name_pattern,minimum_access_level_for_push,
        minimum_access_level_for_delete FROM container_registry_tag_rules WHERE project_id=$1 ORDER BY id")
        .bind(id).fetch_all(db).await.map_err(internal)
}

pub(crate) fn denied<'a>(
    rules: &'a [Rule],
    level: i16,
    actions: &[&'static str],
) -> BTreeMap<&'static str, Vec<&'a str>> {
    let mut result = BTreeMap::new();
    for action in actions {
        let minimum: fn(&Rule) -> i16 = match *action {
            "push" => |r: &Rule| r.minimum_access_level_for_push,
            "delete" => |r: &Rule| r.minimum_access_level_for_delete,
            _ => continue,
        };
        result.insert(
            *action,
            rules
                .iter()
                .filter(|r| minimum(r) > level)
                .map(|r| r.tag_name_pattern.as_str())
                .collect(),
        );
    }
    result
}

#[derive(Deserialize)]
struct Change {
    tag_name_pattern: Option<String>,
    minimum_access_level_for_push: Option<Minimum>,
    minimum_access_level_for_delete: Option<Minimum>,
}

impl Change {
    fn validate(&self) -> WebResult<()> {
        if let Some(value) = self.tag_name_pattern.as_deref() {
            if value.is_empty() || value.len() > 100 || value.chars().any(char::is_control) {
                return Err(bad_request("Invalid registry tag pattern"));
            }
            pattern(value)?;
        }
        Ok(())
    }
}

fn database_error(error: sqlx::Error) -> WebError {
    if error
        .as_database_error()
        .is_some_and(sqlx::error::DatabaseError::is_unique_violation)
    {
        return WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Registry tag rule already exists",
        );
    }
    internal(error)
}

pub(super) async fn write_project(
    app: &App,
    headers: &HeaderMap,
    route: &str,
    minimum: Permission,
) -> WebResult<(
    Transaction<'static, Postgres>,
    super::super::Project,
    String,
)> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    if app.registry_signer.is_none() {
        return Err(missing());
    }
    let project = find(app, &actor, route).await?;
    let mut db = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut db).await?;
    lock_token(&mut db, &actor, &digest).await?;
    let role: String = sqlx::query_scalar("SELECT a.role FROM forge_projects p JOIN project_access a ON a.id=p.id
        WHERE p.id=$1 AND a.actor=$2 AND p.container_registry_access_level<>'disabled' FOR UPDATE OF p")
        .bind(project.id).bind(&actor).fetch_optional(&mut *db).await.map_err(internal)?.ok_or_else(missing)?;
    if Permission::from_role(&role)? < minimum {
        return Err(issues::forbidden());
    }
    lifecycle::writable(&mut db, project.id).await?;
    Ok((db, project, actor))
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(route): Path<String>,
) -> WebResult<Json<Vec<Value>>> {
    let (mut db, project, _) = write_project(&app, &headers, &route, Permission::Maintain).await?;
    Ok(Json(
        read(&mut db, project.id)
            .await?
            .iter()
            .map(Rule::data)
            .collect(),
    ))
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(route): Path<String>,
    NestedInput(change): NestedInput<Change>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (mut db, project, _) = write_project(&app, &headers, &route, Permission::Maintain).await?;
    change.validate()?;
    let Change {
        tag_name_pattern: Some(pattern),
        minimum_access_level_for_push: Some(push),
        minimum_access_level_for_delete: Some(delete),
    } = change
    else {
        return Err(bad_request(
            "A tag pattern and both access levels are required",
        ));
    };
    if read(&mut db, project.id).await?.len() >= 5 {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Registry tag rule limit reached",
        ));
    }
    let row: Rule = sqlx::query_as("INSERT INTO container_registry_tag_rules(project_id,tag_name_pattern,
        minimum_access_level_for_push,minimum_access_level_for_delete) VALUES($1,$2,$3,$4) RETURNING *")
        .bind(project.id).bind(pattern).bind(push.level()).bind(delete.level())
        .fetch_one(&mut *db).await.map_err(database_error)?;
    db.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row.data())))
}

async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((route, rule)): Path<(String, i64)>,
    NestedInput(change): NestedInput<Change>,
) -> WebResult<Json<Value>> {
    let (mut db, project, _) = write_project(&app, &headers, &route, Permission::Maintain).await?;
    change.validate()?;
    let row: Rule = sqlx::query_as(
        "UPDATE container_registry_tag_rules SET tag_name_pattern=coalesce($3,tag_name_pattern),
        minimum_access_level_for_push=coalesce($4,minimum_access_level_for_push),
        minimum_access_level_for_delete=coalesce($5,minimum_access_level_for_delete)
        WHERE project_id=$1 AND id=$2 RETURNING *",
    )
    .bind(project.id)
    .bind(rule)
    .bind(change.tag_name_pattern)
    .bind(change.minimum_access_level_for_push.map(Minimum::level))
    .bind(change.minimum_access_level_for_delete.map(Minimum::level))
    .fetch_optional(&mut *db)
    .await
    .map_err(database_error)?
    .ok_or_else(missing)?;
    db.commit().await.map_err(internal)?;
    Ok(Json(row.data()))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((route, rule)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (mut db, project, _) = write_project(&app, &headers, &route, Permission::Maintain).await?;
    let deleted =
        sqlx::query("DELETE FROM container_registry_tag_rules WHERE project_id=$1 AND id=$2")
            .bind(project.id)
            .bind(rule)
            .execute(&mut *db)
            .await
            .map_err(internal)?
            .rows_affected();
    if deleted == 0 {
        return Err(missing());
    }
    db.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
