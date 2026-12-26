use super::{boolean, input::Input};
use crate::{
    App,
    access::{WebResult, authenticated_v4, identify_v4, internal},
    sessions::lock_browser_account,
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get as route_get,
};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use sqlx::{FromRow, PgConnection, PgExecutor, types::Json as SqlJson};
use uuid::Uuid;

const LEVELS: [&str; 6] = [
    "global",
    "watch",
    "participating",
    "mention",
    "disabled",
    "custom",
];

// CE's NotificationsDropdown appends Custom itself. Only a group or project
// can inherit the account level through the Global option.
pub(crate) fn dropdown_items(scoped: bool) -> String {
    let choices: Vec<_> = LEVELS
        .into_iter()
        .filter(|level| *level != "custom" && (scoped || *level != "global"))
        .collect();
    crate::web::escape(&json!(choices).to_string())
}

const EVENTS: [&str; 19] = [
    "new_release",
    "new_note",
    "new_issue",
    "reopen_issue",
    "close_issue",
    "reassign_issue",
    "issue_due",
    "new_merge_request",
    "push_to_merge_request",
    "reopen_merge_request",
    "close_merge_request",
    "reassign_merge_request",
    "change_reviewer_merge_request",
    "merge_merge_request",
    "failed_pipeline",
    "fixed_pipeline",
    "success_pipeline",
    "moved_project",
    "merge_when_pipeline_succeeds",
];

#[derive(FromRow)]
struct Settings {
    level: String,
    notification_email: Option<String>,
    events: SqlJson<Map<String, Value>>,
}

#[derive(Deserialize)]
pub(super) struct Changes {
    level: Option<String>,
    notification_email: Option<String>,
    #[serde(flatten)]
    fields: Map<String, Value>,
}

#[derive(Clone, Copy)]
enum Scope {
    Account,
    Group(i64),
    Project(Uuid),
}

impl Scope {
    fn ids(self) -> (Option<i64>, Option<Uuid>) {
        match self {
            Self::Account => (None, None),
            Self::Group(id) => (Some(id), None),
            Self::Project(id) => (None, Some(id)),
        }
    }

    async fn lookup(db: &mut PgConnection, actor: &str, group: bool, key: &str) -> WebResult<Self> {
        if group {
            Ok(Self::Group(
                super::groups::planning(db, actor, key).await?.id,
            ))
        } else {
            Ok(Self::Project(
                super::find_from_connection(db, actor, key, super::VISIBLE_PROJECTS)
                    .await?
                    .id,
            ))
        }
    }
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/groups/{id}/notification_settings",
            route_get(get_scoped).put(update_scoped),
        )
        .route(
            "/projects/{id}/notification_settings",
            route_get(get_scoped).put(update_scoped),
        )
}

async fn get_scoped(
    State(app): State<App>,
    headers: HeaderMap,
    Path(key): Path<String>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    let scope = Scope::lookup(
        &mut db,
        &actor,
        uri.path().starts_with("/api/v4/groups/"),
        &key,
    )
    .await?;
    load_scoped(&mut db, &actor, scope)
        .await
        .map(|settings| settings_response(settings, scope))
}

async fn update_scoped(
    State(app): State<App>,
    headers: HeaderMap,
    Path(key): Path<String>,
    OriginalUri(uri): OriginalUri,
    Input(changes): Input<Changes>,
) -> WebResult<Response> {
    let (actor, digest) = authenticated_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &actor, &digest).await?;
    let scope = Scope::lookup(
        &mut tx,
        &actor,
        uri.path().starts_with("/api/v4/groups/"),
        &key,
    )
    .await?;
    let response = apply(&mut tx, &actor, scope, changes).await?;
    tx.commit().await.map_err(internal)?;
    Ok(response)
}

async fn load_scoped(db: &mut PgConnection, actor: &str, scope: Scope) -> WebResult<Settings> {
    let (group, project) = scope.ids();
    sqlx::query_as(
        "SELECT coalesce(s.level,'global') AS level, s.notification_email,
                      coalesce(s.events,'{}'::jsonb) AS events
        FROM accounts a LEFT JOIN account_scoped_notification_settings s
          ON s.username=a.username AND s.namespace_id IS NOT DISTINCT FROM $2
            AND s.project_id IS NOT DISTINCT FROM $3
        WHERE a.username=$1",
    )
    .bind(actor)
    .bind(group)
    .bind(project)
    .fetch_one(db)
    .await
    .map_err(internal)
}

async fn load(conn: impl PgExecutor<'_>, actor: &str) -> WebResult<Settings> {
    sqlx::query_as(
        "SELECT COALESCE(s.level, 'participating') AS level, COALESCE(a.notification_email,a.primary_email) AS notification_email,
                COALESCE(s.events, '{}'::jsonb) AS events
         FROM accounts a LEFT JOIN account_notification_settings s USING (username)
         WHERE a.username=$1",
    )
    .bind(actor)
    .fetch_one(conn)
    .await
    .map_err(internal)
}

pub(crate) async fn account_level(app: &App, actor: &str) -> WebResult<String> {
    Ok(load(&app.db, actor).await?.level)
}

fn event_default(event: &str) -> Value {
    match event {
        "moved_project" => Value::Bool(true),
        "merge_when_pipeline_succeeds" => Value::Bool(false),
        _ => Value::Null,
    }
}

fn settings_response(mut settings: Settings, scope: Scope) -> Response {
    let mut body = json!({"level":settings.level});
    if matches!(scope, Scope::Account) {
        body["notification_email"] = json!(settings.notification_email);
    }
    if settings.level == "custom" {
        let events: Map<String, Value> = EVENTS
            .into_iter()
            .map(|event| {
                let value = settings
                    .events
                    .remove(event)
                    .unwrap_or_else(|| event_default(event));
                (event.to_owned(), value)
            })
            .collect();
        body["events"] = Value::Object(events);
    }
    Json(body).into_response()
}

pub(super) async fn get(State(app): State<App>, headers: HeaderMap) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    load(&app.db, &actor)
        .await
        .map(|settings| settings_response(settings, Scope::Account))
}

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Input(changes): Input<Changes>,
) -> WebResult<Response> {
    let (actor, digest) = authenticated_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &actor, &digest).await?;
    let response = apply(&mut tx, &actor, Scope::Account, changes).await?;
    tx.commit().await.map_err(internal)?;
    Ok(response)
}

async fn apply(
    db: &mut PgConnection,
    actor: &str,
    scope: Scope,
    mut changes: Changes,
) -> WebResult<Response> {
    let level = changes.level.as_deref();
    if let Some(level) = level.filter(|level| !LEVELS.contains(level)) {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"message": format!("'{level}' is not a valid level")})),
        )
            .into_response());
    }
    let mut events = Map::new();
    for event in EVENTS {
        let Some(value) = changes.fields.remove(event) else {
            continue;
        };
        let value = if value.is_null() && event_default(event).is_null() {
            Value::Null
        } else if let Ok(value) = boolean(value) {
            Value::Bool(value)
        } else {
            return Ok((
                StatusCode::BAD_REQUEST,
                Json(json!({"error": format!("{event} is invalid")})),
            )
                .into_response());
        };
        events.insert(event.to_owned(), value);
    }
    if level.is_some() || !events.is_empty() {
        match scope {
            Scope::Account => {
                sqlx::query("INSERT INTO account_notification_settings (username,level,events)
                    VALUES ($1, coalesce($2,'participating'), $3)
                    ON CONFLICT (username) DO UPDATE SET level=coalesce($2,account_notification_settings.level),
                    events=account_notification_settings.events || EXCLUDED.events")
                    .bind(actor).bind(level).bind(SqlJson(events)).execute(&mut *db).await.map_err(internal)?;
            }
            scope => {
                let (group, project) = scope.ids();
                sqlx::query("INSERT INTO account_scoped_notification_settings (username,namespace_id,project_id,level,events)
                    VALUES ($1,$2,$3,coalesce($4,'global'),$5)
                    ON CONFLICT (username,namespace_id,project_id) DO UPDATE SET
                    level=coalesce($4,account_scoped_notification_settings.level),
                    events=account_scoped_notification_settings.events || EXCLUDED.events")
                    .bind(actor).bind(group).bind(project).bind(level).bind(SqlJson(events))
                    .execute(&mut *db).await.map_err(internal)?;
            }
        }
    }
    let settings = match scope {
        Scope::Account => {
            if let Some(email) = changes.notification_email.as_deref()
                && !save_address(&mut *db, actor, email.trim()).await?
            {
                return Ok((StatusCode::BAD_REQUEST,
                    Json(json!({"message":{"notification_email":["must be an email you have verified"]}})))
                    .into_response());
            }
            load(&mut *db, actor).await?
        }
        scope => load_scoped(&mut *db, actor, scope).await?,
    };

    Ok(settings_response(settings, scope))
}

pub(crate) async fn save_group_address(
    db: &mut PgConnection,
    actor: &str,
    key: &str,
    email: &str,
) -> WebResult<Option<String>> {
    let (group, _) = Scope::lookup(db, actor, true, key).await?.ids();
    sqlx::query_scalar("INSERT INTO account_scoped_notification_settings(username,namespace_id,notification_email)
         SELECT $1,$2,NULLIF($3,'') WHERE $3='' OR forge_verified_email($1,$3)
         ON CONFLICT (username,namespace_id,project_id) DO UPDATE SET notification_email=EXCLUDED.notification_email
         RETURNING (SELECT name FROM namespaces WHERE id=$2)")
        .bind(actor).bind(group).bind(email).fetch_optional(db).await.map_err(internal)
}

pub(crate) async fn save_address(
    db: &mut sqlx::PgConnection,
    actor: &str,
    email: &str,
) -> WebResult<bool> {
    let result = sqlx::query(
        "UPDATE accounts SET notification_email=NULLIF($2,'')
        WHERE username=$1 AND ($2='' OR forge_verified_email($1,$2))",
    )
    .bind(actor)
    .bind(email)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(result.rows_affected() != 0)
}
