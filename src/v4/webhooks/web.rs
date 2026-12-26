use super::forms::{Delivery, HookForm, SECRET_MASK, Transport, badge, deliveries};
use super::{Changes, Event, Hook, get_hook, maintain};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::{browser_session_digest, page_locale, redirect_to_login, same_origin},
    v4::{Project, bad_request, input::Input, web_repository::stock_shell},
    web::{accepts_html, auxiliary_page, escape},
};
use axum::{
    Form, Router,
    body::to_bytes,
    extract::{DefaultBodyLimit, OriginalUri, Path, Query, State},
    http::{HeaderMap, HeaderValue, Method, StatusCode, Uri, header},
    response::{IntoResponse, Redirect, Response},
    routing::get,
};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, Utc};
use hmac::{Hmac, KeyInit, Mac};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2_hmac::Sha256;
use sqlx::{FromRow, Postgres, Transaction};
use std::{collections::BTreeMap, fmt::Write as _};
use uuid::Uuid;

const ROOT: &str = "/{owner}/{project}/-/hooks";
const PAGE_SIZE: u32 = 20;
const SETTINGS_STYLE: &str = "/assets/page_bundles/settings-0a85475764aef5d8a80b73119c49c8580f964282e87b0e6ba3802792c53f78e9.css";
const TRIGGERS: &[(&str, &str, &str)] = &[
    ("push_events", "push_hooks", "Push events"),
    ("tag_push_events", "tag_push_hooks", "Tag push events"),
    ("issues_events", "issue_hooks", "Issues events"),
    (
        "confidential_issues_events",
        "confidential_issue_hooks",
        "Confidential issues events",
    ),
    ("note_events", "note_hooks", "Comments"),
    (
        "confidential_note_events",
        "confidential_note_hooks",
        "Confidential comments",
    ),
    (
        "merge_requests_events",
        "merge_request_hooks",
        "Merge request events",
    ),
    ("job_events", "job_hooks", "Job events"),
    ("pipeline_events", "pipeline_hooks", "Pipeline events"),
    ("deployment_events", "deployment_hooks", "Deployment events"),
    ("releases_events", "release_hooks", "Release events"),
];

type ProjectPath = (String, String);
type HookPath = (String, String, i64);
mod integration_logs;
mod integration_settings;

type EventPath = (String, String, i64, i64);
type Fields = BTreeMap<String, String>;

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .merge(integration_logs::routes())
        .route(ROOT, get(index).post(create))
        .route(
            "/{owner}/{project}/-/hooks/{hook}",
            axum::routing::post(change)
                .patch(change)
                .put(change)
                .delete(change),
        )
        .route("/{owner}/{project}/-/hooks/{hook}/edit", get(edit))
        .route(
            "/{owner}/{project}/-/hooks/{hook}/hook_logs/{event}",
            get(details),
        )
        .route(
            "/{owner}/{project}/-/hooks/{hook}/hook_logs/{event}/retry",
            axum::routing::post(retry),
        )
        .layer(DefaultBodyLimit::max(32 * 1024))
}

struct Authorized {
    project: Project,
    actor: String,
    session: [u8; 32],
    tx: Transaction<'static, Postgres>,
}

async fn authorized(app: &App, headers: &HeaderMap, project: &str) -> WebResult<Authorized> {
    let session = browser_session_digest(headers).ok_or(WebError(
        StatusCode::UNAUTHORIZED,
        "Browser session required",
    ))?;
    let (project, actor, tx) = maintain(app, headers, project).await.map_err(web_error)?;
    Ok(Authorized {
        project,
        actor,
        session,
        tx,
    })
}

async fn read_context(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    project: &str,
) -> WebResult<Result<Authorized, Response>> {
    match authorized(app, headers, project).await {
        Ok(result) => Ok(Ok(result)),
        Err(WebError(StatusCode::UNAUTHORIZED, _)) if accepts_html(headers) => {
            Ok(Err(redirect_to_login(app, uri)))
        }
        Err(error) => Err(error),
    }
}

fn web_error(error: WebError) -> WebError {
    if matches!(error.0, StatusCode::FORBIDDEN) {
        missing()
    } else {
        error
    }
}

fn form_mac(session: &[u8; 32], project: Uuid) -> Hmac<Sha256> {
    let mut mac = Hmac::new_from_slice(session).expect("HMAC accepts a session digest");
    mac.update(b"forge/project-webhook/form/v1");
    mac.update(project.as_bytes());
    mac
}

async fn write_context(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    fields: &Fields,
) -> WebResult<Project> {
    if !same_origin(app, headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let auth = authorized(app, headers, id).await?;
    let valid = fields.get("authenticity_token").is_some_and(|token| {
        token.len() == 43
            && URL_SAFE_NO_PAD.decode(token).is_ok_and(|bytes| {
                form_mac(&auth.session, auth.project.id)
                    .verify_slice(&bytes)
                    .is_ok()
            })
    });
    if !valid {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Invalid authenticity token.",
        ));
    }
    auth.tx.commit().await.map_err(internal)?;
    Ok(auth.project)
}

fn root(app: &App, project: &Project) -> WebResult<String> {
    let parts = project
        .owner
        .split('/')
        .chain([project.name.as_str(), "-", "hooks"]);
    Ok(stock_shell::with_path(&app.origin, parts)?
        .path()
        .to_owned())
}

#[derive(Default, Deserialize)]
struct PageQuery {
    #[serde(default = "first_page")]
    page: u32,
    notice: Option<String>,
}

const fn first_page() -> u32 {
    1
}

impl PageQuery {
    fn offset(&self) -> i64 {
        i64::from(self.page.saturating_sub(1)) * i64::from(PAGE_SIZE)
    }

    fn links(&self, path: &str, more: bool) -> String {
        let mut html = String::new();
        let page = self.page.max(1);
        if page > 1 {
            write!(html, r#"<a class="btn gl-button btn-default gl-mr-3" href="{path}?page={}">Previous</a>"#, page-1).unwrap();
        }
        if more {
            write!(
                html,
                r#"<a class="btn gl-button btn-default" href="{path}?page={}">Next</a>"#,
                page.saturating_add(1)
            )
            .unwrap();
        }
        html
    }

    fn notice(&self) -> &'static str {
        match self.notice.as_deref() {
            Some("created") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook created</p>"#
            }
            Some("updated") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook updated</p>"#
            }
            Some("deleted") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook deleted</p>"#
            }
            Some("resent") => {
                r#"<p class="gl-alert gl-alert-success" role="status">Webhook sent</p>"#
            }
            _ => "",
        }
    }
}

struct View<'a> {
    app: &'a App,
    headers: &'a HeaderMap,
    project: &'a Project,
    actor: &'a str,
    token: String,
    root: String,
}

impl<'a> View<'a> {
    fn new(
        app: &'a App,
        headers: &'a HeaderMap,
        project: &'a Project,
        actor: &'a str,
        session: &[u8; 32],
    ) -> WebResult<Self> {
        Ok(Self {
            app,
            headers,
            project,
            actor,
            token: URL_SAFE_NO_PAD.encode(form_mac(session, project.id).finalize().into_bytes()),
            root: escape(&root(app, project)?),
        })
    }

    async fn render(&self, title: &str, page: &str, body: &str) -> WebResult<Response> {
        let entry = match page {
            "projects:hooks:index" | "projects:hooks:edit" => Some("pages.projects.hooks"),
            "projects:settings:integrations:index" => {
                Some("pages.projects.settings.integrations.index")
            }
            "projects:settings:integrations:edit" => {
                Some("pages.projects.settings.integrations.edit")
            }
            _ => None,
        };
        let mut assets = format!(
            r#"<meta name="csrf-token" content="{}"><link rel="stylesheet" href="{SETTINGS_STYLE}">"#,
            self.token
        );
        if let Some(entry) = entry {
            assets.push_str(&stock_shell::scripts(&[entry]));
        }
        if !stock_shell::enabled(self.app) {
            return Ok(auxiliary_page(self.headers, title, body, false, &assets));
        }
        stock_shell::render(
            self.app,
            self.project,
            self.actor,
            stock_shell::Page {
                lang: page_locale(self.headers),
                active: if page.starts_with("projects:settings:integration") {
                    "integrations"
                } else {
                    "webhooks"
                },
                body,
                assets: &assets,
                id: page,
                type_id: "",
                title,
                reference: None,
                globals: None,
            },
        )
        .await
    }

    fn form(&self, hook: Option<&Hook>) -> String {
        let initial = hook.map_or_else(
            || json!({"branch_filter_strategy":"all_branches","push_events":true}),
            |row| row.resource(self.project),
        );
        let present = |name| initial[name] == true;
        let mut triggers = serde_json::Map::new();
        for (name, _, _) in TRIGGERS {
            triggers.insert((*name).to_owned(), json!(present(*name)));
        }
        for name in ["branch_filter_strategy", "push_events_branch_filter"] {
            triggers.insert(name.to_owned(), initial[name].clone());
        }
        HookForm {
            system: false,
            root: &self.root,
            id: hook.map(|h| h.id),
            token: &self.token,
            delete_token: &self.token,
            name: initial["name"].as_str(),
            description: initial["description"].as_str(),
            url: initial["url"].as_str(),
            secret: present("token_present"),
            has_signing: present("signing_token_present"),
            verify_ssl: hook.is_none() || present("enable_ssl_verification"),
            triggers: Value::Object(triggers),
        }
        .render()
    }
}

async fn index(
    State(app): State<App>,
    Path((owner, name)): Path<ProjectPath>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<PageQuery>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut auth = match read_context(&app, &headers, &uri, &format!("{owner}/{name}")).await? {
        Ok(auth) => auth,
        Err(redirect) => return Ok(redirect),
    };
    let hooks: Vec<Hook> = sqlx::query_as(
        "SELECT * FROM project_webhooks WHERE project_id=$1 ORDER BY id LIMIT $2 OFFSET $3",
    )
    .bind(auth.project.id)
    .bind(i64::from(PAGE_SIZE) + 1)
    .bind(query.offset())
    .fetch_all(&mut *auth.tx)
    .await
    .map_err(internal)?;
    // Release authorization row locks before rendering the stock sidebar.
    let Authorized {
        project,
        actor,
        session,
        tx,
    } = auth;
    tx.commit().await.map_err(internal)?;
    let view = View::new(&app, &headers, &project, &actor, &session)?;
    let root = &view.root;
    let mut items = String::new();
    if hooks.is_empty() {
        items.push_str(r#"<span class="gl-text-subtle">No webhooks enabled. Select trigger events above.</span>"#);
    } else {
        items.push_str(r#"<ul class="content-list" aria-label="Webhooks">"#);
        for hook in hooks.iter().take(PAGE_SIZE as usize) {
            let flags = hook.resource(&project);
            let mut badges = String::new();
            for (field, _, label) in TRIGGERS {
                if flags[*field] == true {
                    badges.push_str(&badge(label, "neutral"));
                }
            }
            badges.push_str(&badge(
                if flags["enable_ssl_verification"] == true {
                    "SSL Verification: enabled"
                } else {
                    "SSL Verification: disabled"
                },
                "neutral",
            ));
            write!(
                items,
                include_str!("../../../web/hooks/item.html"),
                root = root,
                id = hook.id,
                name = escape(hook.name.as_deref().unwrap_or_default()),
                url = escape(&hook.url),
                description = escape(hook.description.as_deref().unwrap_or_default()),
                badges = badges
            )
            .unwrap();
        }
        items.push_str("</ul>");
        items.push_str(&query.links(root, hooks.len() > PAGE_SIZE as usize));
    }
    let body = format!(
        include_str!("../../../web/hooks/index.html"),
        id = "webhooks",
        title = "Webhooks",
        docs = "/help/user/project/integrations/webhooks.md",
        tracking = "",
        notice = query.notice(),
        count = hooks.len().min(PAGE_SIZE as usize),
        items = items,
        form = view.form(None)
    );
    view.render("Webhooks", "projects:hooks:index", &body).await
}

#[derive(FromRow)]
struct EventSummary {
    id: i64,
    trigger: String,
    execution_duration: f64,
    response_status: String,
    created_at: DateTime<Utc>,
}

async fn edit(
    State(app): State<App>,
    Path((owner, name, hook_id)): Path<HookPath>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<PageQuery>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut auth = match read_context(&app, &headers, &uri, &format!("{owner}/{name}")).await? {
        Ok(auth) => auth,
        Err(redirect) => return Ok(redirect),
    };
    let hook = get_hook(&mut auth.tx, auth.project.id, hook_id, false).await?;
    let events: Vec<EventSummary> = sqlx::query_as(
        "SELECT id,trigger,execution_duration,response_status,created_at FROM project_webhook_events
         WHERE hook_id=$1 AND created_at BETWEEN CURRENT_DATE-7 AND CURRENT_TIMESTAMP
         ORDER BY created_at DESC,id DESC LIMIT $2 OFFSET $3",
    ).bind(hook.id).bind(i64::from(PAGE_SIZE) + 1).bind(query.offset()).fetch_all(&mut *auth.tx).await.map_err(internal)?;
    let Authorized {
        project,
        actor,
        session,
        tx,
    } = auth;
    tx.commit().await.map_err(internal)?;
    let view = View::new(&app, &headers, &project, &actor, &session)?;
    let root = &view.root;
    let mut rows = String::new();
    for event in events.iter().take(PAGE_SIZE as usize) {
        rows.push_str(
            &Delivery {
                path: format!("{root}/{hook_id}/hook_logs/{}", event.id),
                at: event.created_at,
                duration: event.execution_duration,
                status: &event.response_status,
                trigger: trigger(&event.trigger),
                attempt: None,
            }
            .row(),
        );
    }
    let links = query.links(
        &format!("{root}/{hook_id}/edit"),
        events.len() > PAGE_SIZE as usize,
    );
    let body = format!(
        include_str!("../../../web/hooks/history.html"),
        title = "Webhook",
        docs = "/help/user/project/integrations/webhooks.md",
        tracking = "",
        notice = query.notice(),
        form = view.form(Some(&hook)),
        deliveries = deliveries(rows, &links)
    );
    view.render("Webhook", "projects:hooks:edit", &body).await
}

fn trigger(value: &str) -> &str {
    TRIGGERS
        .iter()
        .find_map(|(_, key, label)| (*key == value).then_some(*label))
        .unwrap_or("Webhook")
}

async fn details(
    State(app): State<App>,
    Path(path): Path<EventPath>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    render_details(app, path, uri, headers, None).await
}

async fn render_details(
    app: App,
    (owner, name, hook_id, event_id): EventPath,
    uri: Uri,
    headers: HeaderMap,
    error: Option<&str>,
) -> WebResult<Response> {
    let mut auth = match read_context(&app, &headers, &uri, &format!("{owner}/{name}")).await? {
        Ok(auth) => auth,
        Err(redirect) => return Ok(redirect),
    };
    get_hook(&mut auth.tx, auth.project.id, hook_id, false).await?;
    let event: Event = sqlx::query_as("SELECT * FROM project_webhook_events WHERE hook_id=$1 AND id=$2 AND created_at BETWEEN CURRENT_DATE-7 AND CURRENT_TIMESTAMP")
        .bind(hook_id).bind(event_id).fetch_optional(&mut *auth.tx).await.map_err(internal)?.ok_or_else(missing)?;
    let Authorized {
        project,
        actor,
        session,
        tx,
    } = auth;
    tx.commit().await.map_err(internal)?;
    let view = View::new(&app, &headers, &project, &actor, &session)?;
    let root = &view.root;
    let mut body = Delivery {
        path: format!("{root}/{hook_id}/hook_logs/{event_id}"),
        trigger: trigger(&event.trigger),
        at: event.created_at,
        duration: event.execution_duration,
        status: &event.response_status,
        attempt: None,
    }
    .details(
        &view.token,
        &super::journal_payload(&event.request_data),
        Some(Transport {
            url: &event.url,
            response: &event.response_body,
            request_headers: &event.request_headers,
            response_headers: &event.response_headers,
        }),
        None,
    );
    if let Some(message) = error {
        body.insert_str(
            0,
            &format!(
                r#"<p class="gl-alert gl-alert-danger" role="alert">{}</p>"#,
                escape(message)
            ),
        );
    }
    view.render("Webhook logs", "projects:hook_logs:show", &body)
        .await
}

fn changes(fields: &Fields, existing: bool) -> WebResult<Changes> {
    let mut input = serde_json::Map::new();
    for (key, value) in fields {
        let Some(key) = key
            .strip_prefix("hook[")
            .and_then(|key| key.strip_suffix(']'))
        else {
            continue;
        };
        let value = match key {
            "name"
            | "description"
            | "url"
            | "branch_filter_strategy"
            | "push_events_branch_filter" => json!(value),
            "token" if !existing || value != SECRET_MASK => json!(value),
            "signing_token" if !value.is_empty() => json!(value),
            "token" | "signing_token" => continue,
            "enable_ssl_verification" => json!(
                super::event_choice(&json!(value))
                    .ok_or_else(|| bad_request("Invalid SSL verification setting"))?
            ),
            key if TRIGGERS.iter().any(|(field, _, _)| *field == key) => json!(
                super::event_choice(&json!(value))
                    .ok_or_else(|| bad_request("Invalid webhook trigger"))?
            ),
            _ if value.is_empty() => continue,
            _ => return Err(bad_request("Unsupported webhook setting")),
        };
        input.insert(key.to_owned(), value);
    }
    serde_json::from_value(Value::Object(input)).map_err(|_| bad_request("Invalid webhook form"))
}

fn redirect(path: &str, notice: &str) -> Response {
    let mut response = Redirect::to(&format!("{path}?notice={notice}")).into_response();
    *response.status_mut() = StatusCode::FOUND;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    response
}

async fn create(
    State(app): State<App>,
    Path((owner, name)): Path<ProjectPath>,
    headers: HeaderMap,
    Form(fields): Form<Vec<(String, String)>>,
) -> WebResult<Response> {
    let fields = fields.into_iter().collect();
    let project = write_context(&app, &headers, &format!("{owner}/{name}"), &fields).await?;
    let root = root(&app, &project)?;
    super::create(
        State(app),
        headers,
        Path(project.api_id.to_string()),
        Input(changes(&fields, false)?),
    )
    .await
    .map_err(web_error)?;
    Ok(redirect(&root, "created"))
}

async fn change(
    State(app): State<App>,
    Path((owner, name, hook)): Path<HookPath>,
    method: Method,
    headers: HeaderMap,
    Form(fields): Form<Vec<(String, String)>>,
) -> WebResult<Response> {
    let fields: Fields = fields.into_iter().collect();
    let project = write_context(&app, &headers, &format!("{owner}/{name}"), &fields).await?;
    let root = root(&app, &project)?;
    let location = Path((project.api_id.to_string(), hook));
    if method == Method::DELETE || fields.get("_method").is_some_and(|value| value == "delete") {
        super::remove(State(app), headers, location)
            .await
            .map_err(web_error)?;
        return Ok(redirect(&root, "deleted"));
    }
    super::update(
        State(app),
        headers,
        location,
        Input(changes(&fields, true)?),
    )
    .await
    .map_err(web_error)?;
    Ok(redirect(&format!("{root}/{hook}/edit"), "updated"))
}

async fn retry(
    State(app): State<App>,
    Path((owner, name, hook, event)): Path<EventPath>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Form(fields): Form<Vec<(String, String)>>,
) -> WebResult<Response> {
    let fields = fields.into_iter().collect();
    let project = write_context(&app, &headers, &format!("{owner}/{name}"), &fields).await?;
    let root = root(&app, &project)?;
    let response = super::resend(
        State(app.clone()),
        headers.clone(),
        Path((project.api_id.to_string(), hook, event)),
    )
    .await
    .map_err(web_error)?;
    if response.status() == StatusCode::CREATED {
        return Ok(redirect(&format!("{root}/{hook}/edit"), "resent"));
    }
    if response.status() == StatusCode::UNPROCESSABLE_ENTITY {
        let payload = to_bytes(response.into_body(), 4096)
            .await
            .map_err(internal)?;
        let reason: Value = serde_json::from_slice(&payload).map_err(internal)?;
        let message = reason["message"]
            .as_str()
            .unwrap_or("Webhook delivery failed.");
        let mut response =
            render_details(app, (owner, name, hook, event), uri, headers, Some(message)).await?;
        *response.status_mut() = StatusCode::UNPROCESSABLE_ENTITY;
        return Ok(response);
    }
    Ok(response)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stock_form_keeps_masked_secrets_when_editing_and_applies_trigger_values() {
        let fields = [
            ("hook[token]", SECRET_MASK),
            ("hook[signing_token]", ""),
            ("hook[push_events]", "true"),
            ("hook[issues_events]", "0"),
            ("hook[enable_ssl_verification]", "1"),
        ]
        .into_iter()
        .map(|(key, value)| (key.to_owned(), value.to_owned()))
        .collect();
        let update = changes(&fields, true).map_err(|error| error.1).unwrap();
        assert_eq!(update.token, None);
        assert_eq!(update.signing_token, None);
        assert_eq!(update.issues_events, Some(false));
        assert_eq!(update.enable_ssl_verification, Some(true));
        assert_eq!(update.other["push_events"], true);
        assert_eq!(
            changes(&fields, false)
                .map_err(|error| error.1)
                .unwrap()
                .token
                .as_deref(),
            Some(SECRET_MASK)
        );
    }
}
