use super::{
    Pagination, bad_request,
    issues::{Context, direction, forbidden, item_missing, snapshot, user, validate_text},
    parameter_error, project_error,
};
use crate::{
    App,
    access::{WebResult, authenticated_v4, identify_v4, internal, lock_token, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use uuid::Uuid;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Thread {
    Issue,
    Discussion,
    Activity,
    Review,
}
pub(super) use Thread::{
    Activity as ISSUE_ACTIVITY, Discussion as ISSUE_DISCUSSION, Issue as ISSUE, Review as REVIEW,
};

pub(crate) mod webhook;

pub(super) const IMPORTED_ISSUE: &str =
    "EXISTS (SELECT FROM gitlab_issue_imports r JOIN forge_issues i ON i.id=r.issue_id
             WHERE r.target_project=$1 AND i.project_id=$1 AND i.iid=$2)";

pub(super) fn routes(thread: Thread) -> Router<App> {
    Router::new()
        .route("/", get(list).post(create))
        .route("/{note}", get(one).put(edit).delete(remove))
        .layer(Extension(thread))
}

pub(super) fn issue_reply() -> axum::routing::MethodRouter<App> {
    get(one).put(edit).delete(remove).layer(Extension(ISSUE))
}

pub(super) fn issue_activity() -> axum::routing::MethodRouter<App> {
    get(list).layer(Extension(ISSUE_ACTIVITY))
}

impl Thread {
    fn is_issue(self) -> bool {
        self != REVIEW
    }

    fn table(self) -> &'static str {
        match self {
            ISSUE => "issue_notes",
            ISSUE_DISCUSSION => "issue_discussion_notes",
            ISSUE_ACTIVITY => "issue_activity",
            REVIEW => "review_comments",
        }
    }

    fn parent(self) -> &'static str {
        if self.is_issue() {
            "forge_issues"
        } else {
            "reviews"
        }
    }

    fn foreign_key(self) -> &'static str {
        if self.is_issue() {
            "issue_id"
        } else {
            "review_id"
        }
    }

    async fn reader(self, app: &App, headers: &HeaderMap, id: &str) -> WebResult<Context> {
        if self == ISSUE_ACTIVITY {
            let actor = super::viewer(app, headers).await?;
            Context::issue_reader_for(app, actor, id).await
        } else if self.is_issue() {
            let actor = identify_v4(&app.db, headers).await.map_err(project_error)?;
            Context::issue_reader_for(app, actor, id).await
        } else {
            let actor = identify_v4(&app.db, headers).await.map_err(project_error)?;
            Context::reader_for(app, actor, id).await
        }
    }

    pub(super) async fn visibility(
        self,
        db: &mut PgConnection,
        ctx: &Context,
        iid: i64,
    ) -> WebResult<bool> {
        if !self.is_issue() {
            return Ok(false);
        }
        ctx.readable_issue_id(db, iid).await?;
        sqlx::query_scalar("SELECT forge_can_read_internal_issue_notes($1,$2)")
            .bind(&ctx.actor)
            .bind(ctx.project.id)
            .fetch_one(db)
            .await
            .map_err(internal)
    }

    pub(super) async fn writer(
        self,
        app: &App,
        headers: &HeaderMap,
        id: &str,
        iid: i64,
        creating: bool,
    ) -> WebResult<(Context, Transaction<'static, Postgres>, bool)> {
        if !self.is_issue() {
            let ctx = Context::load(app, headers, id).await?;
            return Ok((ctx, app.db.begin().await.map_err(internal)?, false));
        }
        let (actor, token) = authenticated_v4(&app.db, headers)
            .await
            .map_err(project_error)?;
        let ctx = Context::issue_reader_for(app, actor, id).await?;
        let mut tx = app.db.begin().await.map_err(internal)?;
        super::groups::lock_shared(&mut tx).await?;
        super::lifecycle::writable(&mut tx, ctx.project.id).await?;
        sqlx::query("SELECT FROM forge_projects WHERE id=$1 AND ready FOR SHARE")
            .bind(ctx.project.id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        // A public nonmember and a Reporter both resolve to "reader". Recheck actual
        // access under the membership lock before applying note quick actions.
        sqlx::query(
            "SELECT FROM forge_visible_projects($1) WHERE id=$2 AND role=$3
             AND greatest(direct_level,group_level) IS NOT DISTINCT FROM $4",
        )
        .bind(&ctx.actor)
        .bind(ctx.project.id)
        .bind(&ctx.project.role)
        .bind(ctx.project.direct_level.max(ctx.project.group_level))
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        let locked: bool = sqlx::query_scalar("SELECT discussion_locked IS TRUE FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE")
            .bind(ctx.project.id)
            .bind(iid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(item_missing)?;
        lock_token(&mut tx, &ctx.actor, &token).await?;
        let show_internal = self.visibility(&mut tx, &ctx, iid).await?;
        if creating
            && locked
            && !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM project_membership WHERE id=$1 AND actor=$2)",
            )
            .bind(ctx.project.id)
            .bind(&ctx.actor)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?
        {
            return Err(forbidden());
        }
        Ok((ctx, tx, show_internal))
    }

    fn visibility_filter(self, show_internal: bool) -> &'static str {
        if self.is_issue() && !show_internal {
            " AND NOT n.internal"
        } else {
            ""
        }
    }

    // Identifiers come exclusively from the static route definitions above.
    pub(super) fn from(self, show_internal: bool) -> String {
        self.discussion_source(show_internal, false)
    }

    pub(super) fn discussion_source(self, show_internal: bool, show_reviews: bool) -> String {
        let source = if self == ISSUE_ACTIVITY && show_reviews {
            "issue_activity_with_reviews"
        } else {
            self.table()
        };
        format!(
            "FROM {} n JOIN {} p ON p.id=n.{} JOIN accounts a ON a.username=n.author WHERE p.project_id=$1 AND p.iid=$2{}",
            source,
            self.parent(),
            self.foreign_key(),
            self.visibility_filter(show_internal)
        )
    }
    pub(super) fn columns(self) -> String {
        let extra = match self {
            REVIEW => {
                "(SELECT c.attributes FROM review_comment_details c WHERE c.id=n.id)"
            }
            ISSUE_ACTIVITY => {
                "jsonb_build_object('system',n.system,'internal',n.internal,'confidential',n.internal,
                    'discussion_id',n.discussion_id,'discussion_root_id',n.discussion_root_id)"
            }
            _ => "jsonb_build_object('internal',n.internal,'confidential',n.internal)",
        };
        let extra = if self.is_issue() {
            format!(
                "{extra} || coalesce((SELECT r.attributes FROM issue_note_resolution r WHERE r.id=n.id), jsonb_build_object('type',NULL,'resolvable',false))"
            )
        } else {
            extra.to_owned()
        };
        // Discussion and timeline views share the comment ID sequence. Read
        // edited comments in the same visibility snapshot as their authors.
        let editor = if self.is_issue() {
            "CASE WHEN n.updated_at<>n.created_at THEN
                (SELECT jsonb_build_object('id',a.api_id,'username',a.username,
                    'name',coalesce(a.display_name,a.username))
                 FROM issue_notes c JOIN accounts a ON a.api_id=c.last_edited_by_id
                 WHERE c.issue_id=n.issue_id AND c.id=n.id) END"
        } else {
            "NULL::jsonb"
        };
        format!(
            "{editor} AS editor,{extra} AS attributes,n.id,n.body,n.author,n.created_at,n.updated_at,a.api_id AS author_id,a.display_name AS author_name,p.{} AS parent_id",
            if self.is_issue() { "id" } else { "api_id" }
        )
    }

    fn select(self, show_internal: bool) -> String {
        // A reply can be local even when its parent was imported. Limit each
        // lookup to a single receipt so PostgreSQL need not hash the project's
        // entire import history to render one page of notes.
        let receipt = match self {
            ISSUE => {
                "coalesce((SELECT true FROM gitlab_issue_note_imports
                           WHERE target_project=$1 AND note_id=n.id LIMIT 1),false)"
            }
            REVIEW => {
                "coalesce((SELECT true FROM gitlab_review_note_imports
                           WHERE target_project=$1 AND comment_id=n.id LIMIT 1),false)"
            }
            ISSUE_DISCUSSION | ISSUE_ACTIVITY => "NULL::boolean",
        };
        format!(
            "SELECT {receipt} AS has_import_receipt, {} {}",
            self.columns(),
            self.from(show_internal)
        )
    }

    pub(super) fn validate(self, body: &str) -> WebResult<()> {
        validate_text(body, if self.is_issue() { 16384 } else { 4096 }, true)
    }

    pub(super) async fn lookup(
        self,
        db: &mut PgConnection,
        project: Uuid,
        iid: i64,
        note: i64,
        show_internal: bool,
    ) -> WebResult<Note> {
        sqlx::query_as(&format!("{} AND n.id=$3", self.select(show_internal)))
            .bind(project)
            .bind(iid)
            .bind(note)
            .fetch_optional(db)
            .await
            .map_err(internal)?
            .ok_or_else(item_missing)
    }
}

#[derive(sqlx::FromRow)]
pub(super) struct Note {
    attributes: Value,
    #[sqlx(default)]
    has_import_receipt: Option<bool>,
    #[sqlx(default)]
    pub(super) editor: Option<Value>,
    id: i64,
    body: String,
    pub(super) author: String,
    author_id: i64,
    #[sqlx(default)]
    author_name: Option<String>,
    parent_id: i64,
    created_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
}
impl Note {
    pub(super) fn json(&self, thread: Thread, project: i64, iid: i64) -> Value {
        self.with_author(thread, project, iid, user(self.author_id, &self.author))
    }
    fn rest(&self, app: &App, thread: Thread, project: i64, iid: i64) -> Value {
        let mut note = self.with_author(
            thread,
            project,
            iid,
            super::profiles::basic(app, self.author_id, &self.author),
        );
        // Import receipts don't retain the note's original CE import source.
        if self.has_import_receipt == Some(false) {
            note["imported"] = json!(false);
            note["imported_from"] = json!("none");
        }
        note
    }
    fn collection_item(&self, app: &App, thread: Thread, project: i64, iid: i64) -> Value {
        let mut note = self.rest(app, thread, project, iid);
        if matches!(thread, ISSUE | REVIEW) && note["type"].is_null() && note["internal"] == false {
            note["commands_changes"] = json!({});
        }
        note
    }
    fn with_author(&self, thread: Thread, project: i64, iid: i64, mut author: Value) -> Value {
        if let Some(name) = &self.author_name {
            author["name"] = json!(name);
        }
        let mut body = json!({"id":self.id,"body":self.body,"author":author,
               "created_at":self.created_at,"updated_at":self.updated_at,"system":false,"internal":false,"confidential":false,"type":null,
               "project_id":project,"noteable_id":self.parent_id,"noteable_iid":iid,"noteable_type":if thread.is_issue() { "Issue" } else { "MergeRequest" }});
        body.as_object_mut()
            .unwrap()
            .extend(self.attributes.as_object().cloned().unwrap_or_default());
        body
    }
}
#[derive(Deserialize)]
struct Options {
    #[serde(flatten)]
    pagination: Pagination,
    order_by: Option<String>,
    sort: Option<String>,
}
#[derive(Deserialize)]
struct NoteInput {
    #[serde(default, deserialize_with = "super::present")]
    body: Option<Option<String>>,
    #[serde(default, alias = "confidential")]
    internal: Option<bool>,
}

impl NoteInput {
    fn creation_body(&self) -> super::input::WriteResult<&str> {
        let body = self
            .body
            .as_ref()
            .ok_or_else(|| parameter_error("body is missing"))?;
        let body = body.as_deref().unwrap_or_default();
        if body.trim().is_empty() {
            return Err(
                bad_request(r#"400 Bad request - Note {:note=>["can't be blank"]}"#).into(),
            );
        }
        Ok(body)
    }
}

async fn list(
    State(app): State<App>,
    Extension(thread): Extension<Thread>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(q): Query<Options>,
) -> WebResult<Response> {
    let ctx = thread.reader(&app, &headers, &id).await?;
    let page = q.pagination.validate()?;
    let dir = direction(q.sort.as_deref())?;
    let order = match q.order_by.as_deref().unwrap_or("created_at") {
        "created_at" => "created_at",
        "updated_at" => "updated_at",
        _ => return Err(bad_request("Unsupported note order")),
    };
    let nulls = if dir == "ASC" { "FIRST" } else { "LAST" };
    let mut tx = snapshot(&app.db).await?;
    let show_internal = thread.visibility(&mut tx, &ctx, iid).await?;
    let (count, imported): (i64, bool) = sqlx::query_as(&format!(
        "SELECT count(n.id), {} FROM {} p LEFT JOIN {} n ON n.{}=p.id{}
         WHERE p.project_id=$1 AND p.iid=$2 GROUP BY p.id",
        if thread == ISSUE {
            IMPORTED_ISSUE
        } else {
            "false"
        },
        thread.parent(),
        thread.table(),
        thread.foreign_key(),
        thread.visibility_filter(show_internal)
    ))
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    // Keep source and local IDs in separate ranges. Local comments follow
    // imported comments in ascending order and precede them in descending order.
    let mut keys = format!("n.{order} {dir} NULLS {nulls}");
    if imported {
        let source_nulls = if dir == "ASC" { "LAST" } else { "FIRST" };
        let source = format!(
            "(SELECT min(r.source_note) FROM gitlab_issue_note_imports r
              JOIN gitlab_issue_imports i USING (target_project,source_project,source_issue)
              WHERE r.target_project=$1 AND r.note_id=n.id AND i.issue_id=n.issue_id
              HAVING count(*)=1 AND min(r.source_note)>0) {dir} NULLS {source_nulls}"
        );
        // CE's notes endpoint uses ID for creation order, even for backdated notes.
        keys = if order == "created_at" {
            source
        } else {
            format!("{keys}, {source}")
        };
    }
    let notes: Vec<Note> = sqlx::query_as(&format!(
        "{} ORDER BY {keys}, n.id {dir} LIMIT $3 OFFSET $4",
        thread.select(show_internal)
    ))
    .bind(ctx.project.id)
    .bind(iid)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let items = notes
        .iter()
        .map(|n| n.collection_item(&app, thread, ctx.project.api_id, iid))
        .collect();
    page.response(&app.origin, &uri, items, count as u64)
}
#[derive(Deserialize)]
pub(super) struct NotePath {
    id: String,
    iid: i64,
    note: i64,
    discussion: Option<String>,
}

impl NotePath {
    pub(super) fn direct(id: String, iid: i64, note: i64) -> Self {
        Self {
            id,
            iid,
            note,
            discussion: None,
        }
    }

    // Writes hold the parent issue lock and reads use the same snapshot as the note.
    async fn lookup(
        &self,
        db: &mut PgConnection,
        ctx: &Context,
        thread: Thread,
        show_internal: bool,
    ) -> WebResult<Note> {
        let note = thread
            .lookup(db, ctx.project.id, self.iid, self.note, show_internal)
            .await?;
        if let Some(discussion) = &self.discussion {
            sqlx::query("SELECT FROM issue_discussion_notes WHERE id=$1 AND discussion_id=$2")
                .bind(self.note)
                .bind(discussion)
                .fetch_optional(db)
                .await
                .map_err(internal)?
                .ok_or_else(item_missing)?;
        }
        Ok(note)
    }
}

async fn one(
    State(app): State<App>,
    Extension(thread): Extension<Thread>,
    headers: HeaderMap,
    Path(path): Path<NotePath>,
) -> WebResult<Json<Value>> {
    let ctx = thread.reader(&app, &headers, &path.id).await?;
    let mut tx = snapshot(&app.db).await?;
    let show_internal = thread.visibility(&mut tx, &ctx, path.iid).await?;
    Ok(Json(
        path.lookup(&mut tx, &ctx, thread, show_internal)
            .await?
            .rest(&app, thread, ctx.project.api_id, path.iid),
    ))
}
async fn create(
    State(app): State<App>,
    Extension(thread): Extension<Thread>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    super::input::Input(input): super::input::Input<NoteInput>,
) -> super::input::WriteResult<(StatusCode, Json<Value>)> {
    let (ctx, mut tx, show_internal) = thread.writer(&app, &headers, &id, iid, true).await?;
    let internal_note = input.internal.unwrap_or(false);
    if internal_note && !thread.is_issue() {
        return Err(bad_request("Internal notes are unsupported").into());
    }
    if internal_note && !show_internal {
        return Err(forbidden().into());
    }
    let body = input.creation_body()?;
    thread.validate(body)?;
    let commands;
    let (body, has_commands) = if thread.is_issue() {
        commands = super::issues::resources::Commands::extract(body);
        let summary = commands.apply(&mut tx, &ctx, iid, false).await?;
        if commands.body.is_empty() && !summary.is_empty() {
            tx.commit().await.map_err(internal)?;
            return Ok((
                StatusCode::ACCEPTED,
                Json(json!({"commands_changes": {}, "summary": summary})),
            ));
        }
        (commands.body.as_ref(), !summary.is_empty())
    } else {
        (body, false)
    };
    let statement = if thread.is_issue() {
        "INSERT INTO issue_notes(issue_id,author,body,internal)
         SELECT p.id,$3,$4,$5 FROM forge_issues p WHERE p.project_id=$1 AND p.iid=$2 RETURNING id"
    } else {
        "INSERT INTO review_comments(review_id,author,body)
         SELECT p.id,$3,$4 FROM reviews p WHERE p.project_id=$1 AND p.iid=$2 RETURNING id"
    };
    let mut insert = sqlx::query_scalar(statement)
        .bind(ctx.project.id)
        .bind(iid)
        .bind(&ctx.actor)
        .bind(body);
    if thread.is_issue() {
        insert = insert.bind(internal_note);
    }
    let nid = insert
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let note = thread
        .lookup(&mut tx, ctx.project.id, iid, nid, show_internal)
        .await?;
    if thread.is_issue() {
        webhook::issue(&app, &mut tx, ctx.project.id, nid, None).await?;
    } else {
        webhook::review(&app, &mut tx, ctx.project.id, iid, nid, None).await?;
    }
    tx.commit().await.map_err(internal)?;
    let response = if has_commands {
        note.rest(&app, thread, ctx.project.api_id, iid)
    } else {
        note.collection_item(&app, thread, ctx.project.api_id, iid)
    };
    Ok((StatusCode::CREATED, Json(response)))
}
async fn edit(
    State(app): State<App>,
    Extension(thread): Extension<Thread>,
    headers: HeaderMap,
    Path(path): Path<NotePath>,
    super::input::Input(input): super::input::Input<NoteInput>,
) -> super::input::WriteResult<Json<Value>> {
    let body = input
        .body
        .as_ref()
        .map(|value| value.as_deref().unwrap_or_default());
    if body.is_some_and(|text| text.trim().is_empty()) {
        return Err(parameter_error("body is empty").into());
    }
    let (ctx, note) = update(&app, &headers, thread, &path, body, input.internal).await?;
    Ok(Json(note.rest(&app, thread, ctx.project.api_id, path.iid)))
}

pub(super) async fn update(
    app: &App,
    headers: &HeaderMap,
    thread: Thread,
    path: &NotePath,
    body: Option<&str>,
    internal_note: Option<bool>,
) -> WebResult<(Context, Note)> {
    let (iid, nid) = (path.iid, path.note);
    let (ctx, mut tx, show_internal) = thread.writer(app, headers, &path.id, iid, false).await?;
    if internal_note == Some(true) && !thread.is_issue() {
        return Err(bad_request("Internal notes are unsupported"));
    }
    let note = path.lookup(&mut tx, &ctx, thread, show_internal).await?;
    if !ctx.may_edit_note(&note.author) {
        return Err(forbidden());
    }
    if internal_note
        .is_some_and(|value| value != note.attributes["internal"].as_bool().unwrap_or(false))
    {
        return Err(bad_request("Note confidentiality cannot change"));
    }
    let Some(body) = body else {
        tx.commit().await.map_err(internal)?;
        return Ok((ctx, note));
    };
    thread.validate(body)?;
    let query = if thread.is_issue() {
        sqlx::query(
            "UPDATE issue_notes SET body=$2,updated_at=now(),
                last_edited_by_id=(SELECT api_id FROM accounts WHERE username=$3)
             WHERE id=$1 AND body<>$2",
        )
        .bind(nid)
        .bind(body)
        .bind(&ctx.actor)
    } else {
        sqlx::query("UPDATE review_comments SET body=$2,updated_at=now() WHERE id=$1 AND body<>$2")
            .bind(nid)
            .bind(body)
    };
    let changed = query
        .execute(&mut *tx)
        .await
        .map_err(internal)?
        .rows_affected()
        != 0;
    let note = path.lookup(&mut tx, &ctx, thread, show_internal).await?;
    if changed {
        let editor = Some(ctx.actor.as_str());
        if thread.is_issue() {
            webhook::issue(app, &mut tx, ctx.project.id, nid, editor).await?;
        } else {
            webhook::review(app, &mut tx, ctx.project.id, iid, nid, editor).await?;
        }
    }
    tx.commit().await.map_err(internal)?;
    Ok((ctx, note))
}
async fn remove(
    State(app): State<App>,
    Extension(thread): Extension<Thread>,
    headers: HeaderMap,
    Path(path): Path<NotePath>,
) -> WebResult<StatusCode> {
    delete(&app, &headers, thread, &path).await?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn delete(
    app: &App,
    headers: &HeaderMap,
    thread: Thread,
    path: &NotePath,
) -> WebResult<()> {
    let (iid, nid) = (path.iid, path.note);
    let (ctx, mut tx, show_internal) = thread.writer(app, headers, &path.id, iid, false).await?;
    let note = path.lookup(&mut tx, &ctx, thread, show_internal).await?;
    if !ctx.may_edit_note(&note.author) {
        return Err(forbidden());
    }
    let statement = match thread {
        ISSUE => "DELETE FROM issue_notes WHERE id=$1",
        REVIEW => "DELETE FROM review_comments WHERE id=$1",
        ISSUE_DISCUSSION | ISSUE_ACTIVITY => return Err(forbidden()),
    };
    sqlx::query(statement)
        .bind(nid)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)
}
