use super::{Stats, Target, duration};
use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal, missing},
    v4::{
        bad_request, input::Input, issues, merge_request_access, parameter_error, project_error,
        viewer,
    },
};
use axum::{
    Extension, Json, Router,
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(Clone, Copy)]
pub(super) enum Kind {
    Issue,
    Review,
}
#[derive(Clone, Copy)]
enum Change {
    Estimate,
    ResetEstimate,
    Spend,
    ResetSpent,
}

pub(in crate::v4) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/issues/{iid}/time_stats", get(read))
        .route(
            "/projects/{id}/issues/{iid}/time_estimate",
            post(write).layer(Extension(Change::Estimate)),
        )
        .route(
            "/projects/{id}/issues/{iid}/reset_time_estimate",
            post(write).layer(Extension(Change::ResetEstimate)),
        )
        .route(
            "/projects/{id}/issues/{iid}/add_spent_time",
            post(write).layer(Extension(Change::Spend)),
        )
        .route(
            "/projects/{id}/issues/{iid}/reset_spent_time",
            post(write).layer(Extension(Change::ResetSpent)),
        )
        .layer(Extension(Kind::Issue))
        .merge(
            Router::new()
                .route("/projects/{id}/merge_requests/{iid}/time_stats", get(read))
                .route(
                    "/projects/{id}/merge_requests/{iid}/time_estimate",
                    post(write).layer(Extension(Change::Estimate)),
                )
                .route(
                    "/projects/{id}/merge_requests/{iid}/reset_time_estimate",
                    post(write).layer(Extension(Change::ResetEstimate)),
                )
                .route(
                    "/projects/{id}/merge_requests/{iid}/add_spent_time",
                    post(write).layer(Extension(Change::Spend)),
                )
                .route(
                    "/projects/{id}/merge_requests/{iid}/reset_spent_time",
                    post(write).layer(Extension(Change::ResetSpent)),
                )
                .layer(Extension(Kind::Review)),
        )
}

impl Stats {
    pub(in crate::v4) fn json(&self) -> Json<Value> {
        Json(Self::totals(self.time_estimate, self.total_time_spent))
    }

    // Embedded REST summaries do not need the GraphQL timelog count.
    pub(in crate::v4) fn totals(time_estimate: i32, total_time_spent: i32) -> Value {
        json!({
            "time_estimate": time_estimate,
            "total_time_spent": total_time_spent,
            "human_time_estimate": duration::display(time_estimate),
            "human_total_time_spent": duration::display(total_time_spent),
        })
    }
}

impl Kind {
    pub(super) async fn context(
        self,
        app: &App,
        actor: String,
        id: &str,
    ) -> WebResult<issues::Context> {
        match self {
            Self::Issue => issues::Context::issue_reader_for(app, actor, id).await,
            Self::Review => issues::Context::reader_for(app, actor, id).await,
        }
    }

    async fn target(
        self,
        db: &mut PgConnection,
        ctx: &issues::Context,
        iid: i64,
    ) -> WebResult<Target> {
        match self {
            Self::Issue => ctx.readable_issue_id(db, iid).await.map(Target::Issue),
            Self::Review => {
                if !merge_request_access::existing_access(db, ctx.project.id, &ctx.actor).await? {
                    return Err(missing());
                }
                sqlx::query_scalar::<_, Uuid>(
                    "SELECT id FROM reviews WHERE project_id=$1 AND iid=$2",
                )
                .bind(ctx.project.id)
                .bind(iid)
                .fetch_optional(db)
                .await
                .map_err(internal)?
                .map(Target::Review)
                .ok_or_else(missing)
            }
        }
    }
}

async fn read(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path((id, iid)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let ctx = kind
        .context(&app, viewer(&app, &headers).await?, &id)
        .await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    let target = kind.target(&mut db, &ctx, iid).await?;
    Ok(target.stats(&mut db).await?.json())
}

#[derive(Default, Deserialize)]
struct Entry {
    duration: Option<String>,
    summary: Option<String>,
}

fn invalid(message: Value) -> Response {
    (StatusCode::BAD_REQUEST, Json(json!({"message":message}))).into_response()
}

async fn write(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Extension(change): Extension<Change>,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<Entry>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    let (actor, token) = access::authenticated_v4(&app.db, &headers)
        .await
        .map_err(project_error)?;
    let ctx = kind.context(&app, actor, &id).await?;
    let entry = if headers.contains_key(header::CONTENT_TYPE)
        && !headers
            .get(header::CONTENT_LENGTH)
            .is_some_and(|n| n == "0")
    {
        Input::<Entry>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid time tracking parameters"))?
            .0
    } else {
        Entry::default()
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    let target = lock_target(&mut tx, kind, &ctx, iid, &token).await?;
    let mut stats = target.stats(&mut tx).await?;
    let duration = entry.duration.or(query.duration);
    let seconds = duration.as_deref().and_then(duration::parse);
    let mut status = StatusCode::OK;
    if matches!(change, Change::Estimate | Change::Spend) && duration.is_none() {
        return Ok(parameter_error("duration is missing").into_response());
    }
    match change {
        Change::Estimate => {
            let Some(seconds) = seconds.filter(|s| *s >= 0) else {
                return Ok(invalid(json!(
                    "400 Bad request - {:reason=>\"Time estimate must have a valid format and be greater than or equal to zero.\"}"
                )));
            };
            stats.time_estimate = seconds;
        }
        Change::ResetEstimate => stats.time_estimate = 0,
        Change::Spend | Change::ResetSpent => {
            let (delta, summary) = if matches!(change, Change::ResetSpent) {
                (-stats.total_time_spent, None)
            } else {
                let Some(seconds) = seconds.filter(|s| *s != 0) else {
                    return Ok(invalid(json!({"timelogs.time_spent":["can't be blank"]})));
                };
                status = StatusCode::CREATED;
                (seconds, entry.summary.or(query.summary))
            };
            let total = stats.total_time_spent.saturating_add(delta);
            if total < 0 {
                return Ok(invalid(
                    json!({"base":["Time to subtract exceeds the total time spent"],"timelogs.base":["Total time spent cannot be negative."]}),
                ));
            }
            if total > 126_230_400 {
                return Ok(invalid(
                    json!({"timelogs.base":["Total time spent cannot exceed 4 years."]}),
                ));
            }
            if let Some(text) = &summary {
                if text.chars().count() > 255 {
                    return Ok(invalid(
                        json!({"timelogs.summary":["is too long (maximum is 255 characters)"]}),
                    ));
                }
                issues::validate_text(text, 1020, false)?;
            }
            let (issue, review) = target.ids();
            sqlx::query("INSERT INTO timelogs(issue_id,review_id,actor,time_spent,summary) VALUES ($1,$2,$3,$4,$5)")
                .bind(issue).bind(review).bind(&ctx.actor).bind(delta).bind(summary)
                .execute(&mut *tx).await.map_err(internal)?;
            stats.total_time_spent = total;
        }
    }
    let update = match target {
        // Issue timelogs touch their parent at most once a minute. An estimate
        // is an edit to the parent itself and must be saved immediately.
        Target::Issue(id) if matches!(change, Change::Spend | Change::ResetSpent) => sqlx::query(
            "UPDATE issues SET updated_at=statement_timestamp()
                         WHERE id=$1 AND updated_at<=statement_timestamp()-interval '1 minute'",
        )
        .bind(id),
        Target::Issue(id) => {
            sqlx::query("UPDATE issues SET time_estimate=$2,updated_at=now() WHERE id=$1")
                .bind(id)
                .bind(stats.time_estimate)
        }
        Target::Review(id) => {
            sqlx::query("UPDATE reviews SET time_estimate=$2,updated_at=now() WHERE id=$1")
                .bind(id)
                .bind(stats.time_estimate)
        }
    };
    update.execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((status, stats.json()).into_response())
}

pub(super) async fn lock_target(
    db: &mut PgConnection,
    kind: Kind,
    ctx: &issues::Context,
    iid: i64,
    token: &[u8; 32],
) -> WebResult<Target> {
    let minimum = match kind {
        Kind::Issue => Permission::Plan,
        Kind::Review => Permission::Write,
    };
    if ctx.permission < minimum
        || (ctx.project.direct_level.is_none() && ctx.project.group_level.is_none())
    {
        kind.target(db, ctx, iid).await?;
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    ctx.lock_issue_membership(db).await?;
    access::lock_token(db, &ctx.actor, token).await?;
    // Serialize corrections and resets on the parent before reading the current sum.
    let target = kind.target(db, ctx, iid).await?;
    let lock = match target {
        Target::Issue(id) => sqlx::query("SELECT FROM issues WHERE id=$1 FOR UPDATE").bind(id),
        Target::Review(id) => sqlx::query("SELECT FROM reviews WHERE id=$1 FOR UPDATE").bind(id),
    };
    lock.fetch_optional(&mut *db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    Ok(target)
}
