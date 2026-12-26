use super::{Pagination, Project, bad_request, input::Input, integrations::delivery, issues};
use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal, missing},
    ci::secrets::{Key, Scope},
    repository::Repo,
};
use anyhow::{Context, Result, ensure};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::{DateTime, SecondsFormat, Utc};
use hmac::{Hmac, KeyInit, Mac};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2_hmac::Sha256;
use sqlx::{FromRow, PgConnection, Postgres, Transaction};
use std::{
    collections::BTreeMap,
    sync::LazyLock,
    time::{Duration, Instant},
};
use url::Url;
use uuid::Uuid;

mod branch_filter;
mod forms;
pub(crate) mod import;
pub(crate) mod payload;
pub(crate) mod system;
pub(crate) mod web;

pub(super) const REQUEST_BODY_LIMIT: usize = 25 * 1024 * 1024;

const OTHER_EVENTS: &[&str] = &[
    "repository_update_events",
    "wiki_page_events",
    "feature_flag_events",
    "milestone_events",
    "emoji_events",
    "resource_access_token_events",
    "resource_deploy_token_events",
    "vulnerability_events",
    "duo_flow_callback_enabled",
];

const EXTRA_EVENTS: [(&str, &str); 6] = [
    ("push", "push_events"),
    ("tag_push", "tag_push_events"),
    ("merge_request", "merge_requests_events"),
    ("note", "note_events"),
    ("confidential_note", "confidential_note_events"),
    ("release", "releases_events"),
];

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(system::routes())
        .route("/projects/{id}/hooks", get(list).post(create))
        .route(
            "/projects/{id}/hooks/{hook}",
            get(detail).put(update).delete(remove),
        )
        .route("/projects/{id}/hooks/{hook}/events", get(events))
        .route(
            "/projects/{id}/hooks/{hook}/events/{event}/resend",
            post(resend),
        )
}

#[derive(Deserialize, Serialize)]
struct Changes {
    url: Option<String>,
    name: Option<String>,
    description: Option<String>,
    token: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    signing_token: Option<Option<String>>,
    pipeline_events: Option<bool>,
    job_events: Option<bool>,
    deployment_events: Option<bool>,
    issues_events: Option<bool>,
    confidential_issues_events: Option<bool>,
    #[serde(
        default,
        deserialize_with = "super::present",
        skip_serializing_if = "Option::is_none"
    )]
    push_events_branch_filter: Option<Option<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    branch_filter_strategy: Option<String>,
    enable_ssl_verification: Option<bool>,
    #[serde(flatten)]
    other: BTreeMap<String, Value>,
}

impl Changes {
    async fn branch_options(&self, current: Option<&Hook>) -> WebResult<(String, Option<String>)> {
        let strategy = self.branch_filter_strategy.as_deref().unwrap_or_else(|| {
            current.map_or("wildcard", |hook| hook.branch_filter_strategy.as_str())
        });
        let pattern = match &self.push_events_branch_filter {
            Some(pattern) => pattern.as_deref(),
            None => current.and_then(|hook| hook.push_events_branch_filter.as_deref()),
        };
        let pattern = branch_filter::validate(strategy, pattern).await?;
        Ok((strategy.to_owned(), pattern))
    }

    fn extra_events(&self, current: Option<&Hook>, default_push: bool) -> Vec<String> {
        EXTRA_EVENTS
            .into_iter()
            .filter(|&(event, field)| {
                self.other
                    .get(field)
                    .and_then(event_choice)
                    .unwrap_or_else(|| {
                        current.map_or(default_push && event == "push", |hook| hook.enabled(event))
                    })
            })
            .map(|(event, _)| event.to_owned())
            .collect()
    }

    fn validate(&self) -> WebResult<()> {
        if self.other.iter().any(|(key, value)| {
            if EXTRA_EVENTS.iter().any(|(_, field)| *field == key) {
                event_choice(value).is_none()
            } else {
                !OTHER_EVENTS.contains(&key.as_str()) || event_choice(value) != Some(false)
            }
        }) {
            return Err(bad_request("Unsupported webhook setting"));
        }
        for (value, limit) in [(&self.name, 255), (&self.description, 2048)] {
            if let Some(value) = value {
                issues::validate_text(value, limit, false)?;
            }
        }
        if self
            .token
            .as_ref()
            .is_some_and(|token| token.len() > 2048 || token.chars().any(char::is_control))
        {
            return Err(bad_request("Invalid webhook token"));
        }
        if self
            .signing_token
            .as_ref()
            .and_then(Option::as_deref)
            .is_some_and(|token| signing_key(token).is_none())
        {
            return Err(WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Invalid webhook signing token",
            ));
        }
        Ok(())
    }
}

fn event_choice(value: &Value) -> Option<bool> {
    match value {
        Value::Bool(enabled) => Some(*enabled),
        Value::Null => Some(false),
        Value::String(value) => match value.to_ascii_lowercase().as_str() {
            "1" | "true" => Some(true),
            "0" | "false" => Some(false),
            _ => None,
        },
        _ => None,
    }
}

#[derive(FromRow)]
struct Hook {
    id: i64,
    url: String,
    name: Option<String>,
    description: Option<String>,
    pipeline_events: bool,
    job_events: bool,
    deployment_events: bool,
    issues_events: bool,
    confidential_issues_events: bool,
    extra_events: Vec<String>,
    push_events_branch_filter: Option<String>,
    branch_filter_strategy: String,
    enable_ssl_verification: bool,
    encrypted_token: Option<Vec<u8>>,
    encrypted_signing_token: Option<Vec<u8>>,
    created_at: DateTime<Utc>,
}

impl Hook {
    fn enabled(&self, event: &str) -> bool {
        self.extra_events.iter().any(|enabled| enabled == event)
    }

    fn resource(&self, project: &Project) -> Value {
        let mut value = json!({
            "id": self.id, "project_id": project.api_id, "url": self.url,
            "name": self.name, "description": self.description,
            "created_at": self.created_at.to_rfc3339_opts(SecondsFormat::Millis, true),
            "pipeline_events": self.pipeline_events,
            "job_events": self.job_events,
            "deployment_events": self.deployment_events,
            "issues_events": self.issues_events,
            "confidential_issues_events": self.confidential_issues_events,
            "enable_ssl_verification": self.enable_ssl_verification,
            "alert_status": "executable", "disabled_until": null,
            "push_events_branch_filter": self.push_events_branch_filter,
            "branch_filter_strategy": self.branch_filter_strategy,
            "custom_webhook_template": null, "url_variables": [], "custom_headers": [],
            "token_present": self.encrypted_token.is_some(),
            "signing_token_present": self.encrypted_signing_token.is_some(),
        });
        for event in OTHER_EVENTS {
            value[*event] = Value::Bool(false);
        }
        for (event, field) in EXTRA_EVENTS {
            value[field] = Value::Bool(self.enabled(event));
        }
        value
    }
}

async fn maintain(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, String, Transaction<'static, Postgres>)> {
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
    if permission < Permission::Maintain {
        return Err(issues::forbidden());
    }
    access::lock_token(&mut tx, &actor, &digest).await?;
    Ok((project, actor, tx))
}

async fn get_hook(
    tx: &mut Transaction<'_, Postgres>,
    project: Uuid,
    id: i64,
    update: bool,
) -> WebResult<Hook> {
    let lock = if update { " FOR UPDATE" } else { "" };
    sqlx::query_as(&format!(
        "SELECT * FROM project_webhooks WHERE project_id=$1 AND id=$2{lock}"
    ))
    .bind(project)
    .bind(id)
    .fetch_optional(&mut **tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

fn private(value: Value) -> ([(header::HeaderName, &'static str); 1], Json<Value>) {
    ([(header::CACHE_CONTROL, "no-store")], Json(value))
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(page): Query<Pagination>,
) -> WebResult<Response> {
    let (project, _, mut tx) = maintain(&app, &headers, &id).await?;
    let page = page.validate()?;
    let count: i64 =
        sqlx::query_scalar("SELECT count(*) FROM project_webhooks WHERE project_id=$1")
            .bind(project.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let rows: Vec<Hook> = sqlx::query_as(
        "SELECT * FROM project_webhooks WHERE project_id=$1 ORDER BY id LIMIT $2 OFFSET $3",
    )
    .bind(project.id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut response = page.response(
        &app.origin,
        &uri,
        rows.iter()
            .map(|row| row.resource(&project))
            .collect::<Vec<_>>(),
        count as u64,
    )?;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    Ok(response)
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, hook)): Path<(String, i64)>,
) -> WebResult<impl IntoResponse> {
    let (project, _, mut tx) = maintain(&app, &headers, &id).await?;
    let row = get_hook(&mut tx, project.id, hook, false).await?;
    tx.commit().await.map_err(internal)?;
    Ok(private(row.resource(&project)))
}

#[derive(FromRow, Serialize)]
struct Event {
    id: i64,
    url: String,
    trigger: String,
    request_headers: Value,
    request_data: Value,
    response_headers: Value,
    response_body: String,
    execution_duration: f64,
    response_status: String,
    created_at: DateTime<Utc>,
}

fn redact_email_values(payload: &mut Value) {
    static EMAIL: LazyLock<regex::Regex> = LazyLock::new(|| {
        regex::Regex::new(
            r"\A[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\z",
        )
        .expect("the GitLab mail address pattern is valid")
    });
    match payload {
        Value::Object(fields) => fields.values_mut().for_each(redact_email_values),
        Value::Array(values) => values.iter_mut().for_each(redact_email_values),
        Value::String(value) if EMAIL.is_match(value) => *value = "[REDACTED]".to_owned(),
        _ => {}
    }
}

fn journal_payload(payload: &Value) -> Value {
    let mut payload = payload.clone();
    redact_email_values(&mut payload);
    payload
}

fn status_filter(filter: &str) -> WebResult<Vec<String>> {
    let mut accepted = Vec::new();
    for status in filter.split(',').map(str::trim) {
        let range = match status {
            "successful" => 200..300,
            "client_failure" => 400..500,
            "server_failure" => {
                accepted.push("internal error".to_owned());
                500..600
            }
            value => {
                let code = StatusCode::from_bytes(value.as_bytes())
                    .ok()
                    .filter(|code| code.canonical_reason().is_some())
                    .ok_or_else(|| bad_request("Invalid webhook event status"))?;
                accepted.push(code.as_u16().to_string());
                continue;
            }
        };
        accepted.extend(range.map(|code| code.to_string()));
    }
    accepted.sort_unstable();
    accepted.dedup();
    Ok(accepted)
}

async fn events(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, hook)): Path<(String, i64)>,
    OriginalUri(uri): OriginalUri,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let (project, _, mut tx) = maintain(&app, &headers, &id).await?;
    get_hook(&mut tx, project.id, hook, false).await?;
    let page = pagination.validate()?;
    if page.size > 20 {
        return Err(bad_request("per_page must be between 1 and 20"));
    }
    let filters: Vec<_> = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .filter(|(name, _)| matches!(name.as_ref(), "status" | "status[]"))
        .map(|(_, value)| value)
        .collect();
    let statuses = (!filters.is_empty())
        .then(|| status_filter(&filters.join(",")))
        .transpose()?;
    const FILTER: &str = "FROM project_webhook_events WHERE hook_id=$1
        AND created_at BETWEEN CURRENT_DATE - 7 AND CURRENT_TIMESTAMP
        AND ($2::text[] IS NULL OR response_status=ANY($2))";
    let count: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FILTER}"))
        .bind(hook)
        .bind(&statuses)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let mut rows: Vec<Event> = sqlx::query_as(&format!(
        "SELECT * {FILTER} ORDER BY created_at DESC,id DESC LIMIT $3 OFFSET $4"
    ))
    .bind(hook)
    .bind(&statuses)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    for event in &mut rows {
        redact_email_values(&mut event.request_data);
    }
    let mut response = page.response(&app.origin, &uri, rows, count as u64)?;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    Ok(response)
}

pub(super) async fn allow_resend(
    db: &mut PgConnection,
    project: Uuid,
    actor: &str,
) -> WebResult<bool> {
    let consumed = sqlx::query(
        "INSERT INTO project_webhook_resend_limits AS limits (project_id,actor) VALUES ($1,$2)
         ON CONFLICT (project_id,actor) DO UPDATE SET
            attempts=CASE WHEN limits.window_started<=EXCLUDED.window_started-interval '1 minute'
                THEN 1 ELSE limits.attempts+1 END,
            window_started=CASE WHEN limits.window_started<=EXCLUDED.window_started-interval '1 minute'
                THEN EXCLUDED.window_started ELSE limits.window_started END
         WHERE limits.attempts<5 OR limits.window_started<=EXCLUDED.window_started-interval '1 minute'",
    )
    .bind(project)
    .bind(actor)
    .execute(db)
    .await
    .map_err(internal)?
    .rows_affected();
    Ok(consumed != 0)
}

async fn resend(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, hook, event)): Path<(String, i64, i64)>,
) -> WebResult<Response> {
    let (project, actor, mut tx) = maintain(&app, &headers, &id).await?;
    let current = get_hook(&mut tx, project.id, hook, true).await?;
    if !allow_resend(&mut tx, project.id, &actor).await? {
        return Ok((
            StatusCode::TOO_MANY_REQUESTS,
            [
                (header::RETRY_AFTER, "60"),
                (
                    header::HeaderName::from_static("ratelimit-name"),
                    "web_hook_event_resend",
                ),
            ],
            private(json!({"message": {
                "error": "This endpoint has been requested too many times. Try again later."
            }})),
        )
            .into_response());
    }
    let saved: Option<Event> = sqlx::query_as(
        "SELECT * FROM project_webhook_events WHERE hook_id=$1 AND id=$2
        AND created_at BETWEEN CURRENT_DATE - 7 AND CURRENT_TIMESTAMP",
    )
    .bind(hook)
    .bind(event)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let Some(saved) = saved else {
        tx.commit().await.map_err(internal)?;
        return Err(missing());
    };
    if saved.url != current.url {
        tx.commit().await.map_err(internal)?;
        return Ok((
            StatusCode::UNPROCESSABLE_ENTITY,
            private(
                json!({"message": "The hook URL has changed. This log entry cannot be retried."}),
            ),
        )
            .into_response());
    }
    let key = saved.request_headers["Idempotency-Key"]
        .as_str()
        .map_or_else(|| Uuid::new_v4().to_string(), str::to_owned);
    let destination = Destination {
        hook_id: hook,
        project_id: project.id,
        url: current.url,
        encrypted_token: current.encrypted_token,
        encrypted_signing_token: current.encrypted_signing_token,
        enable_ssl_verification: current.enable_ssl_verification,
    };
    let status = destination
        .send(
            &app,
            &mut tx,
            &saved.trigger,
            &key,
            &journal_payload(&saved.request_data),
            None,
        )
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(match status {
        Some(status) => (
            StatusCode::CREATED,
            private(json!({"response_status": status})),
        )
            .into_response(),
        None => (
            StatusCode::UNPROCESSABLE_ENTITY,
            private(json!({"message": "Webhook delivery failed."})),
        )
            .into_response(),
    })
}

async fn checked_url(app: &App, url: &str) -> WebResult<String> {
    app.webhook_remote
        .webhook_url(url)
        .await
        .map(|url| url.to_string())
        .map_err(|_| {
            WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Webhook URL is invalid or disallowed",
            )
        })
}

fn encrypted(
    key: &Key,
    project: Uuid,
    scope: Scope<'_>,
    token: Option<&str>,
) -> WebResult<Option<Vec<u8>>> {
    token
        .filter(|token| !token.is_empty())
        .map(|token| key.seal(project, "", scope, token).map_err(internal))
        .transpose()
}

fn signing_key(token: &str) -> Option<[u8; 32]> {
    let encoded = token.strip_prefix("whsec_")?;
    if encoded.len() != 44 {
        return None;
    }
    STANDARD.decode(encoded).ok()?.try_into().ok()
}

fn signature(key: &[u8; 32], id: &str, timestamp: &str, body: &[u8]) -> String {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts a 32-byte key");
    mac.update(id.as_bytes());
    mac.update(b".");
    mac.update(timestamp.as_bytes());
    mac.update(b".");
    mac.update(body);
    format!("v1,{}", STANDARD.encode(mac.finalize().into_bytes()))
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(changes): Input<Changes>,
) -> WebResult<impl IntoResponse> {
    let (project, _, mut tx) = maintain(&app, &headers, &id).await?;
    changes.validate()?;
    let url = checked_url(
        &app,
        changes
            .url
            .as_deref()
            .ok_or_else(|| bad_request("Webhook URL is required"))?,
    )
    .await?;
    let row = insert_hook(&mut tx, &app.ci_key, project.id, url, changes, None).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, private(row.resource(&project))))
}

async fn insert_hook(
    db: &mut PgConnection,
    key: &Key,
    project: Uuid,
    url: String,
    changes: Changes,
    created_at: Option<DateTime<Utc>>,
) -> WebResult<Hook> {
    let (strategy, branch_filter) = changes.branch_options(None).await?;
    let extra_events = changes.extra_events(None, created_at.is_none());
    let mut row: Hook = sqlx::query_as(
        "INSERT INTO project_webhooks(project_id,url,name,description,pipeline_events,enable_ssl_verification,
             job_events,deployment_events,issues_events,confidential_issues_events,created_at,
             extra_events,branch_filter_strategy,push_events_branch_filter)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,coalesce($11,now()),$12,$13,$14) RETURNING *",
    ).bind(project).bind(url).bind(changes.name).bind(changes.description)
        .bind(changes.pipeline_events.unwrap_or(false)).bind(changes.enable_ssl_verification.unwrap_or(true))
        .bind(changes.job_events.unwrap_or(false))
        .bind(changes.deployment_events.unwrap_or(false))
        .bind(changes.issues_events.unwrap_or(false))
        .bind(changes.confidential_issues_events.unwrap_or(false))
        .bind(created_at)
        .bind(extra_events).bind(strategy).bind(branch_filter)
        .fetch_one(&mut *db).await.map_err(internal)?;
    row.encrypted_token = encrypted(
        key,
        project,
        Scope::ProjectWebhook(row.id),
        changes.token.as_deref(),
    )?;
    row.encrypted_signing_token = encrypted(
        key,
        project,
        Scope::ProjectWebhookSigning(row.id),
        changes.signing_token.as_ref().and_then(Option::as_deref),
    )?;
    if row.encrypted_token.is_some() || row.encrypted_signing_token.is_some() {
        sqlx::query(
            "UPDATE project_webhooks SET encrypted_token=$2,encrypted_signing_token=$3 WHERE id=$1",
        )
        .bind(row.id)
        .bind(&row.encrypted_token)
        .bind(&row.encrypted_signing_token)
        .execute(db)
        .await
        .map_err(internal)?;
    }
    Ok(row)
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, hook)): Path<(String, i64)>,
    Input(changes): Input<Changes>,
) -> WebResult<impl IntoResponse> {
    let (project, _, mut tx) = maintain(&app, &headers, &id).await?;
    changes.validate()?;
    let current = get_hook(&mut tx, project.id, hook, true).await?;
    let (strategy, branch_filter) = changes.branch_options(Some(&current)).await?;
    let extra_events = changes.extra_events(Some(&current), false);
    let url = match changes.url {
        Some(url) => checked_url(&app, &url).await?,
        None => current.url.clone(),
    };
    let moved = url != current.url;
    let token = match changes.token {
        Some(token) => encrypted(
            &app.ci_key,
            project.id,
            Scope::ProjectWebhook(hook),
            Some(&token),
        )?,
        None if moved => None,
        None => current.encrypted_token,
    };
    let signing_token = match changes.signing_token {
        Some(token) => encrypted(
            &app.ci_key,
            project.id,
            Scope::ProjectWebhookSigning(hook),
            token.as_deref(),
        )?,
        None => current.encrypted_signing_token,
    };
    let pipelines = changes.pipeline_events.unwrap_or(current.pipeline_events);
    let jobs = changes.job_events.unwrap_or(current.job_events);
    let deployments = changes
        .deployment_events
        .unwrap_or(current.deployment_events);
    let public_issues = changes.issues_events.unwrap_or(current.issues_events);
    let confidential_issues = changes
        .confidential_issues_events
        .unwrap_or(current.confidential_issues_events);
    let row: Hook = sqlx::query_as(
        "UPDATE project_webhooks SET url=$2,name=$3,description=$4,pipeline_events=$5,
         enable_ssl_verification=$6,encrypted_token=$7,job_events=$8,deployment_events=$9,
         encrypted_signing_token=$10,issues_events=$11,confidential_issues_events=$12,
         extra_events=$13,branch_filter_strategy=$14,push_events_branch_filter=$15 WHERE id=$1 RETURNING *",
    )
    .bind(hook)
    .bind(url)
    .bind(changes.name.or(current.name))
    .bind(changes.description.or(current.description))
    .bind(pipelines)
    .bind(
        changes
            .enable_ssl_verification
            .unwrap_or(current.enable_ssl_verification),
    )
    .bind(token)
    .bind(jobs)
    .bind(deployments)
    .bind(signing_token)
    .bind(public_issues)
    .bind(confidential_issues)
    .bind(extra_events)
    .bind(strategy)
    .bind(branch_filter)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    sqlx::query(
        "DELETE FROM pipeline_webhook_deliveries d USING project_webhooks h
         WHERE h.id=$1 AND d.hook_id=h.id AND ($2 OR NOT project_webhook_subscribed(h,d.event_type))",
    )
    .bind(hook)
    .bind(moved)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(private(row.resource(&project)))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, hook)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (project, _, mut tx) = maintain(&app, &headers, &id).await?;
    let removed = sqlx::query("DELETE FROM project_webhooks WHERE project_id=$1 AND id=$2")
        .bind(project.id)
        .bind(hook)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if removed.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(crate) async fn subscribed(
    db: &mut PgConnection,
    project: Uuid,
    event: &'static str,
) -> sqlx::Result<bool> {
    if event != "repository_update" {
        let project_subscribed: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM project_webhooks h
             WHERE project_id=$1 AND project_webhook_subscribed(h,$2))",
        )
        .bind(project)
        .bind(event)
        .fetch_one(&mut *db)
        .await?;
        if project_subscribed || delivery::subscribed(db, project, event).await? {
            return Ok(true);
        }
    }
    system::subscribed(db, event).await
}

pub(crate) async fn enqueue(
    db: &mut PgConnection,
    project: Uuid,
    event: &'static str,
    payload: &Value,
) -> sqlx::Result<()> {
    if event != "repository_update" {
        let hooks: Vec<(i64, String, Option<String>)> = sqlx::query_as(
            "SELECT id,branch_filter_strategy,push_events_branch_filter FROM project_webhooks h
             WHERE project_id=$1 AND project_webhook_subscribed(h,$2) ORDER BY id FOR SHARE",
        )
        .bind(project)
        .bind(event)
        .fetch_all(&mut *db)
        .await?;
        let eligible: Vec<i64> = hooks
            .into_iter()
            .filter_map(|(id, strategy, filter)| {
                (event != "push" || matches_push_branch(&strategy, filter.as_ref(), payload))
                    .then_some(id)
            })
            .collect();
        if !eligible.is_empty() {
            sqlx::query(
                "INSERT INTO pipeline_webhook_deliveries(hook_id,event_id,event_type,payload)
                 SELECT id,gen_random_uuid(),$2,$3 FROM unnest($1::bigint[]) AS id",
            )
            .bind(eligible)
            .bind(event)
            .bind(payload)
            .execute(&mut *db)
            .await?;
        }
    }
    delivery::enqueue(db, project, event, payload).await?;
    system::enqueue_project_event(db, event, payload).await
}

fn matches_push_branch(strategy: &str, filter: Option<&String>, payload: &Value) -> bool {
    payload["ref"]
        .as_str()
        .is_some_and(|reference| branch_filter::matches(strategy, filter, reference))
}

#[derive(FromRow)]
struct Delivery {
    id: i64,
    event_id: Uuid,
    event_type: String,
    payload: Value,
    attempts: i16,
    branch_filter_strategy: String,
    push_events_branch_filter: Option<String>,
    #[sqlx(flatten)]
    destination: Destination,
}

#[derive(FromRow)]
struct Destination {
    hook_id: i64,
    project_id: Uuid,
    url: String,
    encrypted_token: Option<Vec<u8>>,
    encrypted_signing_token: Option<Vec<u8>>,
    enable_ssl_verification: bool,
}

pub(super) fn prepare_ci_payload(
    app: &App,
    payload: &mut Value,
    event: &str,
    project: &Url,
) -> Result<&'static str> {
    Ok(match event {
        "pipeline" => {
            let pipeline = payload["object_attributes"]["id"]
                .as_i64()
                .context("webhook pipeline ID missing")?;
            let sha = payload["commit"]["id"]
                .as_str()
                .context("webhook commit missing")?;
            payload["commit"]["url"] = json!(format!("{project}/-/commit/{sha}"));
            payload["object_attributes"]["url"] =
                json!(format!("{project}/-/pipelines/{pipeline}"));
            "pipeline_hooks"
        }
        "job" => {
            let path = payload["project"]["path_with_namespace"]
                .as_str()
                .context("missing project path")?;
            let http = format!("{project}.git");
            let ssh = app.ssh_info.as_ref().map(|info| {
                format!(
                    "ssh://git@{}:{}/{path}.git",
                    project.host().unwrap(),
                    info.port
                )
            });
            payload["repository"]["homepage"] = json!(project.as_str());
            payload["repository"]["url"] = json!(ssh.as_deref().unwrap_or(&http));
            payload["repository"]["git_http_url"] = json!(http);
            payload["repository"]["git_ssh_url"] = json!(ssh);
            if let Some(source) = payload.get_mut("source_pipeline") {
                source["project"]["web_url"] = json!(project.as_str());
            }
            "job_hooks"
        }
        _ => anyhow::bail!("invalid CI event"),
    })
}

impl Delivery {
    async fn deployment(&mut self, app: &App, project: &Url) -> Result<()> {
        let sha = self
            .payload
            .as_object_mut()
            .and_then(|payload| payload.remove("sha"));
        let sha = sha
            .as_ref()
            .and_then(Value::as_str)
            .filter(|sha| sha.len() == 40 && sha.bytes().all(|byte| byte.is_ascii_hexdigit()))
            .context("invalid deployment commit ID")?;
        let job = self.payload["deployable_id"].as_i64();
        let actor = self.payload["user"]["username"]
            .as_str()
            .context("deployment user missing")?;
        let user = app.origin.join(actor)?;
        let repo = Repo::authorized(
            app,
            actor.to_owned(),
            self.destination.project_id,
            Permission::Read,
        )
        .map_err(|error| anyhow::anyhow!(error.1))?;
        let title = repo
            .output(
                &["log", "-1", "--no-show-signature", "--format=%s", sha, "--"],
                32 * 1024,
            )
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?;
        self.payload["commit_url"] =
            json!(title.as_ref().map(|_| format!("{project}/-/commit/{sha}")));
        self.payload["commit_title"] = json!(title.map(|raw| {
            String::from_utf8_lossy(&raw)
                .trim_end_matches('\n')
                .to_owned()
        }));
        self.payload["deployable_url"] = json!(job.map(|job| format!("{project}/-/jobs/{job}")));
        self.payload["user_url"] = json!(user.as_str());
        self.payload["project"]["git_http_url"] = json!(format!("{project}.git"));
        Ok(())
    }

    async fn deliver(&mut self, app: &App, tx: &mut Transaction<'_, Postgres>) -> Result<()> {
        let path = self.payload["project"]["path_with_namespace"]
            .as_str()
            .context("webhook project path missing")?;
        let project = app.origin.join(path)?;
        let trigger = match self.event_type.as_str() {
            "pipeline" | "job" => {
                prepare_ci_payload(app, &mut self.payload, &self.event_type, &project)?
            }
            "deployment" => {
                self.deployment(app, &project).await?;
                "deployment_hooks"
            }
            "issue" => "issue_hooks",
            "confidential_issue" => "confidential_issue_hooks",
            "push" => "push_hooks",
            "tag_push" => "tag_push_hooks",
            "merge_request" => "merge_request_hooks",
            "note" => "note_hooks",
            "confidential_note" => "confidential_note_hooks",
            "release" => "release_hooks",
            _ => anyhow::bail!("invalid webhook event type"),
        };
        if self.payload["project"]["web_url"].is_null() {
            self.payload["project"]["web_url"] = json!(project.as_str());
        }
        self.destination
            .send(
                app,
                tx,
                trigger,
                &self.event_id.to_string(),
                &self.payload,
                Some(self.id),
            )
            .await?;
        Ok(())
    }
}

impl Destination {
    async fn send(
        &self,
        app: &App,
        tx: &mut Transaction<'_, Postgres>,
        trigger: &str,
        key: &str,
        payload: &Value,
        queued: Option<i64>,
    ) -> Result<Option<u16>> {
        let event = match trigger {
            "pipeline_hooks" => "Pipeline Hook",
            "job_hooks" => "Job Hook",
            "deployment_hooks" => "Deployment Hook",
            "issue_hooks" => "Issue Hook",
            "confidential_issue_hooks" => "Confidential Issue Hook",
            "push_hooks" => "Push Hook",
            "tag_push_hooks" => "Tag Push Hook",
            "merge_request_hooks" => "Merge Request Hook",
            "note_hooks" => "Note Hook",
            "confidential_note_hooks" => "Confidential Note Hook",
            "release_hooks" => "Release Hook",
            _ => anyhow::bail!("invalid webhook trigger"),
        };
        let body = serde_json::to_vec(payload)?;
        ensure!(
            body.len() <= REQUEST_BODY_LIMIT,
            "webhook payload exceeds 25 MiB"
        );
        let timestamp = Utc::now().timestamp().to_string();
        let mut headers = vec![
            ("Content-Type", "application/json".to_owned()),
            (
                "User-Agent",
                concat!("GitCrab/", env!("CARGO_PKG_VERSION")).to_owned(),
            ),
            ("X-Gitlab-Event", event.to_owned()),
            (
                "X-Gitlab-Instance",
                app.origin.as_str().trim_end_matches('/').to_owned(),
            ),
            ("X-Gitlab-Webhook-UUID", Uuid::new_v4().to_string()),
            ("Idempotency-Key", key.to_owned()),
            ("webhook-id", key.to_owned()),
            ("webhook-timestamp", timestamp.clone()),
        ];
        if let Some(ciphertext) = &self.encrypted_token {
            let token = app.ci_key.open(
                self.project_id,
                "",
                Scope::ProjectWebhook(self.hook_id),
                ciphertext,
            )?;
            headers.push(("X-Gitlab-Token", token));
        }
        if let Some(ciphertext) = &self.encrypted_signing_token {
            let token = app.ci_key.open(
                self.project_id,
                "",
                Scope::ProjectWebhookSigning(self.hook_id),
                ciphertext,
            )?;
            let signing_key =
                signing_key(&token).context("invalid stored webhook signing token")?;
            headers.push((
                "webhook-signature",
                signature(&signing_key, key, &timestamp, &body),
            ));
        }
        let attempt = queued.map(|queue_id| crate::cutover::dispatch::Attempt {
            destination: "project_hook",
            queue_id,
            part: 0,
            source_id: key,
            object_id: crate::cutover::dispatch::object_id(payload),
            object_kind: trigger,
        });
        if let Some(attempt) = &attempt {
            attempt.claim(&app.db, &body, None).await?;
        }
        let started = Instant::now();
        let response = app
            .webhook_remote
            .post_webhook(
                Url::parse(&self.url)?,
                &headers,
                &body,
                self.enable_ssl_verification,
            )
            .await;
        let duration = started.elapsed().as_secs_f64();
        let mut request_headers: BTreeMap<_, _> = headers.into_iter().collect();
        if let Some(token) = request_headers.get_mut("X-Gitlab-Token") {
            *token = "[REDACTED]".to_owned();
        }
        let (status, response_headers, response_body) = match response {
            Ok(response) => (
                Some(response.status),
                json!(response.headers),
                response.body,
            ),
            Err(_) => (None, json!({}), String::new()),
        };
        sqlx::query(
            "INSERT INTO project_webhook_events(hook_id,url,trigger,request_headers,request_data,
                    response_headers,response_body,execution_duration,response_status)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        )
        .bind(self.hook_id)
        .bind(&self.url)
        .bind(trigger)
        .bind(json!(request_headers))
        .bind(journal_payload(payload))
        .bind(response_headers)
        .bind(response_body)
        .bind(duration)
        .bind(status.map_or_else(|| "internal error".to_owned(), |status| status.to_string()))
        .execute(&mut **tx)
        .await?;
        if let Some(attempt) = attempt {
            attempt.hook_response(tx, status).await?;
        }
        Ok(status)
    }
}

async fn next(app: &App) -> Result<bool> {
    let mut tx = app.db.begin().await?;
    let delivery: Option<Delivery> = sqlx::query_as(
        "SELECT d.*,h.project_id,h.url,h.encrypted_token,h.encrypted_signing_token,h.enable_ssl_verification,
                h.branch_filter_strategy,h.push_events_branch_filter
         FROM pipeline_webhook_deliveries d JOIN project_webhooks h ON h.id=d.hook_id
         WHERE project_webhook_subscribed(h,d.event_type)
         AND d.available_at<=clock_timestamp()
         AND NOT EXISTS (SELECT FROM pipeline_webhook_deliveries earlier WHERE earlier.hook_id=d.hook_id AND earlier.id<d.id)
         ORDER BY d.available_at,d.id LIMIT 1 FOR UPDATE OF h,d SKIP LOCKED",
    ).fetch_optional(&mut *tx).await?;
    let Some(mut delivery) = delivery else {
        tx.commit().await?;
        return Ok(false);
    };
    let filtered = delivery.event_type == "push"
        && !matches_push_branch(
            &delivery.branch_filter_strategy,
            delivery.push_events_branch_filter.as_ref(),
            &delivery.payload,
        );
    // A recorded HTTP response or transport failure finishes this delivery. If the
    // process dies before commit, the same pending row is sent with the same key.
    if filtered || delivery.deliver(app, &mut tx).await.is_ok() || delivery.attempts >= 2 {
        sqlx::query("DELETE FROM pipeline_webhook_deliveries WHERE id=$1")
            .bind(delivery.id)
            .execute(&mut *tx)
            .await?;
    } else {
        sqlx::query(
            "UPDATE pipeline_webhook_deliveries SET attempts=attempts+1,
             available_at=clock_timestamp()+make_interval(secs=>2*(attempts+1)) WHERE id=$1",
        )
        .bind(delivery.id)
        .execute(&mut *tx)
        .await?;
    }
    tx.commit().await?;
    Ok(true)
}

pub(crate) async fn worker(app: App) {
    let system = async {
        let mut next_expiry = Instant::now();
        loop {
            if Instant::now() >= next_expiry {
                if system::expire(&app).await.is_err() {
                    eprintln!("expired system webhook history could not be removed");
                }
                next_expiry = Instant::now() + Duration::from_secs(60);
            }
            let delivery = system::next(&app).await;
            app.probe.workers.system_webhook.record(delivery.is_ok());
            match delivery {
                Ok(true) => continue,
                Ok(false) => {}
                Err(_) => eprintln!("system webhook queue could not be processed"),
            }
            tokio::time::sleep(Duration::from_millis(250)).await;
        }
    };
    tokio::join!(project_worker(&app), system, delivery::worker(&app));
}

async fn project_worker(app: &App) {
    let mut next_expiry = Instant::now();
    loop {
        if Instant::now() >= next_expiry {
            let expired = sqlx::query(
                "DELETE FROM project_webhook_events WHERE id IN (
                SELECT id FROM project_webhook_events WHERE created_at<CURRENT_DATE-7
                ORDER BY created_at,id LIMIT 1000)",
            )
            .execute(&app.db)
            .await;
            next_expiry = Instant::now() + Duration::from_secs(60);
            if expired.is_err() {
                eprintln!("expired webhook history could not be removed");
            }
            if sqlx::query(
                "DELETE FROM integration_hook_logs WHERE id IN (
                SELECT id FROM integration_hook_logs WHERE created_at<CURRENT_DATE-7
                ORDER BY created_at,id LIMIT 1000)",
            )
            .execute(&app.db)
            .await
            .is_err()
            {
                eprintln!("expired integration history could not be removed");
            }
            let expired_limits = sqlx::query(
                "DELETE FROM project_webhook_resend_limits AS limits USING (
                    SELECT project_id,actor FROM project_webhook_resend_limits
                    WHERE window_started<statement_timestamp()-interval '5 minutes'
                    ORDER BY window_started LIMIT 1000
                    FOR UPDATE SKIP LOCKED
                ) AS expired
                WHERE limits.project_id=expired.project_id AND limits.actor=expired.actor",
            )
            .execute(&app.db)
            .await;
            if expired_limits.is_err() {
                eprintln!("expired webhook resend limits could not be removed");
            }
        }
        let delivery = next(app).await;
        app.probe.workers.webhook.record(delivery.is_ok());
        match delivery {
            Ok(true) => continue,
            Ok(false) => {}
            Err(_) => eprintln!("project webhook queue could not be processed"),
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn signing_tokens_require_a_canonical_padded_32_byte_key() {
        let key = [b'a'; 32];
        let token = format!("whsec_{}", STANDARD.encode(key));
        assert_eq!(signing_key(&token), Some(key));
        assert!(signing_key(token.trim_end_matches('=')).is_none());
        assert!(signing_key(&format!("whsec_{}B=", "A".repeat(42))).is_none());
        assert!(signing_key(&STANDARD.encode(key)).is_none());
    }

    #[test]
    fn signing_hashes_the_exact_json_bytes_with_the_event_id_and_timestamp() {
        // Exercise the configured token format as well as the exact wire bytes.
        // The known-answer vector uses 32 ASCII 'a' bytes.
        let token = format!("whsec_{}", STANDARD.encode([b'a'; 32]));
        let key = signing_key(&token).unwrap();
        assert_eq!(
            signature(&key, "event", "1700000000", br#"{"value":1}"#),
            "v1,hfWGJJ2DmYzfcmRBsDRvPhLIHLB5SF9+Y4pjKRX1xW0="
        );
    }

    #[test]
    fn masks_email_values_in_the_journal_without_altering_outbound_data() {
        let payload = json!({
            "commits": [{"author": {"email": "dev+git@example.test"}}],
            "recipients": ["other@example.test", 4, null],
            "description": "Contact dev@example.test",
        });
        assert_eq!(
            journal_payload(&payload),
            json!({
                "commits": [{"author": {"email": "[REDACTED]"}}],
                "recipients": ["[REDACTED]", 4, null],
                "description": "Contact dev@example.test",
            })
        );
        assert_eq!(
            payload["commits"][0]["author"]["email"],
            "dev+git@example.test"
        );
    }
}
