use super::{
    REQUEST_BODY_LIMIT, branch_filter, checked_url, encrypted, journal_payload, private, signature,
    signing_key,
};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, internal, missing},
    ci::secrets::{Key, Scope},
    v4::{Pagination, admin_accounts::admin_transaction, bad_request, input::Input, issues},
};
use anyhow::{Context, Result, ensure};
use axum::{
    Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection};
use std::{collections::BTreeMap, time::Instant};
use url::Url;
use uuid::Uuid;

mod admin;
pub(crate) use admin::routes as web_routes;

pub(super) fn routes() -> Router<App> {
    Router::new().route("/hooks", get(list).post(create)).route(
        "/hooks/{hook}",
        get(detail).put(update).post(test).delete(remove),
    )
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Changes {
    url: Option<String>,
    #[serde(default, deserialize_with = "crate::v4::present")]
    name: Option<Option<String>>,
    #[serde(default, deserialize_with = "crate::v4::present")]
    description: Option<Option<String>>,
    #[serde(default, deserialize_with = "crate::v4::present")]
    token: Option<Option<String>>,
    #[serde(default, deserialize_with = "crate::v4::present")]
    signing_token: Option<Option<String>>,
    push_events: Option<bool>,
    tag_push_events: Option<bool>,
    merge_requests_events: Option<bool>,
    repository_update_events: Option<bool>,
    enable_ssl_verification: Option<bool>,
    #[serde(default, deserialize_with = "crate::v4::present")]
    push_events_branch_filter: Option<Option<String>>,
    branch_filter_strategy: Option<String>,
}

#[derive(FromRow)]
struct Hook {
    id: i64,
    url: String,
    name: Option<String>,
    description: Option<String>,
    encrypted_token: Option<Vec<u8>>,
    encrypted_signing_token: Option<Vec<u8>>,
    push_events: bool,
    tag_push_events: bool,
    merge_requests_events: bool,
    repository_update_events: bool,
    enable_ssl_verification: bool,
    branch_filter_strategy: String,
    push_events_branch_filter: Option<String>,
    created_at: DateTime<Utc>,
}

impl Hook {
    fn resource(&self) -> Value {
        json!({
            "id": self.id, "organization_id": 1,
            "url": self.url, "name": self.name, "description": self.description,
            "created_at": self.created_at.to_rfc3339_opts(SecondsFormat::Millis, true),
            "push_events": self.push_events, "tag_push_events": self.tag_push_events,
            "merge_requests_events": self.merge_requests_events, "repository_update_events": self.repository_update_events,
            "enable_ssl_verification": self.enable_ssl_verification,
            "alert_status": "executable", "disabled_until": null,
            "branch_filter_strategy": self.branch_filter_strategy, "push_events_branch_filter": self.push_events_branch_filter,
            "custom_webhook_template": null, "url_variables": [], "custom_headers": [],
            "token_present": self.encrypted_token.is_some(), "signing_token_present": self.encrypted_signing_token.is_some(),
        })
    }

    async fn save(mut self, app: &App, db: &mut PgConnection, changes: Changes) -> WebResult<Self> {
        let prior_url = self.url.clone();
        for (field, limit) in [(&changes.name, 255), (&changes.description, 2048)] {
            if let Some(Some(value)) = field {
                issues::validate_text(value, limit, false)?;
            }
        }
        if let Some(Some(token)) = changes.token.as_ref()
            && (token.len() > 2048 || token.chars().any(char::is_control))
        {
            return Err(bad_request("Invalid webhook token"));
        }
        if let Some(Some(token)) = changes.signing_token.as_ref()
            && signing_key(token).is_none()
        {
            return Err(WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Invalid webhook signing token",
            ));
        }
        if let Some(url) = changes.url {
            let url = checked_url(app, &url).await?;
            if self.url != url {
                self.encrypted_token = None;
            }
            self.url = url;
        }
        if let Some(name) = changes.name {
            self.name = name;
        }
        if let Some(description) = changes.description {
            self.description = description;
        }
        if let Some(token) = changes.token {
            self.encrypted_token =
                system_secret(&app.ci_key, Scope::SystemWebhook(self.id), token.as_deref())?;
        }
        if let Some(token) = changes.signing_token {
            self.encrypted_signing_token = system_secret(
                &app.ci_key,
                Scope::SystemWebhookSigning(self.id),
                token.as_deref(),
            )?;
        }
        self.push_events = changes.push_events.unwrap_or(self.push_events);
        self.tag_push_events = changes.tag_push_events.unwrap_or(self.tag_push_events);
        self.merge_requests_events = changes
            .merge_requests_events
            .unwrap_or(self.merge_requests_events);
        self.repository_update_events = changes
            .repository_update_events
            .unwrap_or(self.repository_update_events);
        self.enable_ssl_verification = changes
            .enable_ssl_verification
            .unwrap_or(self.enable_ssl_verification);
        if let Some(strategy) = changes.branch_filter_strategy {
            self.branch_filter_strategy = strategy;
        }
        if let Some(filter) = changes.push_events_branch_filter {
            self.push_events_branch_filter = filter;
        }
        self.push_events_branch_filter = branch_filter::validate(
            &self.branch_filter_strategy,
            self.push_events_branch_filter.as_deref(),
        )
        .await?;
        sqlx::query(
            "UPDATE system_webhooks SET url=$2,name=$3,description=$4,encrypted_token=$5,encrypted_signing_token=$6,
                    push_events=$7,tag_push_events=$8,merge_requests_events=$9,repository_update_events=$10,
                    enable_ssl_verification=$11,branch_filter_strategy=$12,push_events_branch_filter=$13 WHERE id=$1",
        )
        .bind(self.id).bind(&self.url).bind(&self.name).bind(&self.description)
        .bind(&self.encrypted_token).bind(&self.encrypted_signing_token).bind(self.push_events)
        .bind(self.tag_push_events).bind(self.merge_requests_events).bind(self.repository_update_events)
        .bind(self.enable_ssl_verification).bind(&self.branch_filter_strategy).bind(&self.push_events_branch_filter)
        .execute(&mut *db).await.map_err(internal)?;
        sqlx::query("DELETE FROM system_webhook_deliveries WHERE hook_id=$1 AND ($2
            OR (event_type='push' AND NOT $3) OR (event_type='tag_push' AND NOT $4)
            OR (event_type='merge_request' AND NOT $5) OR (event_type='repository_update' AND NOT $6))")
            .bind(self.id).bind(self.url != prior_url).bind(self.push_events).bind(self.tag_push_events)
            .bind(self.merge_requests_events).bind(self.repository_update_events)
            .execute(db).await.map_err(internal)?;
        Ok(self)
    }
}

fn system_secret(key: &Key, scope: Scope<'_>, token: Option<&str>) -> WebResult<Option<Vec<u8>>> {
    encrypted(key, Uuid::nil(), scope, token)
}

async fn get_hook(db: &mut PgConnection, id: i64, lock: bool) -> WebResult<Hook> {
    let query = if lock {
        "SELECT * FROM system_webhooks WHERE id=$1 FOR UPDATE"
    } else {
        "SELECT * FROM system_webhooks WHERE id=$1"
    };
    sqlx::query_as(query)
        .bind(id)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn rate_limit(db: &mut PgConnection, actor: &str, action: &str, limit: i32) -> WebResult<()> {
    let count: Option<i32> = sqlx::query_scalar(
        "INSERT INTO system_webhook_rate_limits AS limits(actor,operation) VALUES($1,$2)
         ON CONFLICT(actor,operation) DO UPDATE SET
         count=CASE WHEN limits.window_started<=statement_timestamp()-interval '1 minute' THEN 1 ELSE limits.count+1 END,
         window_started=CASE WHEN limits.window_started<=statement_timestamp()-interval '1 minute'
             THEN statement_timestamp() ELSE limits.window_started END
         WHERE limits.count<$3 OR limits.window_started<=statement_timestamp()-interval '1 minute'
         RETURNING count",
    ).bind(actor).bind(action).bind(limit).fetch_optional(db).await.map_err(internal)?;
    if count.is_none() {
        return Err(WebError(
            StatusCode::TOO_MANY_REQUESTS,
            "Webhook operation rate limit exceeded",
        ));
    }
    Ok(())
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(page): Query<Pagination>,
) -> WebResult<Response> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let page = page.validate()?;
    let count: i64 = sqlx::query_scalar("SELECT count(*) FROM system_webhooks")
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let hooks: Vec<Hook> =
        sqlx::query_as("SELECT * FROM system_webhooks ORDER BY id LIMIT $1 OFFSET $2")
            .bind(i64::from(page.size))
            .bind(page.offset() as i64)
            .fetch_all(&mut *tx)
            .await
            .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut response = page.response(
        &app.origin,
        &uri,
        hooks.iter().map(Hook::resource).collect::<Vec<_>>(),
        count as u64,
    )?;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    Ok(response)
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Input(changes): Input<Changes>,
) -> WebResult<impl IntoResponse> {
    let (actor, _) = authenticated_v4(&app.db, &headers).await?;
    let mut tx = admin_transaction(&app, &headers).await?;
    let hook = add_hook(&app, &mut tx, &actor, changes).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, private(hook.resource())))
}

async fn add_hook(
    app: &App,
    db: &mut PgConnection,
    actor: &str,
    mut changes: Changes,
) -> WebResult<Hook> {
    rate_limit(db, actor, "create", 5).await?;
    let url = checked_url(
        app,
        changes
            .url
            .take()
            .as_deref()
            .ok_or_else(|| bad_request("Webhook URL is required"))?,
    )
    .await?;
    let hook: Hook = sqlx::query_as("INSERT INTO system_webhooks(url) VALUES($1) RETURNING *")
        .bind(url)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
    hook.save(app, db, changes).await
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<impl IntoResponse> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let hook = get_hook(&mut tx, id, false).await?;
    tx.commit().await.map_err(internal)?;
    Ok(private(hook.resource()))
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
    Input(changes): Input<Changes>,
) -> WebResult<impl IntoResponse> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let hook = get_hook(&mut tx, id, true)
        .await?
        .save(&app, &mut tx, changes)
        .await?;
    tx.commit().await.map_err(internal)?;
    Ok(private(hook.resource()))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<StatusCode> {
    let mut tx = admin_transaction(&app, &headers).await?;
    remove_hook(&mut tx, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn remove_hook(db: &mut PgConnection, id: i64) -> WebResult<()> {
    let count = sqlx::query("DELETE FROM system_webhooks WHERE id=$1")
        .bind(id)
        .execute(db)
        .await
        .map_err(internal)?
        .rows_affected();
    if count == 0 {
        return Err(missing());
    }
    Ok(())
}

async fn test(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<impl IntoResponse> {
    let mut tx = admin_transaction(&app, &headers).await?;
    let hook = get_hook(&mut tx, id, true).await?;
    let payload = json!({"event_name":"project_create","name":"Ruby","path":"ruby","project_id":1,
        "owner_name":"Someone","owner_email":"example@gitlabhq.com"});
    send(&app, &mut tx, &hook, Uuid::new_v4(), &payload, None)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, private(payload)))
}

fn flag(event: &str) -> Option<&'static str> {
    match event {
        "push" => Some("push_events"),
        "tag_push" => Some("tag_push_events"),
        "merge_request" => Some("merge_requests_events"),
        "repository_update" => Some("repository_update_events"),
        _ => None,
    }
}

pub(in crate::v4) async fn subscribed(db: &mut PgConnection, event: &str) -> sqlx::Result<bool> {
    let Some(flag) = flag(event) else {
        return Ok(false);
    };
    sqlx::query_scalar(&format!(
        "SELECT EXISTS(SELECT FROM system_webhooks WHERE {flag})"
    ))
    .fetch_one(db)
    .await
}

pub(in crate::v4) async fn enqueue_project_event(
    db: &mut PgConnection,
    event: &str,
    payload: &Value,
) -> sqlx::Result<()> {
    let Some(flag) = flag(event) else {
        return Ok(());
    };
    let rows: Vec<(i64,String,Option<String>)> = sqlx::query_as(&format!(
        "SELECT id,branch_filter_strategy,push_events_branch_filter FROM system_webhooks WHERE {flag} ORDER BY id FOR SHARE",
    )).fetch_all(&mut *db).await?;
    let reference = payload["ref"].as_str().unwrap_or_default();
    let hook_ids: Vec<_> = rows
        .into_iter()
        .filter(|(_, strategy, pattern)| {
            event != "push" || branch_filter::matches(strategy, pattern.as_ref(), reference)
        })
        .map(|(id, _, _)| id)
        .collect();
    if !hook_ids.is_empty() {
        sqlx::query("INSERT INTO system_webhook_deliveries(hook_id,event_type,payload) SELECT unnest($1::bigint[]),$2,$3")
            .bind(hook_ids).bind(event).bind(payload).execute(db).await?;
    }
    Ok(())
}

pub(super) async fn next(app: &App) -> Result<bool> {
    let mut tx = app.db.begin().await?;
    let delivery: Option<(i64, i64, Uuid, String, Value, i16)> = sqlx::query_as(
        "SELECT d.id,d.hook_id,d.event_id,d.event_type,d.payload,d.attempts FROM system_webhook_deliveries d
         JOIN system_webhooks h ON h.id=d.hook_id
         WHERE d.available_at<=statement_timestamp()
           AND NOT EXISTS (SELECT FROM system_webhook_deliveries earlier WHERE earlier.hook_id=d.hook_id AND earlier.id<d.id)
         ORDER BY d.id LIMIT 1 FOR UPDATE OF d,h SKIP LOCKED",
    ).fetch_optional(&mut *tx).await?;
    let Some((id, hook_id, event_id, event, payload, attempts)) = delivery else {
        return Ok(false);
    };
    let hook = get_hook(&mut tx, hook_id, false)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
    let should_send = event != "push"
        || branch_filter::matches(
            &hook.branch_filter_strategy,
            hook.push_events_branch_filter.as_ref(),
            payload["ref"].as_str().unwrap_or_default(),
        );
    let failed = should_send
        && send(app, &mut tx, &hook, event_id, &payload, Some((id, &event)))
            .await
            .is_err();
    if failed && attempts < 2 {
        sqlx::query(
            "UPDATE system_webhook_deliveries SET attempts=attempts+1,
            available_at=statement_timestamp()+make_interval(secs=>2*(attempts+1)) WHERE id=$1",
        )
        .bind(id)
        .execute(&mut *tx)
        .await?;
    } else {
        if failed {
            sqlx::query("INSERT INTO system_webhook_events(hook_id,event_id,request_headers,request_data,response_status,
                response_body,response_headers,execution_duration,url) VALUES($1,$2,'{}','{}','internal error','','{}',0,$3)")
                .bind(hook_id).bind(event_id).bind(&hook.url).execute(&mut *tx).await?;
        }
        sqlx::query("DELETE FROM system_webhook_deliveries WHERE id=$1")
            .bind(id)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;
    Ok(true)
}

pub(super) async fn expire(app: &App) -> Result<()> {
    sqlx::query(
        "DELETE FROM system_webhook_events WHERE id IN (SELECT id FROM system_webhook_events
         WHERE created_at<CURRENT_DATE-7 ORDER BY created_at,id LIMIT 1000)",
    )
    .execute(&app.db)
    .await?;
    sqlx::query(
        "DELETE FROM system_webhook_rate_limits AS limits USING (
            SELECT actor,operation FROM system_webhook_rate_limits WHERE window_started<statement_timestamp()-interval '5 minutes'
            ORDER BY window_started LIMIT 1000 FOR UPDATE SKIP LOCKED
         ) AS expired WHERE limits.actor=expired.actor AND limits.operation=expired.operation",
    ).execute(&app.db).await?;
    Ok(())
}

async fn send(
    app: &App,
    db: &mut PgConnection,
    hook: &Hook,
    event_id: Uuid,
    payload: &Value,
    queued: Option<(i64, &str)>,
) -> Result<()> {
    let body = serde_json::to_vec(payload)?;
    ensure!(
        body.len() <= REQUEST_BODY_LIMIT,
        "system webhook payload exceeds limit"
    );
    let key = event_id.to_string();
    let timestamp = Utc::now().timestamp().to_string();
    let token = hook
        .encrypted_token
        .as_ref()
        .map(|ciphertext| {
            app.ci_key
                .open(Uuid::nil(), "", Scope::SystemWebhook(hook.id), ciphertext)
        })
        .transpose()?;
    let mut headers = vec![
        ("Content-Type", "application/json".to_owned()),
        (
            "User-Agent",
            concat!("GitCrab/", env!("CARGO_PKG_VERSION")).to_owned(),
        ),
        ("X-Gitlab-Event", "System Hook".to_owned()),
        (
            "X-Gitlab-Instance",
            app.origin.as_str().trim_end_matches('/').to_owned(),
        ),
        ("X-Gitlab-Webhook-UUID", Uuid::new_v4().to_string()),
        ("Idempotency-Key", key.clone()),
        ("webhook-id", key.clone()),
        ("webhook-timestamp", timestamp.clone()),
    ];
    if let Some(token) = &token {
        headers.push(("X-Gitlab-Token", token.clone()));
    }
    if let Some(ciphertext) = &hook.encrypted_signing_token {
        let token = app.ci_key.open(
            Uuid::nil(),
            "",
            Scope::SystemWebhookSigning(hook.id),
            ciphertext,
        )?;
        let secret = signing_key(&token).context("invalid stored system webhook signing token")?;
        headers.push((
            "webhook-signature",
            signature(&secret, &key, &timestamp, &body),
        ));
    }
    let attempt = queued.map(|(queue_id, event)| crate::cutover::dispatch::Attempt {
        destination: "system_hook",
        queue_id,
        part: 0,
        source_id: &key,
        object_id: crate::cutover::dispatch::object_id(payload),
        object_kind: event,
    });
    if let Some(attempt) = &attempt {
        attempt.claim(&app.db, &body, None).await?;
    }
    let started = Instant::now();
    let response = app
        .webhook_remote
        .post_webhook(
            Url::parse(&hook.url)?,
            &headers,
            &body,
            hook.enable_ssl_verification,
        )
        .await;
    let duration = started.elapsed().as_secs_f64();
    let mut request_headers: BTreeMap<_, _> = headers.into_iter().collect();
    if let Some(token) = request_headers.get_mut("X-Gitlab-Token") {
        *token = "[REDACTED]".to_owned();
    }
    let (status, response_headers, response_body) = match response {
        Ok(response) => {
            let mut response_headers = response.headers;
            let mut response_body = response.body;
            if let Some(token) = token.as_deref().filter(|token| !token.is_empty()) {
                for value in response_headers.values_mut() {
                    *value = value.replace(token, "[REDACTED]");
                }
                response_body = response_body.replace(token, "[REDACTED]");
            }
            (
                response.status.to_string(),
                json!(response_headers),
                response_body,
            )
        }
        Err(_) => ("internal error".to_owned(), json!({}), String::new()),
    };
    if let Some(attempt) = attempt {
        attempt.hook_response(db, status.parse().ok()).await?;
    }
    sqlx::query(
        "INSERT INTO system_webhook_events(hook_id,event_id,request_headers,request_data,response_status,
            response_body,response_headers,execution_duration,url) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
    ).bind(hook.id).bind(event_id).bind(json!(request_headers)).bind(journal_payload(payload)).bind(status)
        .bind(response_body).bind(response_headers).bind(duration).bind(&hook.url).execute(db).await?;
    Ok(())
}
