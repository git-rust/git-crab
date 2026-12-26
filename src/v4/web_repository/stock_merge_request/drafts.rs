mod rest;
pub(in crate::v4) use rest::routes as rest_routes;

use super::{View, enabled};
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
    v4::{bad_request, discussions, groups, issues, lifecycle, merge_request_access, profiles},
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Postgres, Transaction};

#[derive(sqlx::FromRow)]
struct Draft {
    id: i64,
    body: String,
    discussion_id: Option<String>,
    position: Option<Value>,
    start_thread: bool,
    resolve_discussion: bool,
}

impl Draft {
    fn json(&self, view: &View, author: &Value) -> Value {
        json!({
            "id": self.id, "author": author, "merge_request_id":view.row.api_id,
            "note":self.body, "note_html":view.render_markdown(&self.body),
            "discussion_id":self.discussion_id,"position":self.position,"original_position":self.position,
            "resolve_discussion":self.resolve_discussion,"noteable_type":"MergeRequest","internal":false,
            "current_user":{"can_edit":true,"can_award_emoji":false,"can_resolve":false},
        })
    }
}

async fn readable(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    iid: i64,
) -> WebResult<View> {
    if !enabled(app) || iid < 1 {
        return Err(missing());
    }
    View::load(app, headers, &format!("{owner}/{name}"), iid).await
}

async fn open(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    iid: i64,
) -> WebResult<View> {
    let view = readable(app, headers, owner, name, iid).await?;
    if view.repo.actor.is_empty() {
        return Err(missing());
    }
    Ok(view)
}

async fn author(app: &App, actor: &str) -> WebResult<Value> {
    let (id, name): (i64, String) = sqlx::query_as(
        "SELECT api_id,coalesce(display_name,username) FROM accounts WHERE username=$1",
    )
    .bind(actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    let mut profile = profiles::basic(app, id, actor);
    profile["name"] = json!(name);
    profile["path"] = profile["web_url"].clone();
    Ok(profile)
}

pub(super) async fn editor(
    app: &App,
    headers: &HeaderMap,
    view: &View,
) -> WebResult<Transaction<'static, Postgres>> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    if actor != view.repo.actor {
        return Err(missing());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    lifecycle::writable(&mut tx, view.project.id).await?;
    sqlx::query("SELECT FROM projects WHERE id=$1 AND ready FOR SHARE")
        .bind(view.project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let unchanged: bool = sqlx::query_scalar(
        "SELECT EXISTS(
            SELECT FROM forge_readable_projects($1) p WHERE p.id=$2 AND p.role=$3
            AND forge_repository_code_readable(p.id,$1)
        )",
    )
    .bind(&actor)
    .bind(view.project.id)
    .bind(&view.project.role)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if !unchanged
        || !merge_request_access::existing_access(&mut tx, view.project.id, &actor).await?
    {
        return Err(issues::forbidden());
    }
    sqlx::query("SELECT FROM reviews WHERE id=$1 AND project_id=$2 FOR UPDATE")
        .bind(view.row.id)
        .bind(view.project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    lock_token(&mut tx, &actor, &token).await?;
    Ok(tx)
}

#[derive(Deserialize)]
pub(super) struct Input {
    draft_note: DraftInput,
    in_reply_to_discussion_id: Option<String>,
}

#[derive(Deserialize)]
struct DraftInput {
    note: String,
    position: Option<Value>,
    resolve_discussion: Option<bool>,
    #[serde(rename = "type")]
    note_type: Option<String>,
    #[serde(default)]
    internal: bool,
}

impl DraftInput {
    fn validate(&mut self) -> WebResult<()> {
        issues::validate_text(&self.note, 4096, true)?;
        if self.internal {
            return Err(bad_request("Internal merge request drafts are unsupported"));
        }
        if self
            .note_type
            .as_deref()
            .is_some_and(|kind| !matches!(kind, "DiscussionNote" | "DiffNote" | ""))
        {
            return Err(bad_request("Invalid draft note type"));
        }
        normalize_position(&mut self.position)
    }
}

pub(super) fn normalize_position(position: &mut Option<Value>) -> WebResult<()> {
    let invalid = || bad_request("Invalid diff position");
    if let Some(Value::String(raw)) = position.as_ref() {
        *position = Some(serde_json::from_str(raw).map_err(|_| invalid())?);
    }
    let Some(fields) = position.as_mut().and_then(Value::as_object_mut) else {
        return Ok(());
    };
    if fields
        .remove("ignore_whitespace_change")
        .is_some_and(|value| value != Value::Bool(false))
    {
        return Err(bad_request("Only positions in the full diff are supported"));
    }
    if let Some(range) = fields.remove("line_range") {
        let start = range.get("start").ok_or_else(invalid)?;
        let end = range.get("end").ok_or_else(invalid)?;
        if !start.is_object()
            || start != end
            || ["old_line", "new_line"].iter().any(|key| {
                start.get(*key).unwrap_or(&Value::Null) != fields.get(*key).unwrap_or(&Value::Null)
            })
        {
            return Err(bad_request("Only single-line text positions are supported"));
        }
    }
    Ok(())
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, iid)): Path<(String, String, i64)>,
) -> WebResult<Response> {
    let view = readable(&app, &headers, &owner, &name, iid).await?;
    // The CE client requests drafts even on signed-out public MR pages.
    // After checking MR visibility, return no drafts without an author.
    if view.repo.actor.is_empty() {
        return crate::v4::json::response(&json!([]));
    }
    let author = author(&app, &view.repo.actor).await?;
    let rows = sqlx::query_as::<_,Draft>(
        "SELECT id,body,discussion_id,position,start_thread,resolve_discussion FROM review_comment_drafts
         WHERE review_id=$1 AND author=$2 ORDER BY id LIMIT 100",
    )
    .bind(view.row.id).bind(&view.repo.actor).fetch_all(&app.db).await.map_err(internal)?;
    let rows = rows
        .iter()
        .map(|row| row.json(&view, &author))
        .collect::<Vec<_>>();
    crate::v4::json::response(&rows)
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, iid)): Path<(String, String, i64)>,
    Json(input): Json<Input>,
) -> WebResult<Response> {
    let view = open(&app, &headers, &owner, &name, iid).await?;
    let row = insert_draft(&app, &headers, &view, input).await?;
    crate::v4::json::response(&row.json(&view, &author(&app, &view.repo.actor).await?))
}

async fn insert_draft(
    app: &App,
    headers: &HeaderMap,
    view: &View,
    mut input: Input,
) -> WebResult<Draft> {
    input.draft_note.validate()?;
    let _position = position_guard(app, view, &mut input.draft_note.position).await?;
    let mut tx = editor(app, headers, view).await?;
    let discussion_id = input
        .in_reply_to_discussion_id
        .filter(|value| !value.is_empty());
    if let Some(discussion_id) = &discussion_id {
        sqlx::query(
            "SELECT FROM review_comment_details WHERE review_id=$1 AND discussion_id=$2 LIMIT 1",
        )
        .bind(view.row.id)
        .bind(discussion_id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    }
    let resolve_discussion = input.draft_note.resolve_discussion.unwrap_or(false);
    if resolve_discussion && discussion_id.is_none() {
        return Err(bad_request("Only a reply can resolve a discussion"));
    }
    let count: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM review_comment_drafts WHERE review_id=$1 AND author=$2",
    )
    .bind(view.row.id)
    .bind(&view.repo.actor)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if count >= 100 {
        return Err(bad_request(
            "A merge request can have up to 100 unpublished drafts per author",
        ));
    }
    let row = sqlx::query_as::<_,Draft>(
        "INSERT INTO review_comment_drafts (review_id,author,body,discussion_id,position,start_thread,resolve_discussion)
         VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id,body,discussion_id,position,start_thread,resolve_discussion",
    ).bind(view.row.id).bind(&view.repo.actor).bind(&input.draft_note.note).bind(discussion_id)
        .bind(input.draft_note.position).bind(input.draft_note.note_type.as_deref() == Some("DiscussionNote"))
        .bind(resolve_discussion).fetch_one(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(row)
}

pub(super) async fn position_guard(
    app: &App,
    view: &View,
    position: &mut Option<Value>,
) -> WebResult<Option<std::fs::File>> {
    let Some(position) = position.as_mut() else {
        return Ok(None);
    };
    let (context, review) = discussion_context(view);
    discussions::check_position(app, &context, &review, position)
        .await
        .map(Some)
}

pub(super) fn discussion_context(view: &View) -> (issues::Context, discussions::Parent) {
    let context = issues::Context {
        project: view.project.clone(),
        actor: view.repo.actor.clone(),
        permission: view.repo.permission,
    };
    let review = discussions::Parent {
        id: view.row.id,
        author: view.row.author.clone(),
        source_branch: view.row.source_branch.clone(),
        target_branch: view.row.target_branch.clone(),
    };
    (context, review)
}

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, iid, id)): Path<(String, String, i64, i64)>,
    Json(input): Json<Input>,
) -> WebResult<Response> {
    let view = open(&app, &headers, &owner, &name, iid).await?;
    let row = update_draft(&app, &headers, &view, id, input).await?;
    crate::v4::json::response(&row.json(&view, &author(&app, &view.repo.actor).await?))
}

async fn update_draft(
    app: &App,
    headers: &HeaderMap,
    view: &View,
    id: i64,
    mut input: Input,
) -> WebResult<Draft> {
    input.draft_note.validate()?;
    let _position = position_guard(app, view, &mut input.draft_note.position).await?;
    let mut tx = editor(app, headers, view).await?;
    let row = sqlx::query_as::<_,Draft>(
        "UPDATE review_comment_drafts SET body=$4,position=coalesce($5,position),resolve_discussion=coalesce($6,resolve_discussion)
         WHERE review_id=$1 AND author=$2 AND id=$3 AND ($6 IS DISTINCT FROM true OR discussion_id IS NOT NULL)
         RETURNING id,body,discussion_id,position,start_thread,resolve_discussion",
    ).bind(view.row.id).bind(&view.repo.actor).bind(id).bind(&input.draft_note.note).bind(input.draft_note.position)
        .bind(input.draft_note.resolve_discussion).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(row)
}

async fn delete(
    app: &App,
    headers: &HeaderMap,
    view: &View,
    id: Option<i64>,
) -> WebResult<StatusCode> {
    let mut tx = editor(app, headers, view).await?;
    let deleted = sqlx::query("DELETE FROM review_comment_drafts WHERE review_id=$1 AND author=$2 AND ($3::bigint IS NULL OR id=$3)")
        .bind(view.row.id).bind(&view.repo.actor).bind(id).execute(&mut *tx).await.map_err(internal)?.rows_affected();
    if id.is_some() && deleted == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::OK)
}

pub(super) async fn discard(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, iid)): Path<(String, String, i64)>,
) -> WebResult<StatusCode> {
    let view = open(&app, &headers, &owner, &name, iid).await?;
    delete(&app, &headers, &view, None).await
}

pub(super) async fn destroy(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, iid, id)): Path<(String, String, i64, i64)>,
) -> WebResult<StatusCode> {
    let view = open(&app, &headers, &owner, &name, iid).await?;
    delete(&app, &headers, &view, Some(id)).await
}

#[derive(Default, Deserialize)]
pub(super) struct Publish {
    id: Option<i64>,
    ids: Option<Vec<i64>>,
    note: Option<String>,
    reviewer_state: Option<String>,
    #[serde(default)]
    approve: bool,
}

pub(super) async fn publish(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, iid)): Path<(String, String, i64)>,
    Json(mut input): Json<Publish>,
) -> WebResult<Response> {
    let view = open(&app, &headers, &owner, &name, iid).await?;
    // The drawer sends an empty string when the optional review summary is blank.
    input.note = input.note.filter(|note| !note.is_empty());
    let summary = publish_drafts(&app, &headers, &view, input).await?;
    crate::v4::json::response(&json!({"summary_note_id":summary}))
}

async fn publish_drafts(
    app: &App,
    headers: &HeaderMap,
    view: &View,
    input: Publish,
) -> WebResult<Option<i64>> {
    let iid = view.row.iid;
    if input.approve
        || input
            .reviewer_state
            .as_deref()
            .is_some_and(|state| !matches!(state, "commented" | "reviewed"))
    {
        return Err(bad_request(
            "This draft action supports publishing comments only",
        ));
    }
    let ids = match (input.id, input.ids) {
        (Some(id), None) => Some(vec![id]),
        (None, ids) => ids.filter(|ids| !ids.is_empty()),
        _ => return Err(bad_request("Choose a draft ID or a list of IDs")),
    };
    if ids
        .as_ref()
        .is_some_and(|ids| ids.len() > 100 || ids.iter().any(|id| *id <= 0))
    {
        return Err(bad_request("Invalid draft IDs"));
    }
    if let Some(note) = input.note.as_deref() {
        issues::validate_text(note, 4096, true)?;
    }
    let _guard = crate::discussion_policy::guard(&view.repo.path, false).await?;
    let mut tx = editor(app, headers, view).await?;
    let selected = sqlx::query_as::<_,Draft>(
        "SELECT id,body,discussion_id,position,start_thread,resolve_discussion FROM review_comment_drafts
         WHERE review_id=$1 AND author=$2 AND ($3::bigint[] IS NULL OR id=ANY($3)) ORDER BY id FOR UPDATE",
    ).bind(view.row.id).bind(&view.repo.actor).bind(&ids).fetch_all(&mut *tx).await.map_err(internal)?;
    if ids.as_ref().is_some_and(|ids| {
        ids.iter()
            .any(|id| !selected.iter().any(|row| row.id == *id))
    }) {
        return Err(missing());
    }
    let (context, review) = discussion_context(view);
    for row in &selected {
        discussions::publish_review_note(
            app,
            &mut tx,
            &context,
            &review,
            iid,
            discussions::ReviewNote {
                body: &row.body,
                position: row.position.as_ref(),
                discussion_id: row.discussion_id.as_deref(),
                new_thread: row.start_thread,
                resolve: row.resolve_discussion.then_some(true),
            },
        )
        .await?;
    }
    let summary = if let Some(note) = input.note {
        let (_, note) = discussions::publish_review_note(
            app,
            &mut tx,
            &context,
            &review,
            iid,
            discussions::ReviewNote {
                body: &note,
                position: None,
                discussion_id: None,
                new_thread: false,
                resolve: None,
            },
        )
        .await?;
        note["id"].as_i64()
    } else {
        None
    };
    let published = selected.iter().map(|row| row.id).collect::<Vec<_>>();
    sqlx::query(
        "DELETE FROM review_comment_drafts WHERE review_id=$1 AND author=$2 AND id=ANY($3)",
    )
    .bind(view.row.id)
    .bind(&view.repo.actor)
    .bind(published)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(summary)
}
