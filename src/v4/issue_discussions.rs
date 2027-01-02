use super::{
    Pagination,
    input::Input,
    issues::{self, Context, forbidden},
    notes::{ISSUE, ISSUE_ACTIVITY, ISSUE_DISCUSSION, Note, Thread},
};
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
    repository::LIST_LIMIT,
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/", get(list).post(create))
        .route("/{discussion}", get(one).put(resolve))
        .route("/{discussion}/notes", get(list_notes).post(reply))
        .route("/{discussion}/notes/{note}", super::notes::issue_reply())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Body {
    body: String,
}

#[derive(sqlx::FromRow)]
struct Entry {
    discussion_id: String,
    individual_note: bool,
    activity: Option<Value>,
    #[sqlx(flatten)]
    note: Note,
}

#[derive(Serialize)]
pub(super) struct Discussion {
    pub(super) id: String,
    individual_note: bool,
    pub(super) resolvable: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) resolved: Option<bool>,
    pub(super) notes: Vec<DiscussionNote>,
}

// GraphQL exposes the last editor. The REST note shape omits it.
#[derive(Serialize)]
#[serde(transparent)]
pub(super) struct DiscussionNote {
    pub(super) value: Value,
    #[serde(skip)]
    pub(super) editor: Option<Value>,
}

#[derive(Clone, Copy)]
pub(super) enum ReadScope {
    RestComments,
    Comments,
    Activity,
    All,
}

impl ReadScope {
    fn query(self) -> (Thread, &'static str, &'static str, &'static str) {
        let activity_key = "coalesce(n.discussion_id,n.id::text)";
        let individual = "NOT EXISTS (SELECT FROM issue_notes original WHERE original.id=n.id AND original.thread_id IS NOT NULL)";
        match self {
            Self::RestComments | Self::Comments => (
                ISSUE_DISCUSSION,
                "n.discussion_id",
                "n.thread_id IS NULL",
                "",
            ),
            Self::Activity => (ISSUE_ACTIVITY, activity_key, "true", " AND n.system"),
            Self::All => (ISSUE_ACTIVITY, activity_key, individual, ""),
        }
    }
}

async fn read_groups(
    db: &mut PgConnection,
    ctx: &Context,
    iid: i64,
    ids: &[String],
    from: &str,
    scope: ReadScope,
) -> WebResult<Vec<Discussion>> {
    let (thread, key, individual, filter) = scope.query();
    // Only the work item timeline needs activity metadata. Its rows have already
    // passed the issue visibility check in this same read snapshot.
    let activity = match scope {
        ReadScope::RestComments | ReadScope::Comments => "NULL::jsonb",
        ReadScope::All | ReadScope::Activity => {
            "(SELECT jsonb_build_object('old_title',e.old_title,'new_title',e.new_title,
                'mention',mr.id IS NOT NULL,
                'has_avatar',EXISTS(SELECT FROM account_avatars WHERE username=n.author),
                'writable',NOT pr.archived AND pr.deletion_marked_at IS NULL,
                'access',CASE m.role WHEN 'owner' THEN 'Owner' WHEN 'maintainer' THEN 'Maintainer'
                    WHEN 'writer' THEN 'Developer' WHEN 'reader' THEN 'Reporter'
                    WHEN 'planner' THEN 'Planner' WHEN 'guest' THEN 'Guest' END)
              FROM forge_projects pr
              LEFT JOIN issue_edit_events e ON e.id=n.id AND e.issue_id=n.issue_id
              LEFT JOIN issue_review_mentions mr ON mr.id=n.id AND mr.issue_id=n.issue_id
              LEFT JOIN project_membership m ON m.id=pr.id AND m.actor=n.author
              WHERE n.system AND pr.id=p.project_id AND (e.id IS NOT NULL OR mr.id IS NOT NULL))"
        }
    };
    let query = format!(
        "SELECT {key} AS discussion_id, {individual} AS individual_note, {activity} AS activity, {} {}{filter}
         AND {key}=ANY($3)
         ORDER BY array_position($3,{key}), n.created_at, n.id",
        thread.columns(),
        from,
    );
    let mut rows = sqlx::query_as::<_, Entry>(&query)
        .bind(ctx.project.id)
        .bind(iid)
        .bind(ids)
        .fetch(db);
    let mut groups: Vec<Discussion> = Vec::new();
    let mut used = 0;
    while let Some(row) = rows.try_next().await.map_err(internal)? {
        let mut note = row.note.json(ISSUE, ctx.project.api_id, iid);
        if let Some(activity) = row.activity {
            note["activity"] = activity;
        }
        used += serde_json::to_vec(&note).map_err(internal)?.len();
        if used > LIST_LIMIT as usize {
            return Err(super::json::limit());
        }
        let note = DiscussionNote {
            value: note,
            editor: row.note.editor,
        };
        if let Some(group) = groups
            .last_mut()
            .filter(|group| group.id == row.discussion_id)
        {
            if let Some(resolved) = &mut group.resolved {
                *resolved &= note.value["resolved"] == true;
            }
            group.notes.push(note);
        } else {
            groups.push(Discussion {
                id: row.discussion_id,
                individual_note: row.individual_note,
                resolvable: !row.individual_note,
                resolved: note.value["resolved"].as_bool(),
                notes: vec![note],
            });
        }
    }
    Ok(groups)
}

async fn reader(app: &App, headers: &HeaderMap, project: &str) -> WebResult<Context> {
    let actor = identify_v4(&app.db, headers).await?;
    Context::issue_reader_for(app, actor, project).await
}

async fn get_group(
    db: &mut PgConnection,
    ctx: &Context,
    iid: i64,
    discussion: String,
    show_internal: bool,
) -> WebResult<Discussion> {
    read_groups(
        db,
        ctx,
        iid,
        &[discussion],
        &ISSUE_DISCUSSION.from(show_internal),
        ReadScope::Comments,
    )
    .await?
    .pop()
    .ok_or_else(missing)
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((project, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let ctx = reader(&app, &headers, &project).await?;
    let page = pagination.validate()?;
    let (groups, total) = read_page(
        &app,
        &ctx,
        iid,
        i64::from(page.size),
        page.offset() as i64,
        false,
        ReadScope::RestComments,
    )
    .await?;
    page.response(&app.origin, &uri, groups, total)
}

pub(super) async fn read_page(
    app: &App,
    ctx: &Context,
    iid: i64,
    size: i64,
    offset: i64,
    descending: bool,
    scope: ReadScope,
) -> WebResult<(Vec<Discussion>, u64)> {
    let mut tx = issues::snapshot(&app.db).await?;
    let show_internal = ISSUE_DISCUSSION.visibility(&mut tx, ctx, iid).await?;
    let (thread, key, _, filter) = scope.query();
    // An issue reader need not have repository or merge request access.
    // Pick one source for counts, cursors and notes in the same snapshot.
    let show_reviews = if matches!(scope, ReadScope::RestComments | ReadScope::Comments) {
        false
    } else {
        let readable: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM forge_readable_projects($1)
             WHERE id=$2 AND forge_repository_code_readable(id,$1))",
        )
        .bind(&ctx.actor)
        .bind(ctx.project.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        if !readable {
            false
        } else if ctx.actor.is_empty() {
            super::merge_request_access::anonymous_public_access(&mut tx, ctx.project.id).await?
        } else {
            super::merge_request_access::existing_access(&mut tx, ctx.project.id, &ctx.actor)
                .await?
        }
    };
    let from = thread.discussion_source(show_internal, show_reviews);
    let (total, imported): (i64, bool) = sqlx::query_as(&format!(
        "SELECT count(DISTINCT {key}), {} {from}{filter}",
        if matches!(scope, ReadScope::RestComments) {
            super::notes::IMPORTED_ISSUE
        } else {
            "false"
        }
    ))
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let direction = if descending { "DESC" } else { "ASC" };
    // A page can cut across a set of comments and state changes with the same
    // timestamp. Keep the whole boundary group until we compare the source IDs.
    // Restrict receipt lookups to the visible notes in this prefix.
    let use_receipts = imported || matches!(scope, ReadScope::All);
    let (columns, window, source_note) = if use_receipts {
        (
            if imported {
                ", min(n.issue_id) AS issue_id, array_agg(n.id) AS note_ids"
            } else {
                ", min(n.issue_id) AS issue_id, array_agg(n.id) FILTER (WHERE NOT n.system) AS note_ids"
            },
            format!("ORDER BY started {direction} FETCH FIRST ($5) ROWS WITH TIES"),
            "ELSE (SELECT min(source_note) FROM (
                SELECT min(r.source_note) AS source_note FROM gitlab_issue_note_imports r
                JOIN gitlab_issue_imports i USING (target_project,source_project,source_issue)
                WHERE r.target_project=$1 AND r.note_id=ANY(roots.note_ids) AND i.issue_id=roots.issue_id
                GROUP BY r.note_id HAVING count(*)=1 AND min(r.source_note)>0
            ) receipts)",
        )
    } else {
        ("", String::new(), "")
    };
    // State events have negative synthetic IDs. Keep the local keys as
    // deterministic fallbacks for equal, missing or ambiguous source IDs.
    let sql = format!(
        "SELECT discussion FROM (
             SELECT {key} AS discussion, min(n.created_at) AS started, min(n.id) AS root_id{columns}
             {from}{filter} GROUP BY {key}
             {window}
         ) roots
         ORDER BY started {direction},
             CASE WHEN root_id < 0 THEN
                 (SELECT e.gitlab_source_id FROM issue_state_events e WHERE e.id = -root_id)
             {source_note} END {direction},
             (root_id >= 0) {direction}, abs(root_id) {direction} LIMIT $3 OFFSET $4"
    );
    let mut page = sqlx::query_scalar(&sql)
        .bind(ctx.project.id)
        .bind(iid)
        .bind(size)
        .bind(offset);
    if use_receipts {
        page = page.bind(offset.saturating_add(size));
    }
    let ids: Vec<String> = page.fetch_all(&mut *tx).await.map_err(internal)?;
    let groups = read_groups(&mut tx, ctx, iid, &ids, &from, scope).await?;
    tx.commit().await.map_err(internal)?;
    Ok((groups, total as u64))
}

async fn read(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    iid: i64,
    discussion: String,
) -> WebResult<Discussion> {
    let ctx = reader(app, headers, project).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let show_internal = ISSUE_DISCUSSION.visibility(&mut tx, &ctx, iid).await?;
    get_group(&mut tx, &ctx, iid, discussion, show_internal).await
}

async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid, discussion)): Path<(String, i64, String)>,
) -> WebResult<Response> {
    super::json::response(&read(&app, &headers, &project, iid, discussion).await?)
}

#[derive(Deserialize)]
struct Resolution {
    resolved: bool,
}

async fn resolve(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid, discussion)): Path<(String, i64, String)>,
    Input(input): Input<Resolution>,
) -> WebResult<Response> {
    let (ctx, mut tx, show_internal) = ISSUE.writer(&app, &headers, &project, iid, true).await?;
    let (issue, individual, author, creator): (i64, bool, String, String) =
        sqlx::query_as(&format!(
            "SELECT p.id, n.thread_id IS NULL, n.author, p.author {}
             AND n.discussion_id=$3 ORDER BY n.created_at,n.id LIMIT 1",
            ISSUE_DISCUSSION.from(show_internal)
        ))
        .bind(ctx.project.id)
        .bind(iid)
        .bind(&discussion)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if individual {
        return Err(super::bad_request("Individual note is not resolvable"));
    }
    if ctx.permission < crate::access::Permission::Write
        && ctx.actor != author
        && ctx.actor != creator
    {
        return Err(forbidden());
    }
    sqlx::query(
        "UPDATE issue_notes SET resolved_at=CASE WHEN $3 THEN now() END,
            resolved_by=CASE WHEN $3 THEN $4 END
         WHERE issue_id=$1 AND thread_id=$2 AND (resolved_at IS NOT NULL)<>$3
           AND ($5 OR NOT internal)",
    )
    .bind(issue)
    .bind(&discussion)
    .bind(input.resolved)
    .bind(&ctx.actor)
    .bind(show_internal)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let group = get_group(&mut tx, &ctx, iid, discussion, show_internal).await?;
    let response = super::json::response(&group)?;
    tx.commit().await.map_err(internal)?;
    Ok(response)
}

async fn list_notes(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid, discussion)): Path<(String, i64, String)>,
) -> WebResult<Response> {
    super::json::response(&read(&app, &headers, &project, iid, discussion).await?.notes)
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid)): Path<(String, i64)>,
    Input(input): Input<Body>,
) -> WebResult<Response> {
    let (_, _, group) = write(
        &app,
        &headers,
        &project,
        iid,
        WriteNote {
            body: &input.body,
            destination: NoteDestination::Thread,
            internal: false,
        },
    )
    .await?;
    let response = super::json::response(&group)?;
    Ok((StatusCode::CREATED, response).into_response())
}

async fn reply(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid, discussion)): Path<(String, i64, String)>,
    Input(input): Input<Body>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (ctx, mut tx, show_internal) = ISSUE.writer(&app, &headers, &project, iid, true).await?;
    ISSUE.validate(&input.body)?;
    let id = insert_reply(&mut tx, &ctx, iid, &discussion, &input.body, show_internal).await?;
    let note = ISSUE
        .lookup(&mut tx, ctx.project.id, iid, id, show_internal)
        .await?;
    super::notes::webhook::issue(&app, &mut tx, ctx.project.id, id, None).await?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        Json(note.json(ISSUE, ctx.project.api_id, iid)),
    ))
}

pub(super) enum NoteDestination<'a> {
    Individual,
    Thread,
    Reply(&'a str),
}

pub(super) struct WriteNote<'a> {
    pub(super) body: &'a str,
    pub(super) destination: NoteDestination<'a>,
    pub(super) internal: bool,
}

pub(super) async fn write(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    iid: i64,
    input: WriteNote<'_>,
) -> WebResult<(Context, i64, Discussion)> {
    let (ctx, mut tx, show_internal) = ISSUE.writer(app, headers, project, iid, true).await?;
    let id = insert_locked(app, &mut tx, &ctx, iid, input, show_internal).await?;
    let discussion: String =
        sqlx::query_scalar("SELECT discussion_id FROM issue_discussion_notes WHERE id=$1")
            .bind(id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let group = get_group(&mut tx, &ctx, iid, discussion, show_internal).await?;
    tx.commit().await.map_err(internal)?;
    Ok((ctx, id, group))
}

// The caller has locked the issue and checked its visibility and discussion permissions.
pub(super) async fn insert_locked(
    app: &App,
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    ctx: &Context,
    iid: i64,
    input: WriteNote<'_>,
    show_internal: bool,
) -> WebResult<i64> {
    ISSUE.validate(input.body)?;
    if input.internal && !show_internal {
        return Err(forbidden());
    }
    let id = match input.destination {
        NoteDestination::Reply(discussion) => {
            insert_reply(tx, ctx, iid, discussion, input.body, show_internal).await?
        }
        destination => sqlx::query_scalar(
            "INSERT INTO issue_notes(issue_id,author,body,thread_id,internal)
             SELECT id,$3,$4,CASE WHEN $5 THEN forge_discussion_id() END,$6
             FROM forge_issues WHERE project_id=$1 AND iid=$2 RETURNING id",
        )
        .bind(ctx.project.id)
        .bind(iid)
        .bind(&ctx.actor)
        .bind(input.body)
        .bind(matches!(destination, NoteDestination::Thread))
        .bind(input.internal)
        .fetch_one(&mut **tx)
        .await
        .map_err(internal)?,
    };
    super::notes::webhook::issue(app, tx, ctx.project.id, id, None).await?;
    Ok(id)
}

async fn insert_reply(
    db: &mut PgConnection,
    ctx: &Context,
    iid: i64,
    discussion: &str,
    body: &str,
    show_internal: bool,
) -> WebResult<i64> {
    let scope = ISSUE_DISCUSSION.from(show_internal);
    let (root, individual, internal_note): (i64, bool, bool) = sqlx::query_as(&format!(
        "SELECT n.id, n.thread_id IS NULL, n.internal {scope} AND n.discussion_id=$3
         ORDER BY n.created_at, n.id LIMIT 1"
    ))
    .bind(ctx.project.id)
    .bind(iid)
    .bind(discussion)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if individual {
        sqlx::query("UPDATE issue_notes SET thread_id=$2 WHERE id=$1")
            .bind(root)
            .bind(discussion)
            .execute(&mut *db)
            .await
            .map_err(internal)?;
    }
    sqlx::query_scalar(
        "INSERT INTO issue_notes(issue_id,author,body,thread_id,internal)
         SELECT issue_id,$2,$3,$4,$5 FROM issue_notes WHERE id=$1 RETURNING id",
    )
    .bind(root)
    .bind(&ctx.actor)
    .bind(body)
    .bind(discussion)
    .bind(internal_note)
    .fetch_one(db)
    .await
    .map_err(internal)
}
