use super::super::forms::{Delivery, HookForm, SECRET_MASK, Transport, badge, deliveries};
use super::{Changes, Hook, add_hook, get_hook, rate_limit, remove_hook, send};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::{authenticate_browser, redirect_to_login, same_origin},
    v4::{admin_accounts::admin_transaction, bad_request},
    web::{Content, accepts_html, escape},
};
use axum::{
    Form, Router,
    extract::{DefaultBodyLimit, OriginalUri, Path, Query, State},
    http::{HeaderMap, Method, StatusCode, Uri, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, Utc};
use ring::hmac;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection, Postgres, Transaction};
use std::{collections::BTreeMap, fmt::Write as _};
use uuid::Uuid;

const ROOT: &str = "/admin/hooks";
const TOGGLES: &[&str] = &[
    "push_events",
    "tag_push_events",
    "merge_requests_events",
    "repository_update_events",
    "enable_ssl_verification",
];

enum Failure {
    Web(WebError),
    SignIn(Box<Response>),
}

impl From<WebError> for Failure {
    fn from(error: WebError) -> Self {
        Self::Web(error)
    }
}

impl IntoResponse for Failure {
    fn into_response(self) -> Response {
        match self {
            Self::Web(error) => error.into_response(),
            Self::SignIn(response) => *response,
        }
    }
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route(ROOT, get(index).post(create))
        .route(
            "/admin/hooks/{hook}",
            post(change).patch(change).put(change).delete(change),
        )
        .route("/admin/hooks/{hook}/edit", get(history))
        .route("/admin/hooks/{hook}/hook_logs/{event}", get(details))
        .route("/admin/hooks/{hook}/hook_logs/{event}/retry", post(retry))
        .layer(DefaultBodyLimit::max(32 * 1024))
}

async fn admin(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
) -> Result<(String, [u8; 32], Transaction<'static, Postgres>), Failure> {
    let (actor, digest) = authenticate_browser(&app.db, headers)
        .await
        .map_err(|error| {
            if error.0 == StatusCode::UNAUTHORIZED && accepts_html(headers) {
                Failure::SignIn(Box::new(redirect_to_login(app, uri)))
            } else {
                Failure::Web(error)
            }
        })?;
    let tx = admin_transaction(app, headers).await.map_err(|error| {
        if error.0 == StatusCode::FORBIDDEN {
            Failure::Web(missing())
        } else {
            Failure::Web(error)
        }
    })?;
    Ok((actor, digest, tx))
}

async fn index(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(notice): Query<Notice>,
) -> Result<Response, Failure> {
    let (_, digest, mut tx) = admin(&app, &headers, &uri).await?;
    let hooks: Vec<Hook> =
        sqlx::query_as("SELECT * FROM system_webhooks ORDER BY id DESC LIMIT 100")
            .fetch_all(&mut *tx)
            .await
            .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut items = String::new();
    if hooks.is_empty() {
        items.push_str(r#"<span class="gl-text-subtle">No webhooks enabled. Select trigger events above.</span>"#);
    } else {
        items.push_str(r#"<ul class="content-list">"#);
        for hook in &hooks {
            let mut badges = String::new();
            for (enabled, label) in [
                (hook.repository_update_events, "Repository update events"),
                (hook.push_events, "Push events"),
                (hook.tag_push_events, "Tag push events"),
                (hook.merge_requests_events, "Merge request events"),
                (
                    true,
                    if hook.enable_ssl_verification {
                        "SSL Verification: enabled"
                    } else {
                        "SSL Verification: disabled"
                    },
                ),
            ] {
                if enabled {
                    badges.push_str(&badge(label, "neutral"));
                }
            }
            write!(
                items,
                include_str!("../../../../web/hooks/item.html"),
                root = ROOT,
                id = hook.id,
                name = escape(hook.name.as_deref().unwrap_or_default()),
                url = escape(&hook.url),
                description = escape(hook.description.as_deref().unwrap_or_default()),
                badges = badges
            )
            .unwrap();
        }
        items.push_str("</ul>");
    }
    let body = format!(
        include_str!("../../../../web/hooks/index.html"),
        id = "system-hooks",
        title = "System hooks",
        docs = "/help/administration/system_hooks.md",
        tracking =
            r#" data-event-tracking="view_admin_hooks_pageload" data-event-tracking-load="true""#,
        notice = notice.html(),
        count = hooks.len(),
        items = items,
        form = hook_form(None, &digest)
    );
    Ok(page(&headers, "System hooks", body))
}

fn page(headers: &HeaderMap, title: &str, body: String) -> Response {
    axum::Extension(Content {
        title:title.to_owned(), body,
        assets:r#"<link rel="stylesheet" href="/assets/page_bundles/settings-0a85475764aef5d8a80b73119c49c8580f964282e87b0e6ba3802792c53f78e9.css">"#.to_owned(),
        guest:false, lang:crate::sessions::page_locale(headers)
    }).into_response()
}

async fn history(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<i64>,
    Query(notice): Query<Notice>,
) -> Result<Response, Failure> {
    let (_, digest, mut tx) = admin(&app, &headers, &uri).await?;
    let hook = get_hook(&mut tx, id, false).await?;
    type HookEvent = (i64, DateTime<Utc>, f64, String, Option<String>);
    let events: Vec<HookEvent> = sqlx::query_as(
        "SELECT id,created_at,execution_duration,response_status,coalesce(request_data->>'event_name',request_data->>'object_kind')
         FROM system_webhook_events WHERE hook_id=$1 ORDER BY id DESC LIMIT 100",
    ).bind(id).fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut rows = String::new();
    for (event, at, duration, status, kind) in events {
        rows.push_str(
            &Delivery {
                path: format!("/admin/hooks/{id}/hook_logs/{event}"),
                at,
                duration,
                status: &status,
                trigger: kind.as_deref().unwrap_or("System Hook"),
                attempt: None,
            }
            .row(),
        );
    }
    let body = format!(
        include_str!("../../../../web/hooks/history.html"),
        title = "Edit system hook",
        docs = "/help/administration/system_hooks.md",
        tracking =
            r#" data-event-tracking="view_admin_hooks_pageload" data-event-tracking-load="true""#,
        notice = notice.html(),
        form = hook_form(Some(&hook), &digest),
        deliveries = deliveries(rows, "")
    );
    Ok(page(&headers, "Edit system hook", body))
}

fn hook_form(hook: Option<&Hook>, digest: &[u8; 32]) -> String {
    let path = hook.map_or_else(|| ROOT.to_owned(), |hook| format!("{ROOT}/{}", hook.id));
    let token = csrf_token(digest, &format!("POST {path}"));
    let triggers = json!({
        "repository_update_events":hook.is_none_or(|h|h.repository_update_events),
        "push_events":hook.is_some_and(|h|h.push_events),
        "tag_push_events":hook.is_some_and(|h|h.tag_push_events),
        "merge_requests_events":hook.is_some_and(|h|h.merge_requests_events),
        "branch_filter_strategy":hook.map_or("wildcard", |h| h.branch_filter_strategy.as_str()),
        "push_events_branch_filter":hook.and_then(|h|h.push_events_branch_filter.as_deref()),
    });
    HookForm {
        system: true,
        root: ROOT,
        id: hook.map(|h| h.id),
        token: &token,
        delete_token: &csrf_token(digest, &format!("DELETE {path}")),
        name: hook.and_then(|h| h.name.as_deref()),
        description: hook.and_then(|h| h.description.as_deref()),
        url: hook.map(|h| h.url.as_str()),
        secret: hook.is_some_and(|h| h.encrypted_token.is_some()),
        has_signing: hook.is_some_and(|h| h.encrypted_signing_token.is_some()),
        verify_ssl: hook.is_none_or(|h| h.enable_ssl_verification),
        triggers,
    }
    .render()
}

type Fields = BTreeMap<String, String>;

fn form_changes(fields: &Fields, existing: bool) -> WebResult<Changes> {
    let mut input = serde_json::Map::new();
    for (key, value) in fields {
        let Some(field) = key
            .strip_prefix("hook[")
            .and_then(|key| key.strip_suffix(']'))
        else {
            continue;
        };
        let value = match field {
            "url"
            | "name"
            | "description"
            | "branch_filter_strategy"
            | "push_events_branch_filter" => json!(value),
            "token" | "signing_token" if existing && value == SECRET_MASK => continue,
            "token" | "signing_token" => json!((!value.is_empty()).then_some(value)),
            name if TOGGLES.contains(&name) => json!(
                super::super::event_choice(&json!(value))
                    .ok_or_else(|| bad_request("Invalid webhook setting"))?
            ),
            _ if value.is_empty() => continue,
            _ => return Err(bad_request("Unsupported webhook setting")),
        };
        input.insert(field.to_owned(), value);
    }
    serde_json::from_value(Value::Object(input)).map_err(|_| bad_request("Invalid webhook form"))
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Form(fields): Form<Vec<(String, String)>>,
) -> Result<Response, Failure> {
    let (actor, digest, mut tx) = admin(&app, &headers, &uri).await?;
    let fields: Fields = fields.into_iter().collect();
    validate_form(
        &app,
        &headers,
        &digest,
        "POST /admin/hooks",
        fields.get("authenticity_token").map(String::as_str),
    )?;
    let changes = form_changes(&fields, false)?;
    add_hook(&app, &mut tx, &actor, changes).await?;
    tx.commit().await.map_err(internal)?;
    Ok(redirect(format!("{ROOT}?notice=created")))
}

async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<i64>,
    method: Method,
    Form(fields): Form<Vec<(String, String)>>,
) -> Result<Response, Failure> {
    let (_, digest, mut tx) = admin(&app, &headers, &uri).await?;
    let fields: Fields = fields.into_iter().collect();
    let delete =
        method == Method::DELETE || fields.get("_method").is_some_and(|verb| verb == "delete");
    let verb = if delete { "DELETE" } else { "POST" };
    validate_form(
        &app,
        &headers,
        &digest,
        &format!("{verb} {ROOT}/{id}"),
        fields.get("authenticity_token").map(String::as_str),
    )?;
    let location = if delete {
        remove_hook(&mut tx, id).await?;
        format!("{ROOT}?notice=deleted")
    } else {
        let changes = form_changes(&fields, true)?;
        get_hook(&mut tx, id, true)
            .await?
            .save(&app, &mut tx, changes)
            .await?;
        format!("{ROOT}/{id}/edit?notice=updated")
    };
    tx.commit().await.map_err(internal)?;
    Ok(redirect(location))
}

#[derive(FromRow)]
struct Saved {
    event_id: Uuid,
    execution_duration: f64,
    created_at: DateTime<Utc>,
    request_headers: Value,
    request_data: Value,
    response_status: String,
    response_body: String,
    response_headers: Value,
    url: String,
}

async fn saved(db: &mut PgConnection, hook: i64, event: i64) -> WebResult<Saved> {
    sqlx::query_as("SELECT event_id,execution_duration,created_at,request_headers,request_data,response_status,response_body,response_headers,url
        FROM system_webhook_events WHERE hook_id=$1 AND id=$2")
        .bind(hook).bind(event).fetch_optional(db).await.map_err(internal)?.ok_or_else(missing)
}

fn csrf_key(session: &[u8; 32]) -> hmac::Key {
    hmac::Key::new(hmac::HMAC_SHA256, session)
}

fn csrf_message(hook: i64, event: i64) -> String {
    format!("POST /admin/hooks/{hook}/hook_logs/{event}/retry")
}

fn csrf_token(session: &[u8; 32], action: &str) -> String {
    URL_SAFE_NO_PAD.encode(hmac::sign(&csrf_key(session), action.as_bytes()).as_ref())
}

fn validate_form(
    app: &App,
    headers: &HeaderMap,
    session: &[u8; 32],
    action: &str,
    token: Option<&str>,
) -> WebResult<()> {
    let valid = token
        .filter(|token| token.len() == 43)
        .and_then(|token| URL_SAFE_NO_PAD.decode(token).ok())
        .is_some_and(|tag| hmac::verify(&csrf_key(session), action.as_bytes(), &tag).is_ok());
    if !same_origin(app, headers) || !valid {
        return Err(WebError(StatusCode::FORBIDDEN, "Invalid webhook form"));
    }
    Ok(())
}

#[derive(Deserialize)]
struct Notice {
    notice: Option<String>,
}

impl Notice {
    fn html(&self) -> &'static str {
        match self.notice.as_deref() {
            Some("changed_url") => {
                r#"<p class="gl-alert gl-alert-warning" role="alert">The hook URL has changed. This log entry cannot be retried.</p>"#
            }
            Some("created") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook created</p>"#
            }
            Some("updated") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook updated</p>"#
            }
            Some("deleted") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook deleted</p>"#
            }
            _ => "",
        }
    }
}

async fn details(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((hook, event)): Path<(i64, i64)>,
    Query(notice): Query<Notice>,
) -> Result<Response, Failure> {
    let (_, digest, mut tx) = admin(&app, &headers, &uri).await?;
    let found = saved(&mut tx, hook, event).await?;
    tx.commit().await.map_err(internal)?;
    let token = csrf_token(&digest, &csrf_message(hook, event));
    let body = Delivery {
        path: format!("/admin/hooks/{hook}/hook_logs/{event}"),
        trigger: found.request_data["event_name"]
            .as_str()
            .or_else(|| found.request_data["object_kind"].as_str())
            .unwrap_or("System Hook"),
        at: found.created_at,
        duration: found.execution_duration,
        status: &found.response_status,
        attempt: None,
    }
    .details(
        &token,
        &found.request_data,
        Some(Transport {
            url: &found.url,
            response: &found.response_body,
            request_headers: &found.request_headers,
            response_headers: &found.response_headers,
        }),
        Some(notice.html()),
    );
    Ok(page(&headers, "Request details", body))
}

#[derive(Deserialize)]
struct Retry {
    authenticity_token: String,
}

async fn retry(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((hook, event)): Path<(i64, i64)>,
    Form(form): Form<Retry>,
) -> Result<Response, Failure> {
    let (actor, digest, mut tx) = admin(&app, &headers, &uri).await?;
    validate_form(
        &app,
        &headers,
        &digest,
        &csrf_message(hook, event),
        Some(&form.authenticity_token),
    )?;
    let found = saved(&mut tx, hook, event).await?;
    let destination = get_hook(&mut tx, hook, true).await?;
    if found.url != destination.url {
        let detail = format!("/admin/hooks/{hook}/hook_logs/{event}");
        let back_to_detail = headers
            .get(header::REFERER)
            .and_then(|value| value.to_str().ok())
            .and_then(|value| url::Url::parse(value).ok())
            .is_some_and(|url| url.origin() == app.origin.origin() && url.path() == detail);
        let path = if back_to_detail {
            detail
        } else {
            format!("/admin/hooks/{hook}/edit")
        };
        return Ok(redirect(format!("{path}?notice=changed_url")));
    }
    rate_limit(&mut tx, &actor, "resend", 5).await?;
    send(
        &app,
        &mut tx,
        &destination,
        found.event_id,
        &found.request_data,
        None,
    )
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(redirect(format!("/admin/hooks/{hook}/edit")))
}

fn redirect(path: String) -> Response {
    (
        StatusCode::FOUND,
        [
            (header::LOCATION, path),
            (header::CACHE_CONTROL, "no-store".to_owned()),
        ],
    )
        .into_response()
}
