use super::{View, drafts, enabled, markdown};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    v4::{bad_request, discussions, issues, notes},
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
pub(super) struct Target {
    #[serde(default)]
    target_id: i64,
    target_type: String,
}

#[derive(Deserialize)]
pub(super) struct Input {
    note: NoteInput,
    in_reply_to_discussion_id: Option<String>,
    #[serde(default)]
    return_discussion: bool,
    #[serde(default)]
    resolve_discussion: Option<bool>,
}

#[derive(Deserialize)]
struct NoteInput {
    note: String,
    position: Option<Value>,
    #[serde(rename = "type")]
    kind: Option<String>,
    #[serde(default)]
    internal: bool,
}

impl NoteInput {
    fn validate(&mut self) -> WebResult<()> {
        notes::REVIEW.validate(&self.note)?;
        if self.internal {
            return Err(bad_request("Internal merge request notes are unsupported"));
        }
        if self
            .kind
            .as_deref()
            .is_some_and(|kind| !matches!(kind, "DiscussionNote" | "DiffNote" | ""))
        {
            return Err(bad_request("Invalid merge request note type"));
        }
        drafts::normalize_position(&mut self.position)
    }
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    Query(target): Query<Target>,
    Json(mut input): Json<Input>,
) -> WebResult<Response> {
    if !enabled(&app) || target.target_type != "merge_request" || target.target_id <= 0 {
        return Err(missing());
    }
    let view = View::load_api(&app, &headers, &owner, &project, target.target_id).await?;
    input.note.validate()?;
    let reply = input
        .in_reply_to_discussion_id
        .as_deref()
        .filter(|id| !id.is_empty());
    if reply.is_none() && input.resolve_discussion == Some(true) {
        return Err(bad_request("Only a reply can resolve a discussion"));
    }
    let _guard = crate::discussion_policy::guard(&view.repo.path, false).await?;
    let _position = drafts::position_guard(&app, &view, &mut input.note.position).await?;
    let mut tx = drafts::editor(&app, &headers, &view).await?;
    let (context, review) = drafts::discussion_context(&view);
    let (discussion, note) = discussions::publish_review_note(
        &app,
        &mut tx,
        &context,
        &review,
        view.row.iid,
        discussions::ReviewNote {
            body: &input.note.note,
            position: input.note.position.as_ref(),
            discussion_id: reply,
            new_thread: input.note.kind.as_deref() == Some("DiscussionNote"),
            resolve: input.resolve_discussion,
        },
    )
    .await?;
    let payload = if input.return_discussion {
        let discussion = discussions::review_group(
            &mut tx,
            review.id,
            &discussion,
            view.project.api_id,
            view.row.iid,
        )
        .await?;
        json!({"valid":true,"discussion":view.discussion(&app, discussion)})
    } else {
        let mut note = view.note(&app, note, &discussion);
        note["valid"] = json!(true);
        note
    };
    tx.commit().await.map_err(internal)?;
    crate::v4::json::response(&payload)
}

async fn load_for_note(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    project: &str,
    note: i64,
) -> WebResult<View> {
    if !enabled(app) || note <= 0 {
        return Err(missing());
    }
    let iid = sqlx::query_scalar(
        "SELECT r.iid FROM review_comments c JOIN reviews r ON r.id=c.review_id
         WHERE c.id=$3 AND r.project_id=forge_project_for_route($1,$2)",
    )
    .bind(owner)
    .bind(project)
    .bind(note)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    View::load(app, headers, &format!("{owner}/{project}"), iid).await
}

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, id)): Path<(String, String, i64)>,
    Json(mut input): Json<Input>,
) -> WebResult<Response> {
    let view = load_for_note(&app, &headers, &owner, &project, id).await?;
    input.note.validate()?;
    if input.note.position.is_some() {
        return Err(bad_request(
            "An existing note's diff position cannot change",
        ));
    }
    let _guard = crate::discussion_policy::guard(&view.repo.path, false).await?;
    let mut tx = drafts::editor(&app, &headers, &view).await?;
    let (context, _) = drafts::discussion_context(&view);
    let discussion = discussions::edit_review_note(
        &app,
        &mut tx,
        &context,
        view.row.id,
        view.row.iid,
        id,
        &input.note.note,
    )
    .await?;
    let stored = notes::REVIEW
        .lookup(&mut tx, view.project.id, view.row.iid, id, false)
        .await?;
    let note = stored.json(notes::REVIEW, view.project.api_id, view.row.iid);
    tx.commit().await.map_err(internal)?;
    let mut note = view.note(&app, note, &discussion);
    note["valid"] = json!(true);
    crate::v4::json::response(&note)
}

pub(super) async fn destroy(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, id)): Path<(String, String, i64)>,
) -> WebResult<StatusCode> {
    let view = load_for_note(&app, &headers, &owner, &project, id).await?;
    let _guard = crate::discussion_policy::guard(&view.repo.path, false).await?;
    let mut tx = drafts::editor(&app, &headers, &view).await?;
    let (context, _) = drafts::discussion_context(&view);
    let prior = notes::REVIEW
        .lookup(&mut tx, view.project.id, view.row.iid, id, false)
        .await?;
    if !context.may_edit_note(&prior.author) {
        return Err(issues::forbidden());
    }
    sqlx::query("DELETE FROM review_comments WHERE review_id=$1 AND id=$2")
        .bind(view.row.id)
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::OK)
}

#[derive(Deserialize)]
pub(super) struct Preview {
    text: String,
}

pub(super) async fn preview(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    Query(target): Query<Target>,
    Json(input): Json<Preview>,
) -> WebResult<Response> {
    if target.target_id <= 0
        && !matches!(
            target.target_type.as_str(),
            "Environment" | "Milestone" | "Release" | "Wiki" | "Blob"
        )
    {
        return Err(missing());
    }
    let path = format!("{owner}/{project}");
    let (limit, tracker) = match target.target_type.as_str() {
        "Blob" => {
            let (_, repo) = crate::v4::readable_repository(&app, &headers, &path).await?;
            if repo.permission < Permission::Write {
                return Err(missing());
            }
            (2 * 1024 * 1024, None)
        }
        "Wiki" => return crate::v4::wiki::web::preview(&app, &headers, &path, &input.text).await,
        "MergeRequest" if enabled(&app) => {
            let view = View::load(&app, &headers, &path, target.target_id).await?;
            (4096, view.tracker)
        }
        "WorkItem" if crate::v4::web_repository::stock_shell::enabled(&app) => {
            let actor = crate::v4::viewer(&app, &headers).await?;
            let context = issues::Context::issue_reader_for(&app, actor, &path).await?;
            let mut db = app.db.acquire().await.map_err(internal)?;
            context.readable_issue_id(&mut db, target.target_id).await?;
            drop(db);
            (65536, super::tracker::load(&app, &context.project).await?)
        }
        "Milestone" => {
            let actor = crate::v4::viewer(&app, &headers).await?;
            let context = issues::Context::issue_member_for(&app, actor, &path).await?;
            if context.permission < Permission::Plan
                || !issues::available(&app.db, context.project.id, &context.actor).await?
            {
                return Err(missing());
            }
            (65536, super::tracker::load(&app, &context.project).await?)
        }
        "Release" => {
            let actor = crate::v4::viewer(&app, &headers).await?;
            let (project, repo) = crate::v4::repository_for(&app, actor, &path).await?;
            if repo.permission < Permission::Write
                || !crate::v4::releases::check_read(&app, &project).await?
            {
                return Err(missing());
            }
            (65536, super::tracker::load(&app, &project).await?)
        }
        "Environment" if crate::v4::web_repository::stock_environment::enabled(&app) => {
            crate::v4::environments::authorized(
                &app,
                &headers,
                &path,
                crate::access::Permission::Write,
            )
            .await?;
            (10_000, None)
        }
        _ => return Err(missing()),
    };
    if input.text.len() > limit {
        return Err(bad_request("Markdown preview is too long"));
    }
    crate::v4::json::response(
        &json!({"body":markdown::render_tracked(&input.text,None,tracker.as_ref()),
        "references":{"users":[],"suggestions":[],"commands":""}}),
    )
}

pub(super) async fn resolve(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, iid, thread)): Path<(String, String, i64, String)>,
) -> WebResult<Response> {
    set_resolved(
        &app,
        &headers,
        &format!("{owner}/{project}"),
        iid,
        &thread,
        true,
    )
    .await
}

pub(super) async fn unresolve(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, iid, thread)): Path<(String, String, i64, String)>,
) -> WebResult<Response> {
    set_resolved(
        &app,
        &headers,
        &format!("{owner}/{project}"),
        iid,
        &thread,
        false,
    )
    .await
}

async fn set_resolved(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    iid: i64,
    thread: &str,
    resolved: bool,
) -> WebResult<Response> {
    if !enabled(app) || iid < 1 {
        return Err(missing());
    }
    let view = View::load(app, headers, project, iid).await?;
    let _guard = crate::discussion_policy::guard(&view.repo.path, false).await?;
    let mut tx = drafts::editor(app, headers, &view).await?;
    let (context, review) = drafts::discussion_context(&view);
    discussions::set_resolved(&mut tx, &context, &review, thread, resolved).await?;
    let group =
        discussions::review_group(&mut tx, review.id, thread, view.project.api_id, iid).await?;
    tx.commit().await.map_err(internal)?;
    crate::v4::json::response(&view.discussion(app, group))
}
