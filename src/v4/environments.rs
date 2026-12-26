use super::{
    Pagination, bad_request,
    ci_job_token_scope::job_token_query,
    environment_access::Access,
    input::{Input, WriteError, WriteResult},
    issues, parameter_error, project_summary,
};
use crate::{
    App,
    access::{Permission, WebResult, identify_v4, internal, missing},
    ci::environment::{guess_tier, slug},
};
use axum::{
    Json, Router,
    extract::{FromRequest, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, StatusCode, header},
    middleware,
    response::Response,
    routing::{delete, get, post},
};
use chrono::{DateTime, Months, NaiveDate, NaiveTime, SecondsFormat, TimeDelta, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, QueryBuilder};
use url::Url;
use uuid::Uuid;

mod review_apps;
mod stop_jobs;
pub(super) use stop_jobs::allowed as can_stop;
pub(super) use stop_jobs::expire;
pub(crate) use stop_jobs::stop_for_deleted_branch;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/environments", get(list).post(create))
        .route("/projects/{id}/environments/stop_stale", post(stop_stale))
        .route(
            "/projects/{id}/environments/review_apps",
            delete(review_apps::preview),
        )
        .route(
            "/projects/{id}/environments/{environment}",
            get(detail).put(update).delete(remove),
        )
        .route("/projects/{id}/environments/{environment}/stop", post(stop))
        .route_layer(middleware::from_fn(job_token_query))
}

#[derive(Deserialize)]
struct Filters {
    name: Option<String>,
    search: Option<String>,
    states: Option<String>,
    #[serde(flatten)]
    pagination: Pagination,
}

#[derive(Deserialize)]
struct StopQuery {
    #[serde(default, deserialize_with = "super::optional_boolean")]
    force: Option<bool>,
}

#[derive(Deserialize)]
struct StopStaleQuery {
    before: Option<String>,
}

#[derive(Deserialize, Default)]
pub(super) struct Changes {
    pub(super) name: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) slug: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) external_url: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) description: Option<Option<String>>,
    pub(super) tier: Option<String>,
    pub(super) auto_stop_setting: Option<String>,
    pub(super) cluster_agent_id: Option<i64>,
    pub(super) kubernetes_namespace: Option<String>,
    pub(super) flux_resource_path: Option<String>,
}

impl Changes {
    fn validate_parameters(&self) -> WriteResult<()> {
        if self.slug.is_some() {
            return Err(
                parameter_error("slug is automatically generated and cannot be changed").into(),
            );
        }
        if self.tier.as_deref().is_some_and(|tier| {
            !matches!(
                tier,
                "production" | "staging" | "testing" | "development" | "other"
            )
        }) {
            return Err(parameter_error("tier does not have a valid value").into());
        }
        if self
            .auto_stop_setting
            .as_deref()
            .is_some_and(|setting| !matches!(setting, "always" | "with_action"))
        {
            return Err(parameter_error("auto_stop_setting does not have a valid value").into());
        }
        Ok(())
    }

    fn validate(&mut self, app: &App) -> WebResult<()> {
        if self.cluster_agent_id.is_some()
            || self.kubernetes_namespace.is_some()
            || self.flux_resource_path.is_some()
        {
            return Err(bad_request(
                "No cluster agent is associated with this environment",
            ));
        }
        if let Some(url) = self.external_url.as_mut() {
            *url = url.take().filter(|value| !value.trim().is_empty());
            if let Some(value) = url {
                let valid_url = Url::options().base_url(Some(&app.origin)).parse(value);
                if value.chars().count() > 255
                    || value.chars().any(char::is_control)
                    || !valid_url.is_ok_and(|parsed| {
                        !matches!(parsed.scheme(), "javascript" | "vbscript" | "data")
                    })
                {
                    return Err(bad_request("Invalid environment external URL"));
                }
            }
        }
        if let Some(description) = self.description.as_mut() {
            *description = description.take().filter(|value| !value.trim().is_empty());
            if let Some(value) = description
                && (value.chars().count() > 10_000 || value.contains('\0'))
            {
                return Err(bad_request("Invalid environment description"));
            }
        }
        Ok(())
    }
}

#[derive(sqlx::FromRow)]
pub(super) struct Environment {
    pub(super) id: i64,
    pub(super) name: String,
    pub(super) slug: String,
    pub(super) tier: String,
    pub(super) state: String,
    pub(super) auto_stop_setting: String,
    pub(super) auto_stop_at: Option<DateTime<Utc>>,
    pub(super) external_url: Option<String>,
    pub(super) description: Option<String>,
    pub(super) created_at: DateTime<Utc>,
    pub(super) updated_at: DateTime<Utc>,
}

pub(super) struct StopOutcome {
    pub(super) environment: Environment,
    pub(super) error: Option<&'static str>,
    pub(super) job: Option<i64>,
}

impl Environment {
    fn value(&self) -> Value {
        let timestamp = |date: DateTime<Utc>| date.to_rfc3339_opts(SecondsFormat::Millis, true);
        json!({
            "id": self.id, "name": self.name, "slug": self.slug, "tier": self.tier,
            "state": self.state, "auto_stop_setting": self.auto_stop_setting,
            "auto_stop_at": self.auto_stop_at.map(timestamp), "external_url": self.external_url,
            "description": self.description, "created_at": timestamp(self.created_at),
            "updated_at": timestamp(self.updated_at),
        })
    }

    fn with_project(&self, project: &Value) -> Value {
        let mut value = self.value();
        value["project"] = project.clone();
        value
    }
}

pub(super) async fn authorized(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    minimum: Permission,
) -> WebResult<issues::Context> {
    let actor = identify_v4(&app.db, headers).await?;
    authorized_for(app, actor, id, minimum).await
}

pub(super) async fn authorized_for(
    app: &App,
    actor: String,
    id: &str,
    minimum: Permission,
) -> WebResult<issues::Context> {
    let mut db = app.db.acquire().await.map_err(internal)?;
    let project = project_for(&mut db, &actor, id).await?;
    let permission = permission(&project, minimum)?;
    Ok(issues::Context {
        project,
        actor,
        permission,
    })
}

pub(super) async fn project_for(
    db: &mut PgConnection,
    actor: &str,
    path: &str,
) -> WebResult<super::Project> {
    match super::find_from_connection(&mut *db, actor, path, super::READABLE_PROJECTS).await {
        Err(error) if error.0 == StatusCode::NOT_FOUND => {
            super::find_from_connection(db, actor, path, super::VISIBLE_PROJECTS).await
        }
        result => result,
    }
}

pub(super) fn permission(project: &super::Project, minimum: Permission) -> WebResult<Permission> {
    let permission = Permission::from_role(&project.role)?;
    if minimum == Permission::Read && project.visibility == "public" {
        return Ok(permission.max(Permission::Read));
    }
    if permission < minimum {
        return Err(issues::forbidden());
    }
    Ok(permission)
}

async fn project_value(app: &App, ctx: &issues::Context) -> WebResult<Value> {
    let rows =
        project_summary::page(app, &ctx.actor, std::slice::from_ref(&ctx.project), true).await?;
    rows.into_iter().next().ok_or_else(missing)
}

fn filters<'a>(sql: &mut QueryBuilder<'a, Postgres>, ctx: &issues::Context, query: &'a Filters) {
    sql.push(" WHERE project_id=").push_bind(ctx.project.id);
    if let Some(name) = query.name.as_ref().filter(|name| !name.trim().is_empty()) {
        sql.push(" AND name=").push_bind(name);
    }
    if let Some(search) = query
        .search
        .as_ref()
        .filter(|search| !search.trim().is_empty())
    {
        sql.push(" AND (starts_with(lower(name), lower(")
            .push_bind(search);
        sql.push(")) OR (strpos(name, '/') > 0 AND starts_with(lower(ltrim(ltrim(name, split_part(name, '/', 1)), '/')), lower(")
            .push_bind(search).push("))))");
    }
    if let Some(state) = query.states.as_ref().filter(|state| !state.is_empty()) {
        sql.push(" AND state=").push_bind(state);
    }
}

async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<Filters>,
) -> WriteResult<Response> {
    let access = Access::load(&app, &headers, &id, Permission::Read).await?;
    let ctx = &access.ctx;
    if query.name.is_some() && query.search.is_some() {
        return Err(parameter_error("name and search cannot be used together").into());
    }
    if query
        .search
        .as_deref()
        .is_some_and(|search| !search.trim().is_empty() && search.chars().count() < 3)
    {
        return Err(bad_request("Search query is less than 3 characters").into());
    }
    if query
        .states
        .as_deref()
        .is_some_and(|state| !matches!(state, "available" | "stopping" | "stopped"))
    {
        return Err(parameter_error("states does not have a valid value").into());
    }
    let page = query.pagination.validate()?;
    let mut db = access.transaction(&app, &id, Permission::Read).await?;
    let mut count = QueryBuilder::new("SELECT count(*) FROM ci_environments");
    filters(&mut count, ctx, &query);
    let total: i64 = count
        .build_query_scalar()
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
    let mut select = QueryBuilder::new("SELECT * FROM ci_environments");
    filters(&mut select, ctx, &query);
    select
        .push(" ORDER BY id LIMIT ")
        .push_bind(i64::from(page.size));
    select.push(" OFFSET ").push_bind(page.offset() as i64);
    let rows: Vec<Environment> = select
        .build_query_as()
        .fetch_all(&mut *db)
        .await
        .map_err(internal)?;
    let items = if rows.is_empty() {
        Vec::new()
    } else {
        let project = project_value(&app, ctx).await?;
        rows.iter().map(|row| row.with_project(&project)).collect()
    };
    db.commit().await.map_err(internal)?;
    Ok(page.response(&app.origin, &uri, items, total as u64)?)
}

async fn detail(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let access = Access::load(&app, &headers, &id, Permission::Read).await?;
    let ctx = &access.ctx;
    let mut db = access.transaction(&app, &id, Permission::Read).await?;
    let row: Environment =
        sqlx::query_as("SELECT * FROM ci_environments WHERE project_id=$1 AND id=$2")
            .bind(ctx.project.id)
            .bind(number)
            .fetch_optional(&mut *db)
            .await
            .map_err(internal)?
            .ok_or_else(issues::item_missing)?;
    let mut value = row.value();
    value["last_deployment"] = super::deployments::last_success(&app, &mut db, ctx, row.id).await?;
    db.commit().await.map_err(internal)?;
    Ok(Json(value))
}

async fn create(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Input(changes): Input<Changes>,
) -> WriteResult<(StatusCode, Json<Value>)> {
    let access = Access::load(&app, &headers, &id, Permission::Write).await?;
    if changes.name.is_none() {
        return Err(parameter_error("name is missing").into());
    }
    changes.validate_parameters()?;
    let project = project_value(&app, &access.ctx).await?;
    let mut db = access.transaction(&app, &id, Permission::Write).await?;
    let row = insert_environment(&app, &mut db, access.ctx.project.id, changes)
        .await
        .map_err(|error| {
            if error.0 == StatusCode::BAD_REQUEST {
                WriteError::Validation(error.0, Json(json!({"message":[error.1]})))
            } else {
                error.into()
            }
        })?;
    db.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row.with_project(&project))))
}

pub(super) async fn create_for_project(
    app: &App,
    ctx: &issues::Context,
    changes: Changes,
) -> WebResult<Environment> {
    let (mut db, _) =
        crate::push_access::lease(&app.db, ctx.project.id, &ctx.actor, ctx.permission).await?;
    let environment = insert_environment(app, &mut db, ctx.project.id, changes).await?;
    db.commit().await.map_err(internal)?;
    Ok(environment)
}

async fn insert_environment(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    mut changes: Changes,
) -> WebResult<Environment> {
    changes.validate(app)?;
    let name = changes
        .name
        .as_deref()
        .ok_or_else(|| bad_request("name is missing"))?;
    if !valid_name(name) {
        return Err(bad_request("Invalid environment name"));
    }
    sqlx::query_as(
        "INSERT INTO ci_environments
        (project_id,name,slug,tier,external_url,description,auto_stop_setting)
        VALUES ($1,$2,$3,$4,$5,$6,coalesce($7,'always'))
        ON CONFLICT (project_id,name) DO NOTHING RETURNING *",
    )
    .bind(project)
    .bind(name)
    .bind(slug(name))
    .bind(changes.tier.as_deref().unwrap_or_else(|| guess_tier(name)))
    .bind(changes.external_url.flatten())
    .bind(changes.description.flatten())
    .bind(changes.auto_stop_setting)
    .fetch_optional(db)
    .await
    .map_err(|error| match error {
        sqlx::Error::Database(err) if err.is_unique_violation() => {
            bad_request("Slug has already been taken")
        }
        error => internal(error),
    })?
    .ok_or_else(|| bad_request("Name has already been taken"))
}

pub(super) fn valid_name(name: &str) -> bool {
    !name.trim().is_empty()
        && name.len() <= 255
        && !name.starts_with('/')
        && !name.ends_with('/')
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_/${}. -".contains(&byte))
}

async fn update(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
    Input(changes): Input<Changes>,
) -> WriteResult<Json<Value>> {
    let access = Access::load(&app, &headers, &id, Permission::Write).await?;
    changes.validate_parameters()?;
    let project = project_value(&app, &access.ctx).await?;
    let mut db = access.transaction(&app, &id, Permission::Write).await?;
    let row = update_environment(&app, &mut db, access.ctx.project.id, number, changes).await?;
    db.commit().await.map_err(internal)?;
    Ok(Json(row.with_project(&project)))
}

pub(super) async fn update_for_project(
    app: &App,
    ctx: &issues::Context,
    number: i64,
    changes: Changes,
) -> WebResult<Environment> {
    let (mut db, _) =
        crate::push_access::lease(&app.db, ctx.project.id, &ctx.actor, ctx.permission).await?;
    let environment = update_environment(app, &mut db, ctx.project.id, number, changes).await?;
    db.commit().await.map_err(internal)?;
    Ok(environment)
}

async fn update_environment(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    number: i64,
    mut changes: Changes,
) -> WebResult<Environment> {
    changes.validate(app)?;
    sqlx::query_as("UPDATE ci_environments SET
        external_url=CASE WHEN $3 THEN $4 ELSE external_url END,
        description=CASE WHEN $5 THEN $6 ELSE description END,
        tier=coalesce($7,tier), auto_stop_setting=coalesce($8,auto_stop_setting),
        updated_at=CASE WHEN ($3 AND external_url IS DISTINCT FROM $4)
            OR ($5 AND description IS DISTINCT FROM $6)
            OR ($7 IS NOT NULL AND tier IS DISTINCT FROM $7)
            OR ($8 IS NOT NULL AND auto_stop_setting IS DISTINCT FROM $8) THEN now() ELSE updated_at END
        WHERE project_id=$1 AND id=$2 RETURNING *")
        .bind(project).bind(number)
        .bind(changes.external_url.is_some()).bind(changes.external_url.flatten())
        .bind(changes.description.is_some()).bind(changes.description.flatten())
        .bind(changes.tier).bind(changes.auto_stop_setting).fetch_optional(db).await
        .map_err(internal)?.ok_or_else(missing)
}

async fn stop(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
    Query(query): Query<StopQuery>,
    request: Request,
) -> WebResult<Json<Value>> {
    let access = Access::load(&app, &headers, &id, Permission::Write).await?;
    let project = project_value(&app, &access.ctx).await?;
    let body_force = if has_request_body(&headers) {
        Input::<StopQuery>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid environment stop options"))?
            .0
            .force
    } else {
        None
    };
    let result = stop_jobs::request_rest(
        &app,
        &access,
        &id,
        number,
        body_force.or(query.force).unwrap_or_default(),
    )
    .await?;
    if result.error.is_some() {
        return Err(bad_request(
            "400 Bad request - Attempted to stop the environment but failed to change the status",
        ));
    }
    Ok(Json(result.environment.with_project(&project)))
}

fn has_request_body(headers: &HeaderMap) -> bool {
    headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|length| length == "0")
}

async fn stop_stale(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Query(query): Query<StopStaleQuery>,
    request: Request,
) -> WriteResult<Json<Value>> {
    let access = Access::load(&app, &headers, &id, Permission::Write).await?;
    let body = if has_request_body(&headers) {
        Input::<StopStaleQuery>::from_request(request, &app)
            .await
            .map_err(|_| parameter_error("before is invalid"))?
            .0
            .before
    } else {
        None
    };
    let before = body
        .or(query.before)
        .ok_or_else(|| parameter_error("before is missing"))?;
    let before = DateTime::parse_from_rfc3339(&before)
        .map(|date| date.with_timezone(&Utc))
        .or_else(|_| {
            NaiveDate::parse_from_str(&before, "%Y-%m-%d")
                .map(|date| date.and_time(NaiveTime::MIN).and_utc())
        })
        .map_err(|_| parameter_error("before is invalid"))?;
    let now = Utc::now();
    if now
        .checked_sub_months(Months::new(120))
        .is_some_and(|oldest| before < oldest)
        || before > now - TimeDelta::weeks(1)
    {
        return Err(bad_request("400 Bad request - Invalid Date").into());
    }
    let mut db = access.transaction(&app, &id, Permission::Write).await?;
    stop_jobs::schedule(&mut db, access.ctx.project.id, before).await?;
    db.commit().await.map_err(internal)?;
    Ok(Json(
        json!({"message":"Successfully requested stop for all stale environments"}),
    ))
}

pub(super) async fn stop_for_project(
    app: &App,
    headers: &HeaderMap,
    ctx: &issues::Context,
    number: i64,
    force: bool,
) -> WebResult<StopOutcome> {
    let (_, token) = crate::access::authenticated_v4(&app.db, headers).await?;
    let repo = crate::repository::Repo::authorized(
        app,
        ctx.actor.clone(),
        ctx.project.id,
        ctx.permission,
    )?;
    stop_jobs::request(app, &repo, number, &token, force).await
}

async fn remove(
    State(app): State<App>,
    Path((id, number)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let access = Access::load(&app, &headers, &id, Permission::Write).await?;
    let mut db = access.transaction(&app, &id, Permission::Write).await?;
    let project = access.ctx.project.id;
    let row = locked_environment(&mut db, project, number).await?;
    if row.state != "stopped" {
        return Err(issues::forbidden());
    }
    sqlx::query("DELETE FROM ci_environments WHERE project_id=$1 AND id=$2")
        .bind(project)
        .bind(number)
        .execute(&mut *db)
        .await
        .map_err(internal)?;
    db.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn locked_environment(
    db: &mut PgConnection,
    project_id: Uuid,
    number: i64,
) -> WebResult<Environment> {
    sqlx::query_as("SELECT * FROM ci_environments WHERE project_id=$1 AND id=$2 FOR NO KEY UPDATE")
        .bind(project_id)
        .bind(number)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}
