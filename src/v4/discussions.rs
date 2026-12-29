use super::{
    Page, Pagination, Project, bad_request, groups,
    input::WriteResult,
    issues::{self, Context},
    lifecycle, merge_request_access, notes, parameter_error, review_changes,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
    diff_position::Position,
    repository::{LIST_LIMIT, Repo},
    reviews,
};
use axum::{
    Json, Router,
    body::HttpBody,
    extract::{FromRequest, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgConnection, Postgres, Transaction};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/", get(list).post(create))
        .route("/{thread}", get(one).put(resolve))
        .route("/{thread}/notes", get(list_notes).post(reply))
        .route(
            "/{thread}/notes/{note}",
            get(one_note).put(update_note).delete(delete_note),
        )
}

// The CE drawer and GraphQL mutations share the same authorization and lock
// order. Recheck project visibility and permissions under the membership lock.
pub(super) async fn editor(
    app: &App,
    headers: &HeaderMap,
    project: &Project,
    expected_actor: &str,
    review_id: Uuid,
) -> WebResult<Transaction<'static, Postgres>> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    if actor != expected_actor {
        return Err(missing());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    lifecycle::writable(&mut tx, project.id).await?;
    sqlx::query("SELECT FROM projects WHERE id=$1 AND ready FOR SHARE")
        .bind(project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let unchanged: bool = sqlx::query_scalar(
        "SELECT EXISTS(
            SELECT FROM forge_readable_projects($1) p WHERE p.id=$2 AND p.role=$3
            AND greatest(p.direct_level,p.group_level) IS NOT DISTINCT FROM $4
            AND forge_repository_code_readable(p.id,$1)
        )",
    )
    .bind(&actor)
    .bind(project.id)
    .bind(&project.role)
    // A public reader and a project reporter can have the same role.
    .bind(project.direct_level.max(project.group_level))
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if !unchanged || !merge_request_access::existing_access(&mut tx, project.id, &actor).await? {
        return Err(issues::forbidden());
    }
    sqlx::query("SELECT FROM reviews WHERE id=$1 AND project_id=$2 FOR UPDATE")
        .bind(review_id)
        .bind(project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    lock_token(&mut tx, &actor, &token).await?;
    Ok(tx)
}

#[derive(sqlx::FromRow)]
pub(super) struct Parent {
    pub(super) id: Uuid,
    pub(super) author: String,
    pub(super) source_branch: String,
    pub(super) target_branch: String,
}
pub(super) async fn parent(db: &mut PgConnection, ctx: &Context, iid: i64) -> WebResult<Parent> {
    sqlx::query_as(
        "SELECT id,author,source_branch,target_branch FROM reviews WHERE project_id=$1 AND iid=$2",
    )
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
const SELECT: &str = "SELECT c.discussion_id,c.thread_id IS NULL AS individual,c.attributes,c.id,c.body,c.author,c.created_at,c.updated_at,
    a.api_id AS author_id,r.api_id AS parent_id FROM review_comment_details c
    JOIN reviews r ON r.id=c.review_id JOIN accounts a ON a.username=c.author WHERE c.review_id=$1";

// Only sort notes inside a thread. Discussion cursors and flat note pages use
// local IDs. The importer can insert replies before their CE anchor.
pub(super) const THREAD_NOTE_ORDER: &str = "c.created_at NULLS FIRST,
    (SELECT min(i.source_note) FROM gitlab_review_note_imports i
     JOIN gitlab_review_imports m USING (target_project,source_project,source_review)
     WHERE i.target_project=(SELECT project_id FROM reviews WHERE id=$1)
       AND i.comment_id=c.id AND m.review_id=$1 AND c.created_at IS NOT NULL
     HAVING count(*)=1) NULLS LAST,c.id";

#[derive(sqlx::FromRow)]
struct Entry {
    discussion_id: String,
    individual: bool,
    #[sqlx(flatten)]
    note: notes::Note,
}
#[derive(Serialize)]
pub(super) struct Discussion {
    pub(super) id: String,
    pub(super) individual_note: bool,
    pub(super) resolvable: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) resolved: Option<bool>,
    pub(super) notes: Vec<Value>,
}
async fn groups(
    db: &mut PgConnection,
    review: Uuid,
    ids: &[String],
    project: i64,
    iid: i64,
) -> WebResult<Vec<Discussion>> {
    let select = format!(
        "{SELECT} AND c.discussion_id=ANY($2) ORDER BY array_position($2,c.discussion_id),{THREAD_NOTE_ORDER}"
    );
    let mut rows = sqlx::query_as::<_, Entry>(&select)
        .bind(review)
        .bind(ids)
        .fetch(db);
    let mut groups: Vec<Discussion> = Vec::new();
    let mut used = 0;
    while let Some(row) = rows.try_next().await.map_err(internal)? {
        let note = row.note.json(notes::REVIEW, project, iid);
        used += serde_json::to_vec(&note).map_err(internal)?.len();
        if used > LIST_LIMIT as usize {
            return Err(super::json::limit());
        }
        if groups.last().is_none_or(|g| g.id != row.discussion_id) {
            groups.push(Discussion {
                id: row.discussion_id,
                individual_note: row.individual,
                resolvable: !row.individual,
                resolved: note["resolved"].as_bool(),
                notes: Vec::new(),
            });
        }
        groups.last_mut().unwrap().notes.push(note);
    }
    Ok(groups)
}
async fn discussion(
    db: &mut PgConnection,
    review: Uuid,
    id: &str,
    project: i64,
    iid: i64,
) -> WebResult<Response> {
    super::json::response(&review_group(db, review, id, project, iid).await?)
}

pub(super) async fn review_group(
    db: &mut PgConnection,
    review: Uuid,
    id: &str,
    project: i64,
    iid: i64,
) -> WebResult<Discussion> {
    groups(db, review, &[id.to_owned()], project, iid)
        .await?
        .pop()
        .ok_or_else(missing)
}
async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let page = q.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let review = parent(&mut tx, &ctx, iid).await?.id;
    let (items, total) = review_page(&mut tx, review, ctx.project.api_id, iid, &page).await?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, items, total)
}

pub(super) async fn review_page(
    db: &mut PgConnection,
    review: Uuid,
    project: i64,
    iid: i64,
    page: &Page,
) -> WebResult<(Vec<Discussion>, u64)> {
    let total: i64 = sqlx::query_scalar(
        "SELECT count(DISTINCT discussion_id) FROM review_comment_details WHERE review_id=$1",
    )
    .bind(review)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    let ids: Vec<String> = sqlx::query_scalar(
        "SELECT discussion_id FROM review_comment_details WHERE review_id=$1 GROUP BY discussion_id
        ORDER BY min(created_at) NULLS FIRST,min(id) LIMIT $2 OFFSET $3",
    )
    .bind(review)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    let items = groups(db, review, &ids, project, iid).await?;
    Ok((items, total as u64))
}

pub(super) async fn review_page_after(
    db: &mut PgConnection,
    review: Uuid,
    project: i64,
    iid: i64,
    size: i64,
    after: Option<(Option<DateTime<Utc>>, i64)>,
) -> WebResult<(Vec<Discussion>, Option<(Option<DateTime<Utc>>, i64)>)> {
    let (time, id) = after.map_or((None, None), |(time, id)| (time, Some(id)));
    let mut keys: Vec<(String, Option<DateTime<Utc>>, i64)> = sqlx::query_as(
        "WITH roots AS (
            SELECT DISTINCT ON(discussion_id) discussion_id,created_at,id
            FROM review_comment_details WHERE review_id=$1
            ORDER BY discussion_id,created_at NULLS FIRST,id
        )
        SELECT discussion_id,created_at,id FROM roots
        WHERE $3::bigint IS NULL
            OR $2::timestamptz IS NULL AND (created_at IS NOT NULL OR id > $3)
            OR (created_at,id) > ($2,$3)
        ORDER BY created_at NULLS FIRST,id LIMIT $4",
    )
    .bind(review)
    .bind(time)
    .bind(id)
    .bind(size + 1)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    let next = if keys.len() as i64 > size {
        keys.pop();
        keys.last().map(|(_, time, id)| (*time, *id))
    } else {
        None
    };
    let keys = keys.into_iter().map(|(key, _, _)| key).collect::<Vec<_>>();
    Ok((groups(db, review, &keys, project, iid).await?, next))
}

pub(super) async fn review_updates(
    app: &App,
    review: Uuid,
    project: i64,
    iid: i64,
    after: DateTime<Utc>,
    through: DateTime<Utc>,
) -> WebResult<Vec<(String, Value)>> {
    let rows = sqlx::query_as::<_, Entry>(&format!(
        "{SELECT} AND c.updated_at>$2 AND c.updated_at<=$3
         ORDER BY c.updated_at,c.id LIMIT 100",
    ))
    .bind(review)
    .bind(after)
    .bind(through)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    Ok(rows
        .into_iter()
        .map(|row| {
            (
                row.discussion_id,
                row.note.json(notes::REVIEW, project, iid),
            )
        })
        .collect())
}
async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread)): Path<(String, i64, String)>,
) -> WebResult<Response> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let review = parent(&mut tx, &ctx, iid).await?.id;
    discussion(&mut tx, review, &thread, ctx.project.api_id, iid).await
}

// CE validates an omitted payload as an empty parameter set. Nonempty
// requests still use Axum's content type, size and JSON checks.
struct DiscussionParams<T>(T);

impl<S: Send + Sync, T: serde::de::DeserializeOwned + Default> FromRequest<S>
    for DiscussionParams<T>
{
    type Rejection = Response;

    async fn from_request(request: Request, state: &S) -> Result<Self, Self::Rejection> {
        if request.body().is_end_stream() {
            return Ok(Self(T::default()));
        }
        let Json(params) = Json::<T>::from_request(request, state)
            .await
            .map_err(IntoResponse::into_response)?;
        Ok(Self(params))
    }
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Start {
    body: Option<String>,
    position: Option<Value>,
}
#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    body: Option<String>,
}
#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Resolution {
    resolved: Option<bool>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Edit {
    body: Option<String>,
    resolved: Option<bool>,
}

pub(super) async fn check_position(
    app: &App,
    ctx: &Context,
    p: &Parent,
    raw: &mut Value,
) -> WebResult<std::fs::File> {
    if !ctx.project.code_visible() {
        return Err(missing());
    }
    let fields = raw
        .as_object_mut()
        .ok_or_else(|| bad_request("Invalid diff position"))?;
    if fields.keys().any(|key| {
        !matches!(
            key.as_str(),
            "position_type"
                | "old_path"
                | "new_path"
                | "base_sha"
                | "start_sha"
                | "head_sha"
                | "old_line"
                | "new_line"
        )
    }) {
        return Err(bad_request(
            "Only file and single-line text positions are supported",
        ));
    }
    if fields.get("position_type").and_then(Value::as_str) == Some("file") {
        fields.remove("old_line");
        fields.remove("new_line");
    }
    if fields
        .values()
        .any(|value| value.is_array() || value.is_object())
    {
        return Err(bad_request("Invalid diff position"));
    }
    let pos = Position::deserialize(&*raw).map_err(|_| bad_request("Invalid diff position"))?;
    pos.validate()
        .map_err(|_| bad_request("Invalid diff position"))?;
    let repo = Repo::authorized(app, ctx.actor.clone(), ctx.project.id, ctx.permission)?;
    let lock = std::fs::File::open(&repo.path).map_err(internal)?;
    lock.try_lock()
        .map_err(|_| WebError(StatusCode::CONFLICT, "Repository is busy; retry"))?;
    let status = reviews::status(&app.db, &repo, p.id, &p.source_branch, &p.target_branch).await?;
    let stale = || {
        WebError(
            StatusCode::CONFLICT,
            "Review revisions changed or are unavailable",
        )
    };
    if status.state != "open" {
        return Err(bad_request(
            "New diff positions require an open merge request",
        ));
    }
    let matches = if let Some(snapshot) = reviews::versions::current(&app.db, p.id, &status).await?
    {
        snapshot.head_sha == pos.head_sha
            && snapshot.start_sha == pos.start_sha
            && snapshot.base_sha == pos.base_sha
    } else {
        let tips = status.revisions.ok_or_else(stale)?;
        tips.head == pos.head_sha
            && tips.base == pos.start_sha
            && review_changes::common_ancestor(&repo, &tips)
                .await?
                .as_deref()
                == Some(&pos.base_sha)
    };
    if !matches {
        return Err(stale());
    }
    let bytes = review_changes::file_patch(&repo, Some(&pos.base_sha), &pos.head_sha, true).await?;
    if !review_changes::contains_position(&bytes, &pos)? {
        return Err(bad_request(if pos.on_file() {
            "File is outside the reviewed diff"
        } else {
            "Line is outside the reviewed diff"
        }));
    }
    Ok(lock)
}
async fn insert(
    db: &mut PgConnection,
    review: Uuid,
    thread: &str,
    actor: &str,
    body: &str,
    position: Option<&Value>,
) -> WebResult<i64> {
    sqlx::query_scalar(
        "INSERT INTO review_comments(review_id,thread_id,author,body,position,original_position)
        VALUES($1,$2,$3,$4,$5,$5) RETURNING id",
    )
    .bind(review)
    .bind(thread)
    .bind(actor)
    .bind(body)
    .bind(position)
    .fetch_one(db)
    .await
    .map_err(internal)
}

pub(super) struct ReviewNote<'a> {
    pub(super) body: &'a str,
    pub(super) position: Option<&'a Value>,
    pub(super) discussion_id: Option<&'a str>,
    pub(super) new_thread: bool,
    pub(super) resolve: Option<bool>,
}

pub(super) async fn publish_review_note(
    app: &App,
    db: &mut PgConnection,
    ctx: &Context,
    review: &Parent,
    iid: i64,
    input: ReviewNote<'_>,
) -> WebResult<(String, Value)> {
    let ReviewNote {
        body,
        position,
        discussion_id,
        new_thread,
        resolve,
    } = input;
    let thread = if let Some(thread) = discussion_id {
        lock_thread(db, review.id, thread, true).await?;
        Some(thread.to_owned())
    } else if position.is_some() || new_thread {
        Some(
            sqlx::query_scalar("INSERT INTO review_threads(review_id) VALUES($1) RETURNING id")
                .bind(review.id)
                .fetch_one(&mut *db)
                .await
                .map_err(internal)?,
        )
    } else {
        None
    };
    let id = if let Some(thread) = &thread {
        let id = insert(db, review.id, thread, &ctx.actor, body, position).await?;
        if let Some(resolved) = resolve {
            set_resolved(db, ctx, review, thread, resolved).await?;
        }
        id
    } else {
        sqlx::query_scalar(
            "INSERT INTO review_comments(review_id,author,body) VALUES($1,$2,$3) RETURNING id",
        )
        .bind(review.id)
        .bind(&ctx.actor)
        .bind(body)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?
    };
    let row = sqlx::query_as::<_, Entry>(&format!("{SELECT} AND c.id=$2"))
        .bind(review.id)
        .bind(id)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
    notes::webhook::review(app, db, ctx.project.id, iid, id, None).await?;
    Ok((
        row.discussion_id,
        row.note.json(notes::REVIEW, ctx.project.api_id, iid),
    ))
}
pub(super) async fn edit_review_note(
    app: &App,
    db: &mut PgConnection,
    ctx: &Context,
    review: Uuid,
    iid: i64,
    note: i64,
    body: &str,
) -> WebResult<String> {
    let (author, discussion): (String, String) = sqlx::query_as(
        "SELECT c.author,d.discussion_id FROM review_comments c
         JOIN review_comment_details d ON d.id=c.id
         WHERE c.review_id=$1 AND c.id=$2 FOR UPDATE OF c",
    )
    .bind(review)
    .bind(note)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if !ctx.may_edit_note(&author) {
        return Err(issues::forbidden());
    }
    notes::REVIEW.validate(body)?;
    let changed = sqlx::query(
        "UPDATE review_comments SET body=$3,updated_at=now()
         WHERE review_id=$1 AND id=$2 AND body<>$3",
    )
    .bind(review)
    .bind(note)
    .bind(body)
    .execute(&mut *db)
    .await
    .map_err(internal)?
    .rows_affected()
        != 0;
    if changed {
        notes::webhook::review(app, db, ctx.project.id, iid, note, Some(&ctx.actor)).await?;
    }
    Ok(discussion)
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    DiscussionParams(mut input): DiscussionParams<Start>,
) -> WriteResult<Response> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let body = input
        .body
        .ok_or_else(|| parameter_error("body is missing"))?;
    let path = app.repos.join(format!("{}.git", ctx.project.id));
    let _policy = crate::discussion_policy::guard(&path, false).await?;
    issues::validate_text(&body, 4096, true)?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let p = parent(&mut conn, &ctx, iid).await?;
    drop(conn);
    let _lock = if let Some(pos) = &mut input.position {
        Some(check_position(&app, &ctx, &p, pos).await?)
    } else {
        None
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    let thread: String =
        sqlx::query_scalar("INSERT INTO review_threads(review_id) VALUES($1) RETURNING id")
            .bind(p.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let nid = insert(
        &mut tx,
        p.id,
        &thread,
        &ctx.actor,
        &body,
        input.position.as_ref(),
    )
    .await?;
    notes::webhook::review(&app, &mut tx, ctx.project.id, iid, nid, None).await?;
    let response = discussion(&mut tx, p.id, &thread, ctx.project.api_id, iid).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, response).into_response())
}
async fn lock_thread(
    db: &mut PgConnection,
    review: Uuid,
    thread: &str,
    promote: bool,
) -> WebResult<i64> {
    let (first, existing): (i64, Option<String>) = sqlx::query_as(&format!(
        "SELECT c.id,c.thread_id FROM review_comments c JOIN review_comment_details d ON d.id=c.id
        WHERE c.review_id=$1 AND d.discussion_id=$2
        ORDER BY {THREAD_NOTE_ORDER} LIMIT 1 FOR UPDATE OF c"
    ))
    .bind(review)
    .bind(thread)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if existing.is_none() {
        if !promote {
            return Err(bad_request("Individual note is not resolvable"));
        }
        sqlx::query("INSERT INTO review_threads(review_id,id) VALUES($1,$2)")
            .bind(review)
            .bind(thread)
            .execute(&mut *db)
            .await
            .map_err(internal)?;
        sqlx::query("UPDATE review_comments SET thread_id=$2 WHERE id=$1")
            .bind(first)
            .bind(thread)
            .execute(&mut *db)
            .await
            .map_err(internal)?;
    }
    Ok(first)
}
async fn note(
    db: &mut PgConnection,
    review: Uuid,
    thread: &str,
    id: i64,
) -> WebResult<notes::Note> {
    sqlx::query_as(&format!("{SELECT} AND c.discussion_id=$2 AND c.id=$3"))
        .bind(review)
        .bind(thread)
        .bind(id)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

pub(super) async fn publish_reply(
    app: &App,
    db: &mut PgConnection,
    ctx: &Context,
    review: Uuid,
    iid: i64,
    thread: &str,
    body: &str,
) -> WebResult<i64> {
    let first = lock_thread(db, review, thread, true).await?;
    // A reply inherits both positions of the first note, even after a later push.
    let id = sqlx::query_scalar(
        "INSERT INTO review_comments(review_id,thread_id,author,body,position,original_position)
         SELECT review_id,thread_id,$4,$5,position,original_position FROM review_comments
         WHERE review_id=$1 AND thread_id=$2 AND id=$3 RETURNING review_comments.id",
    )
    .bind(review)
    .bind(thread)
    .bind(first)
    .bind(&ctx.actor)
    .bind(body)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    notes::webhook::review(app, db, ctx.project.id, iid, id, None).await?;
    Ok(id)
}

async fn reply(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread)): Path<(String, i64, String)>,
    DiscussionParams(input): DiscussionParams<Reply>,
) -> WriteResult<(StatusCode, Json<Value>)> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let body = input
        .body
        .ok_or_else(|| parameter_error("body is missing"))?;
    let path = app.repos.join(format!("{}.git", ctx.project.id));
    let _policy = crate::discussion_policy::guard(&path, false).await?;
    issues::validate_text(&body, 4096, true)?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let review = parent(&mut conn, &ctx, iid).await?.id;
    drop(conn);
    let mut tx = editor(&app, &headers, &ctx.project, &ctx.actor, review).await?;
    let nid = publish_reply(&app, &mut tx, &ctx, review, iid, &thread, &body).await?;
    let value =
        note(&mut tx, review, &thread, nid)
            .await?
            .json(notes::REVIEW, ctx.project.api_id, iid);
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(value)))
}
pub(super) async fn set_resolved(
    db: &mut PgConnection,
    ctx: &Context,
    p: &Parent,
    thread: &str,
    resolved: bool,
) -> WebResult<()> {
    if ctx.permission < Permission::Write && ctx.actor != p.author {
        return Err(issues::forbidden());
    }
    lock_thread(db, p.id, thread, false).await?;
    sqlx::query("UPDATE review_threads SET resolved_at=CASE WHEN $3 THEN now() END,resolved_by=CASE WHEN $3 THEN $4 END
      WHERE review_id=$1 AND id=$2 AND (resolved_at IS NOT NULL)<>$3")
      .bind(p.id).bind(thread).bind(resolved).bind(&ctx.actor).execute(db).await.map_err(internal)?;
    Ok(())
}
async fn resolve(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread)): Path<(String, i64, String)>,
    DiscussionParams(input): DiscussionParams<Resolution>,
) -> WriteResult<Response> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let resolved = input
        .resolved
        .ok_or_else(|| parameter_error("resolved is missing"))?;
    let path = app.repos.join(format!("{}.git", ctx.project.id));
    let _policy = crate::discussion_policy::guard(&path, false).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let p = parent(&mut tx, &ctx, iid).await?;
    set_resolved(&mut tx, &ctx, &p, &thread, resolved).await?;
    let out = discussion(&mut tx, p.id, &thread, ctx.project.api_id, iid).await?;
    tx.commit().await.map_err(internal)?;
    Ok(out)
}
async fn list_notes(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread)): Path<(String, i64, String)>,
) -> WebResult<Response> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let review = parent(&mut tx, &ctx, iid).await?.id;
    let group = review_group(&mut tx, review, &thread, ctx.project.api_id, iid).await?;
    super::json::response(&group.notes)
}
async fn one_note(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread, nid)): Path<(String, i64, String, i64)>,
) -> WebResult<Json<Value>> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let review = parent(&mut conn, &ctx, iid).await?.id;
    Ok(Json(note(&mut conn, review, &thread, nid).await?.json(
        notes::REVIEW,
        ctx.project.api_id,
        iid,
    )))
}
async fn update_note(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread, nid)): Path<(String, i64, String, i64)>,
    Json(input): Json<Edit>,
) -> WebResult<Json<Value>> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let path = app.repos.join(format!("{}.git", ctx.project.id));
    let _policy = crate::discussion_policy::guard(&path, false).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let p = parent(&mut tx, &ctx, iid).await?;
    let prior = note(&mut tx, p.id, &thread, nid).await?;
    let changed = match (input.body, input.resolved) {
        (Some(body), None) => {
            if !ctx.may_edit_note(&prior.author) {
                return Err(issues::forbidden());
            }
            issues::validate_text(&body, 4096, true)?;
            sqlx::query(
                "UPDATE review_comments SET body=$2,updated_at=now() WHERE id=$1 AND body<>$2",
            )
            .bind(nid)
            .bind(body)
            .execute(&mut *tx)
            .await
            .map_err(internal)?
            .rows_affected()
                != 0
        }
        (None, Some(value)) => {
            set_resolved(&mut tx, &ctx, &p, &thread, value).await?;
            false
        }
        _ => return Err(bad_request("Supply body or resolved")),
    };
    if changed {
        notes::webhook::review(&app, &mut tx, ctx.project.id, iid, nid, Some(&ctx.actor)).await?;
    }
    let out = note(&mut tx, p.id, &thread, nid)
        .await?
        .json(notes::REVIEW, ctx.project.api_id, iid);
    tx.commit().await.map_err(internal)?;
    Ok(Json(out))
}
async fn delete_note(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, thread, nid)): Path<(String, i64, String, i64)>,
) -> WebResult<StatusCode> {
    let ctx = Context::load(&app, &headers, &id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let p = parent(&mut tx, &ctx, iid).await?;
    let prior = note(&mut tx, p.id, &thread, nid).await?;
    if !ctx.may_edit_note(&prior.author) {
        return Err(issues::forbidden());
    }
    sqlx::query("DELETE FROM review_comments WHERE id=$1")
        .bind(nid)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
