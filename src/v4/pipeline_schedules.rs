use super::{
    Pagination, bad_request, input::NestedInput, issues, pipeline_create, pipelines, refs::write,
};
pub(crate) mod import;
mod inputs;
pub(super) mod table;
mod timezone;
mod variables;
pub(crate) mod web;
pub(crate) use variables::for_bridge as bridge_variables;
pub(super) use variables::for_runner as runner_variables;
pub(super) use {
    inputs::Change as InputChange,
    variables::{Change as VariableChange, Create as NewVariable, StoredVariable},
};

pub(super) const VARIABLE_CREATION_DENIED: &str =
    "The current user is not authorized to set pipeline schedule variables";
pub(super) const PROJECT_LIMIT: i64 = 10;
const WORKER_CRON: &str = "3-59/10 * * * *";

use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal, missing},
    ci::{self, PipelineSource, Trigger, TriggerResult},
    repository::Repo,
};
use anyhow::{Context, Result};
use axum::{
    Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use chrono::{DateTime, LocalResult, SecondsFormat, TimeZone, Utc};
use chrono_tz::Tz;
use croner::Cron;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Executor, PgConnection, PgPool, Postgres, Transaction};
use std::{
    fs::{File, TryLockError},
    time::Duration,
};
use uuid::Uuid;

const SELECT: &str = "SELECT s.*,a.api_id AS owner_id,
    (SELECT jsonb_build_object('id', c.id, 'status', c.status, 'sha', c.sha, 'ref', c.branch)
     FROM ci_pipelines c WHERE c.schedule_id=s.id AND c.project_id=s.project_id
     ORDER BY c.id DESC LIMIT 1) AS last_pipeline
    FROM ci_pipeline_schedules s JOIN accounts a ON a.username=s.owner";

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/pipeline_schedules", get(list).post(create))
        .route(
            "/projects/{id}/pipeline_schedules/{number}",
            get(detail).put(update).delete(remove),
        )
        .route(
            "/projects/{id}/pipeline_schedules/{number}/play",
            post(play),
        )
        .route(
            "/projects/{id}/pipeline_schedules/{number}/take_ownership",
            post(take_ownership),
        )
        .route(
            "/projects/{id}/pipeline_schedules/{number}/pipelines",
            get(runs),
        )
        .route(
            "/projects/{id}/pipeline_schedules/{number}/variables",
            post(variables::create),
        )
        .route(
            "/projects/{id}/pipeline_schedules/{number}/variables/{key}",
            get(variables::get)
                .put(variables::update)
                .delete(variables::remove),
        )
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Changes {
    pub(super) description: Option<String>,
    #[serde(rename = "ref")]
    pub(super) reference: Option<String>,
    pub(super) cron: Option<String>,
    pub(super) cron_timezone: Option<String>,
    pub(super) active: Option<bool>,
    pub(super) inputs: Option<Vec<inputs::Change>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Scope {
    Active,
    Inactive,
}

#[derive(Deserialize)]
struct ListQuery {
    scope: Option<Scope>,
    #[serde(flatten)]
    page: Pagination,
}

#[derive(Deserialize)]
struct RunQuery {
    sort: Option<String>,
    #[serde(flatten)]
    page: Pagination,
}

pub(super) enum SaveError {
    Request(WebError),
    DuplicateVariable(String),
    ExistingVariableKey,
    RefPermission,
}

impl From<WebError> for SaveError {
    fn from(error: WebError) -> Self {
        Self::Request(error)
    }
}

impl SaveError {
    fn rest(self) -> WebError {
        match self {
            Self::Request(error) => error,
            Self::DuplicateVariable(_) | Self::ExistingVariableKey => {
                bad_request("Key has already been taken")
            }
            Self::RefPermission => issues::forbidden(),
        }
    }
}

#[derive(sqlx::FromRow)]
pub(super) struct Schedule {
    pub(super) id: i64,
    pub(super) owner: String,
    pub(super) owner_id: i64,
    pub(super) description: String,
    pub(super) reference: String,
    pub(super) cron: String,
    pub(super) cron_timezone: String,
    pub(super) active: bool,
    next_run_at: DateTime<Utc>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    encrypted_inputs: Option<Vec<u8>>,
    last_pipeline: Option<Value>,
}

impl Schedule {
    fn value(&self, app: &App, ctx: &issues::Context, include_inputs: bool) -> WebResult<Value> {
        let date = |value: DateTime<Utc>| value.to_rfc3339_opts(SecondsFormat::Millis, true);
        let web_url = app.origin.join(&self.owner).ok().map(|url| url.to_string());
        let mut value = json!({
            "id": self.id, "description": self.description, "ref": self.reference, "cron": self.cron,
            "cron_timezone": self.cron_timezone, "active": self.active,
            "next_run_at": date(self.next_run_at), "created_at": date(self.created_at),
            "updated_at": date(self.updated_at),
            "owner": {"id":self.owner_id, "username":self.owner, "name":self.owner,
                      "state":"active", "locked":false, "avatar_url":null, "web_url":web_url}
        });
        if include_inputs && variables::can_read(self, &ctx.actor, ctx.permission) {
            value["inputs"] = json!(inputs::read(&app.ci_key, ctx.project.id, self)?);
        }
        Ok(value)
    }

    async fn details(
        &self,
        app: &App,
        ctx: &issues::Context,
        db: &mut PgConnection,
        include_inputs: bool,
    ) -> WebResult<Value> {
        let mut value = self.value(app, ctx, include_inputs)?;
        value["last_pipeline"] = json!(self.last_pipeline);
        if variables::can_read(self, &ctx.actor, ctx.permission) {
            value["variables"] = json!(variables::details(app, db, ctx.project.id, self.id).await?);
        }
        Ok(value)
    }
}

pub(super) fn parse_cron(cron: &str) -> WebResult<Cron> {
    if cron.len() > 200 || cron.split_whitespace().count() != 5 {
        return Err(bad_request("Cron must have five fields"));
    }
    cron.parse()
        .map_err(|_| bad_request("Invalid cron schedule"))
}

pub(super) fn parse_timezone(timezone: &str) -> WebResult<Tz> {
    timezone::iana_name(timezone)
        .parse()
        .map_err(|_| bad_request("Invalid cron timezone"))
}

fn next_run(cron: &str, timezone: &str, after: DateTime<Utc>) -> WebResult<DateTime<Utc>> {
    let cron = parse_cron(cron)?;
    let location = parse_timezone(timezone)?;
    let mut cursor = after.with_timezone(&location);
    let invalid = || bad_request("Schedule has no future occurrence");
    // Croner moves fixed-time jobs out of a DST gap. CE skips that wall-clock time.
    let mut ideal = repeated_local_occurrence(&cron, cursor);
    for _ in 0..16 {
        let Ok(next) = cron.find_next_occurrence(&cursor, false) else {
            break;
        };
        // During a repeated hour Croner can return its already elapsed first copy.
        if next <= cursor {
            break;
        }
        if cron.is_time_matching(&next).map_err(|_| invalid())? {
            let next = next.with_timezone(&Utc);
            ideal = Some(ideal.map_or(next, |existing| existing.min(next)));
            break;
        }
        cursor = next;
    }
    let ideal = ideal.ok_or_else(invalid)?;
    // CE stores the time at which its default schedule worker can pick up the occurrence.
    let worker: Cron = WORKER_CRON
        .parse()
        .expect("valid default schedule worker cron");
    let first = worker
        .find_next_occurrence(&after, false)
        .map_err(internal)?;
    if first == ideal {
        Ok(ideal)
    } else {
        worker.find_next_occurrence(&ideal, false).map_err(internal)
    }
}

fn repeated_local_occurrence(cron: &Cron, after: DateTime<Tz>) -> Option<DateTime<Utc>> {
    let zone = after.timezone();
    let wall = after.naive_local();
    let LocalResult::Ambiguous(early, late) = zone.from_local_datetime(&wall) else {
        return None;
    };
    // The second copy of an earlier wall-clock minute can still be in the future.
    let overlap = late - early;
    let mut cursor = wall.checked_sub_signed(overlap)?.and_utc();
    let end = wall.checked_add_signed(overlap)?.and_utc();
    loop {
        let candidate = cron.find_next_occurrence(&cursor, false).ok()?;
        if candidate > end {
            return None;
        }
        if let LocalResult::Ambiguous(_, second) = zone.from_local_datetime(&candidate.naive_utc())
            && second > after
        {
            return Some(second.with_timezone(&Utc));
        }
        cursor = candidate;
    }
}

async fn load<'a>(
    db: impl Executor<'a, Database = Postgres>,
    project: Uuid,
    number: i64,
    update: bool,
) -> WebResult<Schedule> {
    let suffix = if update { " FOR UPDATE OF s" } else { "" };
    sqlx::query_as(&format!(
        "{SELECT} WHERE s.project_id=$1 AND s.id=$2{suffix}"
    ))
    .bind(project)
    .bind(number)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<ListQuery>,
) -> WebResult<Response> {
    let (ctx, mut tx) = read_lease(&app, &headers, &id).await?;
    let page = query.page.validate()?;
    let scope = query.scope.map(|value| matches!(value, Scope::Active));
    let filter = "WHERE s.project_id=$1 AND ($2::boolean IS NULL OR s.active=$2)";
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM ci_pipeline_schedules s {filter}"
    ))
    .bind(ctx.project.id)
    .bind(scope)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Schedule> = sqlx::query_as(&format!(
        "{SELECT} {filter} ORDER BY s.id LIMIT $3 OFFSET $4 FOR SHARE OF s"
    ))
    .bind(ctx.project.id)
    .bind(scope)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let items = rows
        .iter()
        .map(|row| row.value(&app, &ctx, true))
        .collect::<WebResult<Vec<_>>>()?;
    tx.commit().await.map_err(internal)?;
    let mut response = page.response(&app.origin, &uri, items, total as u64)?;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    Ok(response)
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<impl IntoResponse> {
    let (ctx, mut tx) = read_lease(&app, &headers, &id).await?;
    let row = load(&mut *tx, ctx.project.id, number, true).await?;
    let value = row.details(&app, &ctx, &mut tx, true).await?;
    tx.commit().await.map_err(internal)?;
    Ok(variables::private(value))
}

async fn read_lease(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(issues::Context, Transaction<'static, Postgres>)> {
    let (actor, digest) = access::authenticated_v4(&app.db, headers).await?;
    let project = super::find(app, &actor, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let permission = crate::push_access::lock_membership(
        &mut tx,
        project.id,
        &actor,
        Permission::from_role(&project.role)?,
    )
    .await?;
    access::lock_token(&mut tx, &actor, &digest).await?;
    Ok((
        issues::Context {
            project,
            actor,
            permission,
        },
        tx,
    ))
}

fn qualified_ref(reference: &str) -> Option<(&str, bool)> {
    reference
        .strip_prefix("refs/heads/")
        .map(|name| (name, false))
        .or_else(|| {
            reference
                .strip_prefix("refs/tags/")
                .map(|name| (name, true))
        })
}

async fn validate_ref(repo: &Repo, reference: &str, permission: Permission) -> WebResult<String> {
    let (name, tag) = if let Some((name, tag)) = qualified_ref(reference) {
        // A qualified schedule target can be saved before its branch or tag exists.
        let prefix = if tag { "refs/tags/" } else { "refs/heads/" };
        write::new_name(repo, prefix, name).await?;
        (name, tag)
    } else {
        let (name, _, tag) = pipeline_create::resolve_ref(repo, reference).await?;
        (name, tag)
    };
    if !pipeline_create::ref_allowed(repo, name, tag, permission).await? {
        return Err(issues::forbidden());
    }
    Ok(format!(
        "refs/{}/{name}",
        if tag { "tags" } else { "heads" }
    ))
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    NestedInput(changes): NestedInput<Changes>,
) -> WebResult<impl IntoResponse> {
    let (_, value) = create_for_project(&app, &headers, &id, changes, Vec::new())
        .await
        .map_err(SaveError::rest)?;
    Ok((StatusCode::CREATED, variables::private(value)))
}

pub(super) async fn create_for_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    changes: Changes,
    schedule_variables: Vec<NewVariable>,
) -> std::result::Result<(Schedule, Value), SaveError> {
    let (project, repo, token) = write::writable(app, headers, id).await?;
    let mut ctx = issues::Context::load(app, headers, id).await?;
    let description = changes
        .description
        .ok_or_else(|| bad_request("Description is required"))?;
    issues::validate_text(&description, 255, true)?;
    let cron = changes
        .cron
        .ok_or_else(|| bad_request("Cron is required"))?;
    let timezone = changes.cron_timezone.as_deref().unwrap_or("UTC");
    let next = next_run(&cron, timezone, Utc::now())?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(app, &repo, &token).await?;
    ctx.permission = permission;
    let reference = validate_ref(
        &repo,
        changes
            .reference
            .as_deref()
            .ok_or_else(|| bad_request("Ref is required"))?,
        permission,
    )
    .await
    .map_err(schedule_ref_error)?;
    let count: i64 =
        sqlx::query_scalar("SELECT count(*) FROM ci_pipeline_schedules WHERE project_id=$1")
            .bind(project.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    if count >= PROJECT_LIMIT {
        return Err(bad_request("Maximum number of pipeline schedules reached").into());
    }
    let number: i64 = sqlx::query_scalar(
        "INSERT INTO ci_pipeline_schedules(project_id,owner,description,reference,cron,cron_timezone,active,next_run_at)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id")
        .bind(project.id).bind(&repo.actor).bind(description).bind(reference)
        .bind(cron.trim()).bind(timezone).bind(changes.active.unwrap_or(true)).bind(next)
        .fetch_one(&mut *tx).await.map_err(internal)?;
    let mut row = load(&mut *tx, project.id, number, false).await?;
    if changes.inputs.is_some() {
        inputs::save(&app.ci_key, &mut tx, project.id, &row, changes.inputs, true).await?;
        row = load(&mut *tx, project.id, number, false).await?;
    }
    if !schedule_variables.is_empty() {
        variables::may_set(&mut tx, project.id, permission)
            .await
            .map_err(variable_permission)?;
        for variable in schedule_variables {
            if variables::insert(&app.ci_key, &mut tx, project.id, number, &variable)
                .await?
                .is_none()
            {
                return Err(SaveError::DuplicateVariable(variable.key));
            }
        }
    }
    let value = row.details(app, &ctx, &mut tx, false).await?;
    tx.commit().await.map_err(internal)?;
    Ok((row, value))
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
    NestedInput(changes): NestedInput<Changes>,
) -> WebResult<impl IntoResponse> {
    let (_, value) = update_for_project(&app, &headers, &id, number, changes, None)
        .await
        .map_err(SaveError::rest)?;
    Ok(variables::private(value))
}

pub(super) async fn update_for_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    number: i64,
    changes: Changes,
    graphql_variables: Option<Vec<VariableChange>>,
) -> std::result::Result<(Schedule, Value), SaveError> {
    let (project, repo, token) = write::writable(app, headers, id).await?;
    let mut ctx = issues::Context::load(app, headers, id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(app, &repo, &token).await?;
    ctx.permission = permission;
    let mut row = load(&mut *tx, project.id, number, true).await?;
    if row.owner != repo.actor {
        return Err(issues::forbidden().into());
    }
    if graphql_variables.is_some() {
        // The GraphQL mutation authorizes the existing schedule before applying a new ref.
        let (name, tag) = qualified_ref(&row.reference).unwrap_or((&row.reference, false));
        if !pipeline_create::ref_allowed(&repo, name, tag, permission).await? {
            return Err(issues::forbidden().into());
        }
    }
    if let Some(description) = changes.description {
        issues::validate_text(&description, 255, true)?;
        row.description = description;
    }
    row.reference = validate_ref(
        &repo,
        changes.reference.as_deref().unwrap_or(&row.reference),
        permission,
    )
    .await
    .map_err(schedule_ref_error)?;
    let cron = changes.cron.map(|cron| cron.trim().to_owned());
    let timezone = changes.cron_timezone;
    let active = changes.active.unwrap_or(row.active);
    if cron.as_ref().is_some_and(|cron| cron != &row.cron)
        || timezone
            .as_ref()
            .is_some_and(|timezone| timezone != &row.cron_timezone)
        || (!row.active && active)
    {
        row.next_run_at = next_run(
            cron.as_deref().unwrap_or(&row.cron),
            timezone.as_deref().unwrap_or(&row.cron_timezone),
            Utc::now(),
        )?;
    }
    row.cron = cron.unwrap_or(row.cron);
    row.cron_timezone = timezone.unwrap_or(row.cron_timezone);
    row.active = active;
    inputs::save(
        &app.ci_key,
        &mut tx,
        project.id,
        &row,
        changes.inputs,
        false,
    )
    .await?;
    if let Some(variable_changes) = graphql_variables.filter(|changes| !changes.is_empty()) {
        variables::may_set(&mut tx, project.id, permission)
            .await
            .map_err(variable_permission)?;
        variables::apply_changes(app, &mut tx, project.id, number, variable_changes).await?;
    }
    sqlx::query(
        "UPDATE ci_pipeline_schedules SET description=$3,reference=$4,cron=$5,
        cron_timezone=$6,active=$7,next_run_at=$8,updated_at=now() WHERE project_id=$1 AND id=$2",
    )
    .bind(project.id)
    .bind(number)
    .bind(row.description)
    .bind(row.reference)
    .bind(row.cron)
    .bind(row.cron_timezone)
    .bind(row.active)
    .bind(row.next_run_at)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let updated = load(&mut *tx, project.id, number, false).await?;
    let value = updated.details(app, &ctx, &mut tx, false).await?;
    tx.commit().await.map_err(internal)?;
    Ok((updated, value))
}

fn variable_permission(error: WebError) -> WebError {
    if error.0 == StatusCode::FORBIDDEN {
        WebError(error.0, VARIABLE_CREATION_DENIED)
    } else {
        error
    }
}

fn schedule_ref_error(error: WebError) -> SaveError {
    if error.0 == StatusCode::FORBIDDEN {
        SaveError::RefPermission
    } else {
        error.into()
    }
}

pub(super) async fn variables_for_viewer(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    number: i64,
) -> WebResult<Option<Vec<StoredVariable>>> {
    let (ctx, mut tx) = read_lease(app, headers, id).await?;
    let row = load(&mut *tx, ctx.project.id, number, true).await?;
    if !variables::can_read(&row, &ctx.actor, ctx.permission) {
        return Ok(None);
    }
    let rows = variables::stored(app, &mut tx, ctx.project.id, number).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Some(rows))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    remove_for_project(&app, &headers, &id, number).await?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn remove_for_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    number: i64,
) -> WebResult<()> {
    let (project, repo, token) = write::writable(app, headers, id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(app, &repo, &token).await?;
    let row = load(&mut *tx, project.id, number, true).await?;
    if row.owner != repo.actor && permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    sqlx::query("DELETE FROM ci_pipeline_schedules WHERE project_id=$1 AND id=$2")
        .bind(project.id)
        .bind(number)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(())
}

async fn take_ownership(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<impl IntoResponse> {
    let (status, _, value) = take_ownership_for_project(&app, &headers, &id, number).await?;
    Ok((status, variables::private(value)))
}

pub(super) async fn take_ownership_for_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    number: i64,
) -> WebResult<(StatusCode, Schedule, Value)> {
    let (project, repo, token) = write::writable(app, headers, id).await?;
    let mut ctx = issues::Context::load(app, headers, id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(app, &repo, &token).await?;
    ctx.permission = permission;
    let mut row = load(&mut *tx, project.id, number, true).await?;
    let mut status = StatusCode::OK;
    if row.owner != repo.actor {
        if permission < Permission::Maintain {
            return Err(issues::forbidden());
        }
        sqlx::query("UPDATE ci_pipeline_schedules SET owner=$3,updated_at=now() WHERE project_id=$1 AND id=$2")
            .bind(project.id).bind(number).bind(&repo.actor).execute(&mut *tx).await.map_err(internal)?;
        status = StatusCode::CREATED;
        row = load(&mut *tx, project.id, number, false).await?;
    }
    let value = row.details(app, &ctx, &mut tx, false).await?;
    tx.commit().await.map_err(internal)?;
    Ok((status, row, value))
}

async fn play(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
) -> WebResult<impl IntoResponse> {
    play_for_project(&app, &headers, &id, number).await?;
    Ok((
        StatusCode::CREATED,
        axum::Json(json!({"message":"201 Created"})),
    ))
}

pub(super) async fn play_for_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    number: i64,
) -> WebResult<Schedule> {
    let (project, repo, token) = write::writable(app, headers, id).await?;
    let (_guard, mut tx, permission) =
        pipeline_create::management_lease(app, &repo, &token).await?;
    let row = load(&mut *tx, project.id, number, true).await?;
    let admitted = sqlx::query(
        "INSERT INTO ci_pipeline_schedule_plays(schedule_id,actor) VALUES($1,$2)
        ON CONFLICT(schedule_id,actor) DO UPDATE SET played_at=now()
        WHERE ci_pipeline_schedule_plays.played_at <= now()-interval '1 minute'",
    )
    .bind(number)
    .bind(&repo.actor)
    .execute(&mut *tx)
    .await
    .map_err(internal)?
    .rows_affected()
        != 0;
    if !admitted {
        return Err(WebError(
            StatusCode::TOO_MANY_REQUESTS,
            "Schedule was already run by this user within one minute",
        ));
    }
    // CE acknowledges an accepted play even if workflow rules decline to create a pipeline.
    launch(app, &mut tx, &repo, &row, permission).await?;
    tx.commit().await.map_err(internal)?;
    Ok(row)
}

async fn runs(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, number)): Path<(String, i64)>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<RunQuery>,
) -> WebResult<Response> {
    let ctx = issues::Context::load(&app, &headers, &id).await?;
    load(&app.db, ctx.project.id, number, false).await?;
    let page = query.page.validate()?;
    let sort = issues::direction(Some(query.sort.as_deref().unwrap_or("asc")))?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM ci_pipelines WHERE schedule_id=$1 AND project_id=$2",
    )
    .bind(number)
    .bind(ctx.project.id)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    let items: Vec<Value> = sqlx::query_scalar(&format!(
        "SELECT {} FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id
         WHERE c.schedule_id=$2 AND c.project_id=$3 ORDER BY c.id {sort} LIMIT $4 OFFSET $5",
        pipelines::PIPELINE
    ))
    .bind(app.origin.as_str())
    .bind(number)
    .bind(ctx.project.id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    page.response(&app.origin, &uri, items, total as u64)
}

async fn launch(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    schedule: &Schedule,
    permission: Permission,
) -> WebResult<()> {
    let (name, tag, resolved) = if let Some((name, tag)) = qualified_ref(&schedule.reference) {
        (name, tag, None)
    } else {
        let (name, sha, tag) = pipeline_create::resolve_ref(repo, &schedule.reference).await?;
        (name, tag, Some(sha))
    };
    if !pipeline_create::ref_allowed(repo, name, tag, permission).await? {
        return Err(issues::forbidden());
    }
    if schedule.owner != repo.actor {
        // Manual play runs as the requester but still requires an eligible schedule owner.
        match crate::push_access::lock_level(db, repo.id, &schedule.owner, Permission::Manage).await
        {
            Ok(_) => {}
            Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => {
                sqlx::query(
                    "UPDATE ci_pipeline_schedules SET active=false,updated_at=now()
                     WHERE project_id=$1 AND id=$2 AND active",
                )
                .bind(repo.id)
                .bind(schedule.id)
                .execute(db)
                .await
                .map_err(internal)?;
                return Ok(());
            }
            Err(error) => return Err(error),
        }
    }
    let sha = match resolved {
        Some(sha) => sha,
        None => {
            // An authorized occurrence with a missing ref is acknowledged without a pipeline.
            let Some(sha) = pipeline_create::ref_tip(repo, &schedule.reference).await? else {
                return Ok(());
            };
            sha
        }
    };
    let overrides = variables::for_rules(app, db, repo.id, schedule.id).await?;
    let inputs = inputs::arguments(app, repo.id, schedule)?;
    let result = ci::from_trigger(
        app,
        db,
        repo,
        Trigger {
            name,
            sha: &sha,
            tag,
            source: PipelineSource::Schedule,
            overrides: &overrides,
            inputs: Some(&inputs),
        },
    )
    .await
    .map_err(internal)?;
    let TriggerResult::Started(pipeline) = result else {
        return Ok(());
    };
    sqlx::query("UPDATE ci_pipelines SET schedule_id=$1 WHERE id=$2 AND project_id=$3")
        .bind(schedule.id)
        .bind(pipeline)
        .bind(repo.id)
        .execute(db)
        .await
        .map_err(internal)?;
    Ok(())
}

pub(crate) async fn worker(app: App) {
    let mut tick = tokio::time::interval(Duration::from_secs(3));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        tick.tick().await;
        let mut healthy = true;
        if let Err(error) = deactivate_revoked_schedules(&app.db).await {
            healthy = false;
            eprintln!("CI schedule owner check: {error:#}");
        }
        if let Err(error) = run_due(&app).await {
            healthy = false;
            eprintln!("CI schedule: {error:#}");
        }
        app.probe.workers.schedule.record(healthy);
    }
}

async fn deactivate_revoked_schedules(db: &PgPool) -> Result<()> {
    let pending: Vec<String> = sqlx::query_scalar(
        "SELECT owner FROM ci_schedule_owner_checks ORDER BY queued_at,owner LIMIT 16",
    )
    .fetch_all(db)
    .await?;
    for owner in pending {
        if let Err(error) = deactivate_for_owner(db, &owner).await {
            eprintln!("CI schedule owner check for {owner}: {error:#}");
        }
    }
    Ok(())
}

async fn deactivate_for_owner(db: &PgPool, owner: &str) -> Result<()> {
    let mut tx = db.begin().await?;
    // Membership changes lock the account before writing the queue.
    let account: Option<bool> =
        sqlx::query_scalar("SELECT blocked FROM accounts WHERE username=$1 FOR SHARE SKIP LOCKED")
            .bind(owner)
            .fetch_optional(&mut *tx)
            .await?;
    let Some(blocked) = account else {
        return Ok(());
    };
    let pending = sqlx::query(
        "SELECT owner FROM ci_schedule_owner_checks WHERE owner=$1 FOR UPDATE SKIP LOCKED",
    )
    .bind(owner)
    .fetch_optional(&mut *tx)
    .await?;
    if pending.is_none() {
        return Ok(());
    }
    // A manual play or transfer may already hold a schedule row. Retry skipped rows
    // without waiting while holding the account lock.
    const BATCH: i64 = 64;
    let drained: bool = sqlx::query_scalar(
        "WITH invalid AS MATERIALIZED (
             SELECT s.id FROM ci_pipeline_schedules s WHERE s.owner=$1 AND s.active
                 AND ($3 OR NOT EXISTS (SELECT FROM project_access a WHERE a.actor=$1 AND a.id=s.project_id
                                 AND a.role IN ('owner','maintainer','writer')))
             ORDER BY s.id LIMIT $2
         ), claimed AS (
             SELECT s.id FROM ci_pipeline_schedules s JOIN invalid i USING(id)
             WHERE s.owner=$1 AND s.active ORDER BY s.id FOR UPDATE OF s SKIP LOCKED
         ), updated AS (
             UPDATE ci_pipeline_schedules s SET active=false,updated_at=now()
             FROM claimed WHERE s.id=claimed.id RETURNING s.id
         )
         SELECT count(*) < $2 AND count(*) = (SELECT count(*) FROM updated) FROM invalid",
    )
    .bind(owner)
    .bind(BATCH)
    .bind(blocked)
    .fetch_one(&mut *tx)
    .await?;
    let drained = drained && (!blocked || drop_blocked_pipelines(&mut tx, owner).await?);
    let query = if drained {
        "DELETE FROM ci_schedule_owner_checks WHERE owner=$1"
    } else {
        "UPDATE ci_schedule_owner_checks SET queued_at=now() WHERE owner=$1"
    };
    sqlx::query(query).bind(owner).execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(())
}

// Block events share the durable owner queue. If an account was already
// unblocked before this check, leave its pipelines and schedules intact.
async fn drop_blocked_pipelines(conn: &mut sqlx::PgConnection, owner: &str) -> Result<bool> {
    let ids: Vec<i64> = sqlx::query_scalar(
        "SELECT id FROM ci_pipelines WHERE actor=$1 AND NOT imported_history
        AND status IN ('pending','running','scheduled','manual') ORDER BY id LIMIT 16",
    )
    .bind(owner)
    .fetch_all(&mut *conn)
    .await?;
    let mut drained = ids.len() < 16;
    for id in ids {
        let locked=sqlx::query("SELECT FROM ci_pipelines WHERE id=$1 AND actor=$2 AND status IN ('pending','running','scheduled','manual') FOR UPDATE SKIP LOCKED")
            .bind(id).bind(owner).fetch_optional(&mut *conn).await?;
        if locked.is_none() {
            drained = false;
            continue;
        }
        sqlx::query("UPDATE ci_jobs SET status='failed',failure_reason='user_blocked',finished_at=clock_timestamp(),
            scheduled_at=NULL,scheduled_retry_at=NULL,scheduled_denials=0,
            bridge_canceled=bridge_canceled OR bridge_strategy IS NOT NULL
            WHERE pipeline_id=$1 AND NOT retried AND status IN ('created','manual','scheduled','pending','running','canceling')")
            .bind(id).execute(&mut *conn).await?;
        crate::ci::advance(conn, id).await?;
    }
    Ok(drained)
}

async fn run_due(app: &App) -> Result<()> {
    let due: Vec<(Uuid, i64, String)> = sqlx::query_as(
        "SELECT s.project_id,s.id,s.owner FROM ci_pipeline_schedules s JOIN forge_projects p ON p.id=s.project_id
         WHERE s.active AND s.next_run_at<=now() AND p.ready AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
         ORDER BY s.next_run_at,s.id LIMIT 16",
    )
    .fetch_all(&app.db)
    .await?;
    for (project, number, owner) in due {
        if let Err(error) = run_one(app, project, number, owner).await {
            eprintln!("CI schedule {number}: {error:#}");
        }
    }
    Ok(())
}

async fn run_one(app: &App, project: Uuid, number: i64, owner: String) -> Result<()> {
    let _state = match super::lifecycle::lock(app, project, false).await {
        Ok(guard) => guard,
        Err(error) if error.0 == StatusCode::CONFLICT => return Ok(()),
        Err(error) => anyhow::bail!(error.1),
    };
    let repo = Repo::authorized(app, owner.clone(), project, Permission::Manage)
        .map_err(|error| anyhow::anyhow!(error.1))?;
    let path = repo.path.clone();
    let guard = tokio::task::spawn_blocking(move || {
        let guard = File::open(path)?;
        match guard.try_lock_shared() {
            Ok(()) => Ok(Some(guard)),
            Err(TryLockError::WouldBlock) => Ok(None),
            Err(TryLockError::Error(error)) => Err(error),
        }
    })
    .await??;
    let Some(_guard) = guard else {
        return Ok(());
    };
    let mut tx = app.db.begin().await?;
    // The project can be archived after the due scan. That pauses the occurrence
    // without consuming it or deactivating the owner, and the state lock spans launch.
    match super::lifecycle::writable(&mut tx, project).await {
        Ok(()) => {}
        Err(error) if matches!(error.0, StatusCode::FORBIDDEN | StatusCode::NOT_FOUND) => {
            return Ok(());
        }
        Err(error) => anyhow::bail!(error.1),
    }
    // Identical lock order to the write API. ACL changes serialize with pipeline creation.
    let permission =
        crate::push_access::lock_level(&mut tx, project, &owner, Permission::Manage).await;
    let row = match load(&mut *tx, project, number, true).await {
        Ok(row) => row,
        Err(error) if error.0 == StatusCode::NOT_FOUND => return Ok(()),
        Err(error) => anyhow::bail!(error.1),
    };
    let now = Utc::now();
    if !row.active || row.next_run_at > now || row.owner != owner {
        return Ok(());
    }
    let keep_active = match permission {
        Ok(level) => match launch(app, &mut tx, &repo, &row, level).await {
            Ok(_) => true,
            // Branch or tag permissions can change between occurrences.
            Err(error) if matches!(error.0, StatusCode::BAD_REQUEST | StatusCode::FORBIDDEN) => {
                true
            }
            Err(error) => anyhow::bail!(error.1),
        },
        Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => false,
        Err(error) => anyhow::bail!(error.1),
    };
    let next = next_run(&row.cron, &row.cron_timezone, now)
        .ok()
        .context("saved cron cannot be evaluated")?;
    // The occurrence and its pipeline commit together. A restart cannot duplicate the same slot.
    sqlx::query("UPDATE ci_pipeline_schedules SET next_run_at=$2,active=$3 WHERE id=$1")
        .bind(number)
        .bind(next)
        .bind(keep_active)
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    #[ignore = "launched with temporary storage by ci_schedule_multi_instance.py"]
    async fn schedule_worker_fixture() {
        use std::{path::PathBuf, sync::Arc};

        let required = |key| std::env::var(key).expect("schedule worker fixture environment");
        let db = sqlx::postgres::PgPoolOptions::new()
            .max_connections(3)
            .connect(&required("FORGE_SCHEDULE_TEST_DATABASE_URL"))
            .await
            .unwrap();
        let repos = PathBuf::from(required("FORGE_SCHEDULE_TEST_REPOS"));
        let app = App {
            ci_key: Arc::new(ci::secrets::Key::load(&repos, &db).await.unwrap()),
            db,
            repos: Arc::new(repos),
            transfers: Arc::new(tokio::sync::Semaphore::new(8)),
            max_git_request_bytes: 128 * 1024 * 1024,
            ssh_info: None,
            origin: required("FORGE_SCHEDULE_TEST_ORIGIN").parse().unwrap(),
            probe: Default::default(),
            disk_probe: Arc::new(tokio::sync::Semaphore::new(1)),
            passkeys: Default::default(),
            lfs_signer: crate::lfs::grants::Signer::new(),
            ci_remote: ci::remote::Fetch::new("", None).unwrap(),
            webhook_remote: ci::remote::Fetch::new("", None).unwrap(),
            npm_package_requests_forwarding: true,
            lock_npm_package_requests_forwarding: false,
            pypi_package_requests_forwarding: true,
            lock_pypi_package_requests_forwarding: false,
            npm_allow_packages_in_multiple_projects: false,
            package_delete_protection: false,
            gravatar_enabled: true,
            pages: None,
            registry_signer: None,
            registry_public_url: None,
            registry_api_url: None,
            stock_ce_assets: None,
        };
        tokio::time::timeout(Duration::from_secs(90), worker(app))
            .await
            .expect_err("scheduler worker stopped before the fixture deadline");
    }

    #[test]
    fn next_occurrence_respects_the_requested_timezone() {
        let start = "2026-01-02T10:00:00Z".parse().unwrap();
        let expected: DateTime<Utc> = "2026-01-02T14:03:00Z".parse().unwrap();
        assert_eq!(
            next_run("0 9 * * *", "America/New_York", start).ok(),
            Some(expected)
        );
        assert!(next_run("0 9 * * *", "Invalid/Region", start).is_err());
        assert!(next_run("* * * * * *", "UTC", start).is_err());
    }

    #[test]
    fn next_occurrence_skips_a_nonexistent_local_hour() {
        let start = "2027-03-13T00:00:00Z".parse().unwrap();
        let expected: DateTime<Utc> = "2028-03-14T06:23:00Z".parse().unwrap();
        assert_eq!(
            next_run("15 2 14 3 *", "America/New_York", start).ok(),
            Some(expected)
        );
    }

    #[test]
    fn next_occurrence_can_use_both_copies_of_a_repeated_hour() {
        for (start, expected) in [
            ("2027-11-07T05:20:00Z", "2027-11-07T05:33:00Z"),
            ("2027-11-07T05:30:00Z", "2027-11-07T06:33:00Z"),
            ("2027-11-07T05:33:00Z", "2027-11-07T06:33:00Z"),
            ("2027-11-07T06:20:00Z", "2027-11-07T06:33:00Z"),
            ("2027-11-07T06:33:00Z", "2027-11-08T06:33:00Z"),
        ] {
            assert_eq!(
                next_run("30 1 * * *", "America/New_York", start.parse().unwrap()).ok(),
                Some(expected.parse().unwrap())
            );
        }
    }
}
