use super::{groups, input::WriteResult, lifecycle};
use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal},
    ci::secrets::{Key, Scope},
};
use axum::{
    Extension, Json, Router,
    body::Bytes,
    extract::{OriginalUri, Path, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection, Postgres, Transaction};
use uuid::Uuid;

pub(super) mod catalog;
pub(crate) mod commands;
mod datadog;
pub(crate) mod delivery;
pub(super) mod history;
mod irker;
pub(super) mod jira;
pub(super) mod service;
mod tasks;
pub(crate) mod tracker;
pub(crate) mod wiki;

#[derive(Clone, Copy)]
enum Kind {
    Project,
    Group,
}

pub(super) fn routes() -> Router<App> {
    let mut router = Router::new();
    for (base, kind) in [
        ("/projects/{id}/integrations", Kind::Project),
        ("/projects/{id}/services", Kind::Project),
        ("/groups/{group}/integrations", Kind::Group),
    ] {
        router = router.route(base, get(list).layer(Extension(kind))).route(
            &format!("{base}/{{slug}}"),
            get(detail)
                .put(update)
                .delete(remove)
                .layer(Extension(kind)),
        );
    }
    router.merge(tracker::routes()).merge(commands::routes())
}

#[derive(Clone, Copy)]
struct Target {
    project: Option<Uuid>,
    group: Option<i64>,
}

fn missing() -> WebError {
    WebError(StatusCode::NOT_FOUND, "404 Integration Not Found")
}

async fn authorize(
    app: &App,
    headers: &HeaderMap,
    kind: Kind,
    id: &str,
    disable: bool,
) -> WebResult<(Target, Transaction<'static, Postgres>)> {
    let (actor, digest) = access::authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let forbidden = WebError(StatusCode::FORBIDDEN, "403 Forbidden");
    let target = match kind {
        Kind::Project => {
            let p = super::find_from_connection(&mut *tx, &actor, id, super::VISIBLE_PROJECTS)
                .await
                .map_err(super::project_error)?;
            let role = Permission::from_role(&p.role)?;
            if role < Permission::Maintain
                || crate::push_access::lock_membership(&mut tx, p.id, &actor, role).await?
                    < Permission::Maintain
            {
                return Err(forbidden);
            }
            if !disable && !lifecycle::is_writable(&mut tx, p.id).await? {
                return Err(forbidden);
            }
            Target {
                project: Some(p.id),
                group: None,
            }
        }
        Kind::Group => {
            let g = groups::planning(&mut tx, &actor, id)
                .await
                .map_err(|error| {
                    if error.0 == StatusCode::NOT_FOUND {
                        WebError(error.0, "404 Group Not Found")
                    } else {
                        error
                    }
                })?;
            if g.access_level < 50 || (!disable && (g.archived || g.pending_deletion)) {
                return Err(forbidden);
            }
            Target {
                project: None,
                group: Some(g.id),
            }
        }
    };
    access::lock_token(&mut tx, &actor, &digest).await?;
    Ok((target, tx))
}

#[derive(FromRow)]
struct Setting {
    id: i64,
    slug: String,
    project_id: Option<Uuid>,
    group_id: Option<i64>,
    active: bool,
    inherited: bool,
    properties: Option<Vec<u8>>,
    events: Value,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

impl Setting {
    const COLUMNS: &str =
        "i.id,i.slug,(SELECT p.id FROM forge_projects p WHERE p.api_id=i.project_id) AS project_id,
        i.group_id,i.active,i.inherited,i.properties,i.events,i.created_at,i.updated_at";

    fn inherited_by(&self, target: Target) -> bool {
        self.inherited || self.project_id != target.project || self.group_id != target.group
    }

    fn decrypt(&self, key: &Key) -> WebResult<Value> {
        let Some(ciphertext) = &self.properties else {
            return Ok(json!({}));
        };
        let raw = key
            .open_bytes(
                self.project_id.unwrap_or_default(),
                &self.slug,
                Scope::Integration(self.id, self.group_id.unwrap_or_default()),
                ciphertext,
            )
            .map_err(internal)?;
        serde_json::from_slice(&raw).map_err(internal)
    }

    fn render(&self, target: Target, key: Option<&Key>) -> WriteResult<Value> {
        let spec = catalog::spec(&self.slug, false, target.group.is_some())?;
        let mut result = json!({
            "id":self.id,"title":spec.title,"slug":self.slug,"active":self.active,
            "created_at":self.created_at.to_rfc3339_opts(SecondsFormat::Millis,true),
            "updated_at":self.updated_at.to_rfc3339_opts(SecondsFormat::Millis,true),
            "inherited":self.inherited_by(target),
        });
        for (field, default) in catalog::events().as_object().unwrap() {
            result[field] = self.events.get(field).unwrap_or(default).clone();
        }
        if let Some(key) = key {
            let properties = self.decrypt(key)?;
            result["properties"] =
                spec.public_properties(target.group.is_some() && self.slug == "slack", &properties);
            match self.slug.as_str() {
                "jira" if !self.active => {
                    let (defaults, _) = catalog::initial_settings("jira");
                    result["properties"] = spec.public_properties(false, &defaults);
                }
                "datadog" if !self.active => datadog::disabled(&mut result["properties"]),
                "drone-ci" => {
                    result["properties"]["enable_ssl_verification"] =
                        json!(service::drone_ssl(&properties))
                }
                "teamcity" => {
                    result["properties"]["enable_ssl_verification"] =
                        json!(service::teamcity_ssl(&properties))
                }
                "emails-on-push" if properties["branches_to_be_notified"].is_null() => {
                    result["properties"]["branches_to_be_notified"] = json!("all");
                }
                "buildkite" => result["properties"]["enable_ssl_verification"] = json!(true),
                "apple-app-store" | "google-play" if !self.active => {
                    let flag = if self.slug == "apple-app-store" {
                        "app_store_protected_refs"
                    } else {
                        "google_play_protected_refs"
                    };
                    result["properties"][flag] = json!(true);
                }
                _ => {}
            }
        }
        Ok(result)
    }
}

struct Configured {
    events: Value,
    slug: String,
    properties: Value,
}

async fn active(
    db: &mut PgConnection,
    key: &Key,
    project: Uuid,
    event: &str,
    integration: i64,
) -> WebResult<Option<Configured>> {
    sqlx::query_as::<_, Setting>(&format!(
        "SELECT {} FROM project_event_integrations($1,$2) i WHERE i.id=$3",
        Setting::COLUMNS
    ))
    .bind(project)
    .bind(event)
    .bind(integration)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .map(|s| {
        Ok(Configured {
            properties: s.decrypt(key)?,
            events: s.events,
            slug: s.slug,
        })
    })
    .transpose()
}

enum Change<'a> {
    Custom(&'a Value),
    Inherit,
    Disable { inherited: bool },
}

impl Target {
    async fn lock(self, db: &mut PgConnection, slug: &str) -> WebResult<()> {
        // A project can enable at most one issue tracker. Competing PUTs on
        // different tracker names must serialize before the availability check.
        let slug = if tracker::is_tracker(slug) {
            "issue-tracker"
        } else {
            slug
        };
        // A project may opt into its parent while that parent is being changed.
        // Independent root namespaces never need to wait for each other's DNS.
        sqlx::query(
            "SELECT pg_advisory_xact_lock(734904,hashtext(traversal_ids[1]::text||':'||$3))
             FROM namespaces WHERE id=coalesce($2,(SELECT namespace_id FROM forge_projects WHERE id=$1))",
        )
        .bind(self.project)
        .bind(self.group)
        .bind(slug)
        .execute(db)
        .await
        .map_err(internal)?;
        Ok(())
    }

    async fn lookup(self, db: &mut PgConnection, slug: &str) -> WebResult<Option<Setting>> {
        sqlx::query_as(&format!(
            "SELECT {} FROM integration_sources($1,$2) i WHERE i.slug=$3",
            Setting::COLUMNS
        ))
        .bind(self.project)
        .bind(self.group)
        .bind(slug)
        .fetch_optional(db)
        .await
        .map_err(internal)
    }

    async fn parent(self, db: &mut PgConnection, slug: &str) -> WebResult<Setting> {
        let group: Option<i64> = sqlx::query_scalar(
            "SELECT coalesce((SELECT namespace_id FROM forge_projects WHERE id=$1),
                        (SELECT parent_id FROM namespaces WHERE id=$2))",
        )
        .bind(self.project)
        .bind(self.group)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
        Self {
            project: None,
            group,
        }
        .lookup(db, slug)
        .await?
        .ok_or_else(|| super::bad_request("Default integration not found."))
    }

    async fn save(
        self,
        db: &mut PgConnection,
        key: &Key,
        slug: &str,
        events: &Value,
        change: Change<'_>,
    ) -> WebResult<()> {
        // Allocate before sealing so that swapping even two configurations of
        // the same kind cannot move the ciphertext to another namespace.
        let id: i64 = sqlx::query_scalar(
            "SELECT coalesce((SELECT id FROM integrations
                              WHERE (project_id=(SELECT api_id FROM forge_projects WHERE id=$1) OR group_id=$2)
                              AND slug=$3),
                              nextval('integrations_id_seq'))",
        )
        .bind(self.project)
        .bind(self.group)
        .bind(slug)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
        let (properties, inherited, active) = match change {
            Change::Custom(properties) => (Some(properties), false, true),
            Change::Inherit => (None, true, true),
            Change::Disable { inherited } => (None, inherited, false),
        };
        let encrypted = properties
            .map(|data| {
                key.seal(
                    self.project.unwrap_or_default(),
                    slug,
                    Scope::Integration(id, self.group.unwrap_or_default()),
                    &data.to_string(),
                )
            })
            .transpose()
            .map_err(internal)?;
        sqlx::query(
            "INSERT INTO integrations(id,project_id,group_id,slug,events,properties,inherited,active)
             VALUES($1,(SELECT api_id FROM forge_projects WHERE id=$2),$3,$4,$5,$6,$7,$8)
             ON CONFLICT(id) DO UPDATE SET events=excluded.events,properties=excluded.properties,
             inherited=excluded.inherited,active=excluded.active,updated_at=clock_timestamp()",
        )
        .bind(id)
        .bind(self.project)
        .bind(self.group)
        .bind(slug)
        .bind(events)
        .bind(encrypted)
        .bind(inherited)
        .bind(active)
        .execute(db)
        .await
        .map_err(internal)?;
        Ok(())
    }
}

fn private(value: Value) -> Response {
    ([(header::CACHE_CONTROL, "no-store")], Json(value)).into_response()
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    Path(id): Path<String>,
) -> WriteResult<Response> {
    let (target, mut tx) = authorize(&app, &headers, kind, &id, false).await?;
    let rows = sqlx::query_as::<_, Setting>(&format!(
        "SELECT {} FROM integration_sources($1,$2) i WHERE i.active ORDER BY i.slug",
        Setting::COLUMNS
    ))
    .bind(target.project)
    .bind(target.group)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let result = rows
        .into_iter()
        .map(|row| row.render(target, None))
        .collect::<WriteResult<Vec<_>>>()?;
    Ok(private(Value::Array(result)))
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    Path((id, slug)): Path<(String, String)>,
) -> WriteResult<Response> {
    let (target, mut tx) = authorize(&app, &headers, kind, &id, false).await?;
    catalog::spec(&slug, false, target.group.is_some())?;
    if slug == "zentao" && target.project.is_some() {
        return Err(missing().into());
    }
    let row = target.lookup(&mut tx, &slug).await?.ok_or_else(missing)?;
    Ok(private(row.render(target, Some(&app.ci_key))?))
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    Path((id, slug)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    body: Bytes,
) -> WriteResult<Response> {
    // CE mounts one PUT per catalog entry. An unknown slug hits the API's
    // catch-all before authentication, regardless of whether the target exists.
    // Group availability remains a separate check after authorization.
    catalog::spec(&slug, true, false)?;
    let (target, tx) = authorize(&app, &headers, kind, &id, false).await?;
    let params = catalog::params(&headers, uri.query(), &body)?;
    save_settings(app, target, tx, slug, params, false).await
}

pub(super) async fn project_form(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    slug: &str,
    spec: &catalog::Spec,
) -> WebResult<Value> {
    let target = Target {
        project: Some(project),
        group: None,
    };
    let mut form = if let Some(row) = target.lookup(db, slug).await?.filter(|row| row.active) {
        project_form_values(app, target, spec, &row)?
    } else {
        let (defaults, mut events) = catalog::initial_settings(slug);
        events["properties"] = defaults;
        events
    };
    let parent: Option<Setting> = sqlx::query_as(&format!(
        "SELECT {} FROM integration_sources(NULL,(SELECT namespace_id FROM forge_projects WHERE id=$1)) i
         WHERE i.slug=$2 AND i.active",
        Setting::COLUMNS
    ))
    .bind(project)
    .bind(slug)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    if let Some(parent) = parent {
        form["parent"] = project_form_values(app, target, spec, &parent)?;
    }
    Ok(form)
}

// The CE override selector needs separate defaults and custom values. Apply
// the same project projection to both, without copying stored credentials.
fn project_form_values(
    app: &App,
    target: Target,
    spec: &catalog::Spec,
    row: &Setting,
) -> WebResult<Value> {
    let mut form = row
        .render(target, Some(&app.ci_key))
        .map_err(|_| missing())?;
    let saved = row.decrypt(&app.ci_key)?;
    for field in spec.required.iter().chain(&spec.text) {
        if spec.masked(&row.slug, field) {
            form["properties"][field] = json!(
                !row.inherited_by(target) && saved[field].as_str().is_some_and(|s| !s.is_empty())
            );
        }
    }
    for field in &spec.booleans {
        if let Some(value) = row.events.get(field) {
            form[field] = value.clone();
        } else if let Some(value) = saved[field].as_bool() {
            form["properties"][field] = json!(value);
        }
    }
    Ok(form)
}

pub(super) async fn update_form(
    app: App,
    headers: HeaderMap,
    id: String,
    slug: String,
    params: serde_json::Map<String, Value>,
    disable: bool,
) -> WriteResult<()> {
    if slug == "zentao" || !catalog::settings().any(|(s, _)| s == slug) {
        return Err(missing().into());
    }
    if disable {
        remove(
            State(app),
            headers,
            Extension(Kind::Project),
            Path((id, slug)),
        )
        .await?;
    } else {
        let (target, tx) = authorize(&app, &headers, Kind::Project, &id, false).await?;
        save_settings(app, target, tx, slug, params, true).await?;
    }
    Ok(())
}

async fn save_settings(
    app: App,
    target: Target,
    mut tx: Transaction<'static, Postgres>,
    slug: String,
    mut params: serde_json::Map<String, Value>,
    from_form: bool,
) -> WriteResult<Response> {
    let spec = catalog::spec(&slug, true, target.group.is_some())?;
    target.lock(&mut tx, &slug).await?;
    let current = target.lookup(&mut tx, &slug).await?;
    let inherited = current.as_ref().is_some_and(|s| s.inherited_by(target));
    let changes = if from_form && params.get("use_inherited_settings") == Some(&Value::Bool(true)) {
        // A reset uses only the parent's configuration. The browser has no
        // access to the parent credentials required by a normal custom PUT.
        catalog::Changes {
            inherit: Some(true),
            properties: Default::default(),
            events: Default::default(),
        }
    } else {
        if from_form && let Some(local) = current.as_ref().filter(|s| s.active && !inherited) {
            spec.retain_secrets(&slug, &local.decrypt(&app.ci_key)?, &mut params)?;
        }
        spec.changes(&slug, target.group.is_some(), &params)?
    };
    if tracker::is_tracker(&slug) {
        tracker::available(&mut tx, target.project, &slug).await?;
    }
    let mut previous = None;
    let mut reactivated = false;
    let mut legacy_branch = false;
    let mut check_jira = false;
    if changes.inherit.unwrap_or(inherited) {
        let parent = target.parent(&mut tx, &slug).await?;
        // CE presents the object saved by UpdateService on PUT. The bulk
        // propagation that follows is visible on the next GET. Keep only
        // the outgoing public response, never the former delivery target.
        reactivated = current.as_ref().is_some_and(|s| !s.active);
        // Push-only task services return the disabled local fields on this PUT.
        if let Some(local) = current.filter(|s| {
            (!inherited && s.active) || (reactivated && tasks::SUPPORTED.contains(&slug.as_str()))
        }) {
            previous = Some(local.render(target, Some(&app.ci_key))?);
        }
        target
            .save(&mut tx, &app.ci_key, &slug, &parent.events, Change::Inherit)
            .await?;
    } else {
        let first_save = current.is_none();
        let (mut properties, mut events) = match current {
            Some(s) if slug == "datadog" && !s.active => {
                let mut events = s.events;
                events["archive_trace_events"] = json!(false);
                (json!({}), events)
            }
            Some(s) => (s.decrypt(&app.ci_key)?, s.events),
            _ => catalog::initial_settings(&slug),
        };
        let connection = (slug == "jira").then(|| properties.clone());
        spec.clear_destinations(&slug, inherited, &mut properties, &changes.properties);
        properties
            .as_object_mut()
            .unwrap()
            .extend(changes.properties);
        events.as_object_mut().unwrap().extend(changes.events);
        // CE restores legacy branch preferences when reading the saved record.
        if slug == "pipelines-email"
            && properties.get("branches_to_be_notified").is_none()
            && properties["notify_only_default_branch"].is_boolean()
        {
            legacy_branch = true;
            properties["branches_to_be_notified"] =
                json!(if properties["notify_only_default_branch"] == false {
                    "all"
                } else {
                    "default"
                });
        }
        if slug == "datadog" {
            datadog::configure(&mut properties, &mut events, first_save);
        }
        catalog::validate(&app, &slug, &mut properties).await?;
        if let Some(before) = connection {
            check_jira = inherited
                || ["url", "api_url", "username", "password"]
                    .iter()
                    .any(|&name| before[name] != properties[name]);
        }
        target
            .save(
                &mut tx,
                &app.ci_key,
                &slug,
                &events,
                Change::Custom(&properties),
            )
            .await?;
    }
    let row = target.lookup(&mut tx, &slug).await?.ok_or_else(missing)?;
    let mut result = row.render(target, Some(&app.ci_key))?;
    if slug == "datadog" && !row.inherited_by(target) {
        // CE strips the in-memory values on PUT. GET and delivery retain the stored strings.
        for field in ["datadog_service", "datadog_env", "datadog_tags"] {
            if let Value::String(value) = &mut result["properties"][field] {
                *value = value.trim().to_owned();
            }
        }
    }
    if legacy_branch {
        result["properties"]["branches_to_be_notified"] = Value::Null;
    }
    if reactivated {
        // A restored child still reports its old active flag on the first PUT.
        result["active"] = Value::Bool(false);
    }
    if let Some(local) = previous {
        result["properties"] = local["properties"].clone();
        for field in catalog::events().as_object().unwrap().keys() {
            result[field] = local[field].clone();
        }
    }
    tx.commit().await.map_err(internal)?;
    if check_jira {
        // Discovery is advisory and runs only after a successful commit.
        // Never retry it with a different version of this configuration.
        tokio::spawn(async move {
            let _ = discover_jira(&app, row).await;
        });
    }
    Ok(private(result))
}

async fn discover_jira(app: &App, row: Setting) -> anyhow::Result<()> {
    let effective:bool=sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM integrations WHERE id=$1 AND updated_at=$2 AND properties=$3 AND active AND NOT inherited)"
    ).bind(row.id).bind(row.updated_at).bind(&row.properties).fetch_one(&app.db).await?;
    if !effective {
        return Ok(());
    }
    let mut properties = row
        .decrypt(&app.ci_key)
        .map_err(|_| anyhow::anyhow!("invalid Jira settings"))?;
    let client = jira::Client::new(&properties, &row.events)?;
    let deployment = client.deployment(&app.webhook_remote).await;
    if properties["deployment_type"] == deployment {
        return Ok(());
    }
    properties["deployment_type"] = json!(deployment);
    let sealed = app.ci_key.seal(
        row.project_id.unwrap_or_default(),
        &row.slug,
        Scope::Integration(row.id, row.group_id.unwrap_or_default()),
        &properties.to_string(),
    )?;
    // Preserve timestamps and pending work. A concurrent disable, edit or
    // key rotation invalidates the ciphertext used for this probe.
    sqlx::query("UPDATE integrations SET properties=$1 WHERE id=$2 AND updated_at=$3 AND properties=$4 AND active AND NOT inherited")
        .bind(sealed).bind(row.id).bind(row.updated_at).bind(row.properties).execute(&app.db).await?;
    Ok(())
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    Path((id, slug)): Path<(String, String)>,
) -> WriteResult<StatusCode> {
    let (target, mut tx) = authorize(&app, &headers, kind, &id, true).await?;
    catalog::spec(&slug, false, target.group.is_some())?;
    if slug == "zentao" && target.project.is_some() {
        return Err(missing().into());
    }
    target.lock(&mut tx, &slug).await?;
    let current = target.lookup(&mut tx, &slug).await?.ok_or_else(missing)?;
    super::require_unmodified_since(&headers, current.updated_at)?;
    target
        .save(
            &mut tx,
            &app.ci_key,
            &slug,
            &current.events,
            Change::Disable {
                inherited: current.inherited_by(target),
            },
        )
        .await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
