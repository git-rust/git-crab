use super::{Draft, DraftInput, Input, Publish, View};
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
    v4::{bad_request, input::NestedInput},
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    routing::{get, post, put},
};
use serde::Deserialize;
use serde_json::{Value, json};

pub(in crate::v4) fn routes() -> Router<App> {
    Router::new()
        .route("/", get(list).post(create))
        .route("/{draft}", get(detail).put(update).delete(remove))
        .route("/{draft}/publish", put(publish))
        .route("/bulk_publish", post(bulk))
}

#[derive(Deserialize)]
struct Route {
    id: String,
    iid: i64,
    draft: Option<i64>,
}

impl Route {
    async fn view(&self, app: &App, headers: &HeaderMap) -> WebResult<View> {
        let actor = identify_v4(&app.db, headers).await?;
        let view = View::load(app, headers, &self.id, self.iid).await?;
        if actor != view.repo.actor {
            return Err(missing());
        }
        Ok(view)
    }
}

impl Draft {
    fn rest(&self, view: &View, author: &Value) -> Value {
        json!({"id":self.id,"author_id":author["id"],"merge_request_id":view.row.api_id,
        "resolve_discussion":self.resolve_discussion,"discussion_id":self.discussion_id,
        "note":self.body,"commit_id":null,"line_code":null,
        "position":self.position.clone().unwrap_or_else(||json!({
            "base_sha":null,"start_sha":null,"head_sha":null,"old_path":null,"new_path":null,
            "position_type":"text","old_line":null,"new_line":null,"line_range":null
        }))})
    }
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
) -> WebResult<Json<Value>> {
    let view = path.view(&app, &headers).await?;
    let author = super::author(&app, &view.repo.actor).await?;
    let drafts = sqlx::query_as::<_, Draft>(
        "SELECT id,body,discussion_id,position,start_thread,resolve_discussion
        FROM review_comment_drafts WHERE review_id=$1 AND author=$2 ORDER BY id",
    )
    .bind(view.row.id)
    .bind(&view.repo.actor)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    Ok(Json(Value::Array(
        drafts.iter().map(|d| d.rest(&view, &author)).collect(),
    )))
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
) -> WebResult<Json<Value>> {
    let view = path.view(&app, &headers).await?;
    let author = super::author(&app, &view.repo.actor).await?;
    let row = sqlx::query_as::<_, Draft>(
        "SELECT id,body,discussion_id,position,start_thread,resolve_discussion
        FROM review_comment_drafts WHERE review_id=$1 AND author=$2 AND id=$3",
    )
    .bind(view.row.id)
    .bind(&view.repo.actor)
    .bind(path.draft)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok(Json(row.rest(&view, &author)))
}

#[derive(Deserialize)]
struct NewDraft {
    #[serde(flatten)]
    draft_note: DraftInput,
    in_reply_to_discussion_id: Option<String>,
    commit_id: Option<String>,
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
    NestedInput(input): NestedInput<NewDraft>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let view = path.view(&app, &headers).await?;
    if input.commit_id.is_some() {
        return Err(bad_request("Commit-specific drafts are unsupported"));
    }
    let author = super::author(&app, &view.repo.actor).await?;
    let row = super::insert_draft(
        &app,
        &headers,
        &view,
        Input {
            draft_note: input.draft_note,
            in_reply_to_discussion_id: input.in_reply_to_discussion_id,
        },
    )
    .await?;
    Ok((StatusCode::CREATED, Json(row.rest(&view, &author))))
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
    NestedInput(draft_note): NestedInput<DraftInput>,
) -> WebResult<Json<Value>> {
    let view = path.view(&app, &headers).await?;
    let author = super::author(&app, &view.repo.actor).await?;
    let row = super::update_draft(
        &app,
        &headers,
        &view,
        path.draft.ok_or_else(missing)?,
        Input {
            draft_note,
            in_reply_to_discussion_id: None,
        },
    )
    .await?;
    Ok(Json(row.rest(&view, &author)))
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
) -> WebResult<StatusCode> {
    let view = path.view(&app, &headers).await?;
    super::delete(&app, &headers, &view, Some(path.draft.ok_or_else(missing)?)).await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn publish(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
) -> WebResult<StatusCode> {
    let view = path.view(&app, &headers).await?;
    super::publish_drafts(
        &app,
        &headers,
        &view,
        Publish {
            id: Some(path.draft.ok_or_else(missing)?),
            ..Default::default()
        },
    )
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Bulk {
    note: Option<String>,
    reviewer_state: Option<String>,
    #[serde(default)]
    internal: bool,
}

async fn bulk(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<Route>,
    NestedInput(input): NestedInput<Bulk>,
) -> WebResult<StatusCode> {
    let view = path.view(&app, &headers).await?;
    if input.internal {
        return Err(bad_request("Internal merge request notes are unsupported"));
    }
    super::publish_drafts(
        &app,
        &headers,
        &view,
        Publish {
            note: input.note,
            reviewer_state: input.reviewer_state,
            ..Default::default()
        },
    )
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
