use super::{Recipient, SCOPE, Source, Target, target};
use crate::{
    App,
    access::{Permission, WebError, WebResult, identify_v4, internal, missing},
    v4::{self, Pagination, bad_request, groups, issues, members, profiles},
};
use axum::{
    Extension, Json, Router,
    body::Bytes,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::{delete, get, put},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;

pub(super) fn routes(name: &str) -> Router<App> {
    let path = format!("/{name}/{{id}}/access_requests");
    Router::new()
        .route(&path, get(list).post(submit))
        .route(&format!("{path}/{{user}}/approve"), put(approve))
        .route(&format!("{path}/{{user}}"), delete(decline))
}

// Submission and inspection start with resource visibility. Approval uses
// the stricter grant checks shared with membership invitations.
enum Action {
    Submit,
    Inspect,
}

async fn resolve(
    conn: &mut PgConnection,
    source: Source,
    id: &str,
    actor: &str,
    action: Action,
) -> WebResult<Target> {
    match source {
        Source::Group => {
            let group = groups::visible_members_group(conn, actor, id).await?;
            let allowed = match action {
                Action::Inspect => group.access_level >= 40,
                Action::Submit => {
                    group.access_level == 0
                        && group.request_access_enabled
                        && !group.archived
                        && !group.pending_deletion
                }
            };
            if !allowed {
                return Err(issues::forbidden());
            }
            Ok(Target::Group(group.id))
        }
        Source::Project => {
            let project =
                v4::find_from_connection(&mut *conn, actor, id, v4::VISIBLE_PROJECTS).await?;
            let allowed = match action {
                Action::Inspect => Permission::from_role(&project.role)? >= Permission::Maintain,
                Action::Submit => {
                    v4::lifecycle::writable(conn, project.id).await?;
                    project.direct_level.is_none()
                        && project.group_level.is_none()
                        && sqlx::query_scalar::<_, bool>(
                            "SELECT request_access_enabled FROM forge_projects WHERE id=$1 FOR SHARE",
                        )
                        .bind(project.id)
                        .fetch_one(conn)
                        .await
                        .map_err(internal)?
                }
            };
            if !allowed {
                return Err(issues::forbidden());
            }
            Ok(Target::Project {
                id: project.id,
                owner: project.owner,
                name: project.name,
            })
        }
    }
}

#[derive(sqlx::FromRow)]
struct Requester {
    api_id: i64,
    username: String,
    name: String,
    requested_at: DateTime<Utc>,
    blocked: bool,
}

impl Requester {
    fn json(self, app: &App) -> Value {
        let mut user = profiles::public_account(
            app,
            self.api_id,
            &self.username,
            self.name,
            None,
            self.blocked,
        );
        user["requested_at"] = json!(
            self.requested_at
                .to_rfc3339_opts(SecondsFormat::Millis, true)
        );
        user
    }
}

const FIELDS: &str =
    "u.api_id,u.username,coalesce(u.display_name,u.username) AS name,u.blocked,r.requested_at";

async fn list(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(query): Query<Pagination>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let (group, project) = resolve(&mut tx, source, &id, &actor, Action::Inspect)
        .await?
        .ids();
    let page = query.validate()?;
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM membership_requests WHERE {SCOPE}"
    ))
    .bind(group)
    .bind(project)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Requester> = sqlx::query_as(&format!(
        "SELECT {FIELDS} FROM membership_requests r JOIN accounts u ON u.api_id=r.user_id
         WHERE {SCOPE} ORDER BY r.requested_at,r.id LIMIT $3 OFFSET $4"
    ))
    .bind(group)
    .bind(project)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let data: Vec<_> = rows.into_iter().map(|row| row.json(&app)).collect();
    page.response(&app.origin, &uri, data, total as u64)
}

async fn submit(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let (group, project) = resolve(&mut tx, source, &id, &actor, Action::Submit)
        .await?
        .ids();
    let pending: Requester = sqlx::query_as(&format!(
        "WITH r AS (INSERT INTO membership_requests(group_id,project_id,user_id)
            SELECT $1,$2,api_id FROM accounts WHERE username=$3 AND NOT blocked AND NOT resource_bot
            ON CONFLICT DO NOTHING RETURNING user_id,requested_at)
         SELECT {FIELDS} FROM r JOIN accounts u ON u.api_id=r.user_id"
    ))
    .bind(group)
    .bind(project)
    .bind(actor)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(
        StatusCode::CONFLICT,
        "Access request already exists",
    ))?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(pending.json(&app))))
}

#[derive(Deserialize)]
struct Approval {
    access_level: Option<i32>,
}

async fn approve(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
    Query(query): Query<Approval>,
    body: Bytes,
) -> WebResult<Json<Value>> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let target = target(&mut tx, &actor, &id, source).await?;
    let (group, project) = target.ids();
    let level = if body.is_empty() {
        None
    } else {
        let data: Approval = if headers
            .get("content-type")
            .and_then(|v| v.to_str().ok())
            .is_some_and(|s| s.starts_with("application/x-www-form-urlencoded"))
        {
            serde_qs::Config::new()
                .use_form_encoding(true)
                .deserialize_bytes(&body)
                .ok()
        } else {
            v4::input::json_object(&body)
        }
        .ok_or_else(|| bad_request("Invalid approval parameters"))?;
        data.access_level
    }
    .or(query.access_level)
    .unwrap_or(30);
    target.check_level(level)?;
    // A failed grant rolls back the deletion. A retry or a second decision
    // must find a pending request for the same resource and account.
    let pending: Requester = sqlx::query_as(&format!(
        "DELETE FROM membership_requests r USING accounts u
         WHERE {SCOPE} AND r.user_id=$3 AND u.api_id=r.user_id AND NOT u.blocked RETURNING {FIELDS}"
    ))
    .bind(group)
    .bind(project)
    .bind(user)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let recipient = Recipient {
        api_id: user,
        username: pending.username.clone(),
    };
    target
        .grant(&mut tx, &actor, &recipient, level, None)
        .await?;
    tx.commit().await.map_err(internal)?;
    let mut approved = pending.json(&app);
    approved["access_level"] = json!(level);
    approved["requested_at"] = Value::Null;
    Ok(Json(approved))
}

async fn decline(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (actor, mut tx) = members::transaction(&app, &headers).await?;
    let (group, project) = target(&mut tx, &actor, &id, source).await?.ids();
    let result = sqlx::query(&format!(
        "DELETE FROM membership_requests WHERE {SCOPE} AND user_id=$3"
    ))
    .bind(group)
    .bind(project)
    .bind(user)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
