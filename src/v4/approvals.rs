use super::{bad_request, issues::user, repository_for};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
    push_access,
    repository::Repo,
    review_sources, reviews,
};
use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/merge_requests/{iid}/imported_approvals",
            get(imported),
        )
        .route("/projects/{id}/merge_requests/{iid}/approvals", get(show))
        .route("/projects/{id}/merge_requests/{iid}/approve", post(approve))
        .route(
            "/projects/{id}/merge_requests/{iid}/unapprove",
            post(unapprove),
        )
}

#[derive(sqlx::FromRow)]
struct Review {
    id: Uuid,
    iid: i64,
    source_branch: String,
    target_branch: String,
    foreign_source: bool,
}

struct Context {
    repo: Repo,
    digest: [u8; 32],
    review: Review,
    status: reviews::Status,
}
impl Context {
    async fn load(app: &App, headers: &HeaderMap, id: &str, iid: i64) -> WebResult<Self> {
        let (actor, digest) = authenticated_v4(&app.db, headers).await?;
        let (_, repo) = repository_for(app, actor, id).await?;
        let review: Review = sqlx::query_as(
            "SELECT id,iid,source_branch,target_branch,
            EXISTS(SELECT FROM review_sources s WHERE s.review_id=r.id) AS foreign_source
            FROM reviews r WHERE project_id=$1 AND iid=$2",
        )
        .bind(repo.id)
        .bind(iid)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        // Fork snapshots may need their own DB connection, so refresh before acquiring any locks.
        let status = reviews::status(
            &app.db,
            &repo,
            review.id,
            &review.source_branch,
            &review.target_branch,
        )
        .await?;
        Ok(Self {
            repo,
            digest,
            review,
            status,
        })
    }

    fn open(&self) -> bool {
        self.status.state == "open"
            && self.status.archive.is_none()
            && self.status.revisions.is_some()
    }

    async fn eligible(&self, db: &mut PgConnection, level: Permission) -> WebResult<bool> {
        if level >= Permission::Write {
            return Ok(true);
        }
        sqlx::query_scalar(
            "SELECT author=$2 OR assignee_name IS NOT DISTINCT FROM $2
            FROM review_details WHERE id=$1",
        )
        .bind(self.review.id)
        .bind(&self.repo.actor)
        .fetch_one(db)
        .await
        .map_err(internal)
    }

    async fn summary(&self, db: &mut PgConnection) -> WebResult<ApprovalState> {
        let head = self.status.revisions.as_ref().map(|r| &r.head);
        let (approved_by, mine) = votes(
            db,
            self.review.id,
            head.map(String::as_str),
            self.status.archive.is_some(),
            &self.repo.actor,
        )
        .await?;
        Ok(ApprovalState {
            approved: !approved_by.is_empty(),
            approved_by,
            user_has_approved: mine,
            user_can_approve: self.open()
                && !mine
                && self.eligible(db, self.repo.permission).await?,
        })
    }
}
pub(super) async fn votes(
    db: &mut PgConnection,
    review: Uuid,
    head: Option<&str>,
    imported: bool,
    actor: &str,
) -> WebResult<(Vec<Value>, bool)> {
    let mut rows = sqlx::query_as::<_, (i64, String, DateTime<Utc>)>(
            "SELECT u.api_id,a.username,a.approved_at
            FROM (SELECT username,approved_at FROM review_approvals WHERE review_id=$1 AND head_sha=$2 AND NOT $3
                UNION ALL SELECT username,approved_at FROM gitlab_review_approvals WHERE review_id=$1 AND $3) a
            JOIN accounts u USING(username) ORDER BY a.approved_at,a.username",
        )
        .bind(review)
        .bind(head).bind(imported)
        .fetch(&mut *db);
    let mut approved_by = Vec::new();
    let mut mine = false;
    let mut bytes = 0;
    while let Some((id, name, date)) = rows.try_next().await.map_err(internal)? {
        mine |= name == actor;
        let vote = json!({"user":user(id,&name),"approved_at":date});
        bytes += serde_json::to_vec(&vote).map_err(internal)?.len() + 1;
        if bytes > crate::repository::LIST_LIMIT as usize - 128 {
            return Err(super::json::limit());
        }
        approved_by.push(vote);
    }
    Ok((approved_by, mine))
}

async fn imported(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
) -> WebResult<Json<Vec<Value>>> {
    let (project, repo) = super::repository(&app, &headers, &id).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    let review: Uuid = sqlx::query_scalar("SELECT id FROM reviews WHERE project_id=$1 AND iid=$2")
        .bind(project.id)
        .bind(iid)
        .fetch_optional(&mut *db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    Ok(Json(
        votes(&mut db, review, None, true, &repo.actor).await?.0,
    ))
}
#[derive(Serialize)]
struct ApprovalState {
    approved: bool,
    approved_by: Vec<Value>,
    user_has_approved: bool,
    user_can_approve: bool,
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct ReviewedVersion {
    sha: Option<String>,
}

async fn show(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(version): Query<ReviewedVersion>,
) -> WebResult<Json<ApprovalState>> {
    let ctx = Context::load(&app, &headers, &id, iid).await?;
    if let Some(sha) = version.sha
        && ctx.status.revisions.as_ref().is_none_or(|r| r.head != sha)
    {
        return Err(WebError(StatusCode::CONFLICT, "Source SHA changed"));
    }
    let mut db = app.db.acquire().await.map_err(internal)?;
    Ok(Json(ctx.summary(&mut db).await?))
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Approve {
    sha: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    publish_review: bool,
}
fn options<T: serde::de::DeserializeOwned + Default>(
    headers: &HeaderMap,
    bytes: &[u8],
) -> WebResult<T> {
    if bytes.is_empty() {
        return Ok(T::default());
    }
    let mime = headers
        .get(axum::http::header::CONTENT_TYPE)
        .and_then(|h| h.to_str().ok())
        .and_then(|h| h.split(';').next())
        .unwrap_or_default()
        .trim();
    if !mime.eq_ignore_ascii_case("application/json") {
        return Err(WebError(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "Use application/json for approval parameters",
        ));
    }
    super::input::json_object(bytes).ok_or_else(|| bad_request("Invalid approval parameters"))
}
fn expected_sha(body: Option<String>, query: Option<String>) -> WebResult<Option<String>> {
    if body
        .as_ref()
        .zip(query.as_ref())
        .is_some_and(|(a, b)| a != b)
    {
        return Err(bad_request("Conflicting source SHAs"));
    }
    Ok(body.or(query))
}
async fn approve(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<Approve>,
    body: axum::body::Bytes,
) -> WebResult<(StatusCode, Json<ApprovalState>)> {
    let body: Approve = options(&headers, &body)?;
    if body.publish_review || query.publish_review {
        return Err(bad_request(
            "Publishing pending review comments is unavailable",
        ));
    }
    let ctx = Context::load(&app, &headers, &id, iid).await?;
    mutate(
        &app,
        ctx,
        Action::Approve,
        expected_sha(body.sha, query.sha)?,
    )
    .await
}
async fn unapprove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<ReviewedVersion>,
    body: axum::body::Bytes,
) -> WebResult<(StatusCode, Json<ApprovalState>)> {
    let body: ReviewedVersion = options(&headers, &body)?;
    let ctx = Context::load(&app, &headers, &id, iid).await?;
    mutate(
        &app,
        ctx,
        Action::Withdraw,
        expected_sha(body.sha, query.sha)?,
    )
    .await
}
enum Action {
    Approve,
    Withdraw,
}

async fn mutate(
    app: &App,
    ctx: Context,
    action: Action,
    expected: Option<String>,
) -> WebResult<(StatusCode, Json<ApprovalState>)> {
    let repo = &ctx.repo;
    if ctx.status.archive.is_some() {
        return Err(super::archived_reviews::immutable());
    }
    if !ctx.open() {
        return Err(match action {
            Action::Approve => WebError(
                StatusCode::CONFLICT,
                "Approval requires an open merge request with a source revision",
            ),
            Action::Withdraw => missing(),
        });
    }
    let head = &ctx.status.revisions.as_ref().ok_or_else(missing)?.head;
    if expected.as_ref().is_some_and(|sha| sha != head) {
        return Err(WebError(StatusCode::CONFLICT, "Source SHA changed"));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    let level =
        push_access::lock_membership(&mut tx, repo.id, &repo.actor, repo.permission).await?;
    lock_token(&mut tx, &repo.actor, &ctx.digest).await?;
    let review = reviews::lock_review(&mut tx, repo.id, ctx.review.id).await?;
    if !ctx.eligible(&mut tx, level).await? {
        return Err(super::issues::forbidden());
    }
    let source = if ctx.review.foreign_source {
        review_sources::reference(ctx.review.id)
    } else {
        format!("refs/heads/{}", ctx.review.source_branch)
    };
    let merged = format!("refs/forge/merged/{}/head", ctx.review.id);
    let closed = format!("refs/forge/closed/{}", ctx.review.id);
    // Hold the reviewed ref and absence of both final-state markers across the SQL commit.
    let _guard = review_sources::guard_refs(
        &repo.path,
        &[(&source, Some(head)), (&merged, None), (&closed, None)],
    )
    .await?;
    let reviewer: Option<String> = sqlx::query_scalar(
        "SELECT username FROM review_reviewers WHERE project_id=$1 AND review_iid=$2",
    )
    .bind(repo.id)
    .bind(ctx.review.iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let assign_reviewer =
        matches!(action, Action::Approve) && reviewer.is_none() && repo.actor != review.author;
    let before = if assign_reviewer || reviewer.as_deref() == Some(repo.actor.as_str()) {
        reviews::webhook::before(app, &mut tx, repo, ctx.review.id).await?
    } else {
        None
    };
    match action {
        Action::Approve => {
            let result=sqlx::query("INSERT INTO review_approvals(review_id,username,head_sha) VALUES ($1,$2,$3)
                ON CONFLICT(review_id,username) DO UPDATE SET head_sha=excluded.head_sha,approved_at=clock_timestamp()
                WHERE review_approvals.head_sha<>excluded.head_sha")
                .bind(ctx.review.id).bind(&repo.actor).bind(head).execute(&mut *tx).await.map_err(internal)?;
            if result.rows_affected() == 0 {
                return Err(WebError(
                    StatusCode::UNAUTHORIZED,
                    "You already approved this revision",
                ));
            }
            if assign_reviewer {
                sqlx::query("INSERT INTO review_reviewers(project_id,review_iid,username) VALUES($1,$2,$3) ON CONFLICT DO NOTHING")
                    .bind(repo.id).bind(ctx.review.iid).bind(&repo.actor).execute(&mut *tx).await.map_err(internal)?;
            }
        }
        Action::Withdraw => {
            let result = sqlx::query(
                "DELETE FROM review_approvals WHERE review_id=$1 AND username=$2 AND head_sha=$3",
            )
            .bind(ctx.review.id)
            .bind(&repo.actor)
            .bind(head)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
            if result.rows_affected() == 0 {
                return Err(missing());
            }
            sqlx::query("UPDATE review_reviewers SET unapproved_sha=$4 WHERE project_id=$1 AND review_iid=$2 AND username=$3")
                .bind(repo.id).bind(ctx.review.iid).bind(&repo.actor).bind(head).execute(&mut *tx).await.map_err(internal)?;
        }
    }
    let summary = ctx.summary(&mut tx).await?;
    if let Some(before) = before {
        reviews::webhook::enqueue(
            app,
            &mut tx,
            repo,
            ctx.review.id,
            &repo.actor,
            reviews::webhook::Change::Review(before),
        )
        .await?;
    }
    let change = match action {
        Action::Approve => reviews::webhook::Change::Approve,
        Action::Withdraw => reviews::webhook::Change::Withdraw,
    };
    reviews::webhook::enqueue(app, &mut tx, repo, ctx.review.id, &repo.actor, change).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(summary)))
}
