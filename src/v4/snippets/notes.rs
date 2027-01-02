use super::{Access, ProjectScope, load};
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
    v4::{
        Pagination, groups,
        input::Input,
        issues::{snapshot, validate_text},
        profiles, viewer,
    },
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
use sqlx::PgConnection;

#[derive(Clone, Copy)]
enum Collection {
    Notes,
    Discussions,
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{project}/snippets/{id}/notes",
            get(list).post(create).layer(Extension(Collection::Notes)),
        )
        .route(
            "/projects/{project}/snippets/{id}/discussions",
            get(list)
                .post(create)
                .layer(Extension(Collection::Discussions)),
        )
}

#[derive(sqlx::FromRow)]
struct Note {
    id: i64,
    snippet_id: i64,
    author: String,
    author_id: i64,
    body: String,
    created_at: DateTime<Utc>,
    discussion_id: String,
    individual: bool,
}

impl Note {
    fn json(&self, app: &App, project: i64, collection: Collection) -> Value {
        let note = json!({
            "id":self.id,"body":self.body,"author":profiles::basic(app,self.author_id,&self.author),
            "project_id":project,"noteable_id":self.snippet_id,"noteable_iid":null,"noteable_type":"Snippet",
            "type":(!self.individual).then_some("DiscussionNote"),"resolvable":false,"imported":false,"imported_from":"none","commands_changes":{},
            "created_at":self.created_at,"updated_at":self.created_at,"system":false,"internal":false,"confidential":false,
        });
        match collection {
            Collection::Notes => note,
            Collection::Discussions => {
                json!({"id":self.discussion_id,"individual_note":self.individual,"resolvable":false,"notes":[note]})
            }
        }
    }
}

async fn readable(
    db: &mut PgConnection,
    actor: &str,
    project: &str,
    id: i64,
) -> WebResult<ProjectScope> {
    let scope = ProjectScope::load(db, actor, Some(project))
        .await?
        .ok_or_else(missing)?;
    load(db, id, actor, Some(&scope), Access::Read, false).await?;
    Ok(scope)
}

pub(in crate::v4) async fn award_target(
    db: &mut PgConnection,
    actor: &str,
    project: i64,
    snippet: i64,
    note: Option<i64>,
) -> WebResult<i64> {
    readable(db, actor, &project.to_string(), snippet).await?;
    let Some(note) = note else {
        return Ok(snippet);
    };
    sqlx::query_scalar("SELECT id FROM snippet_notes WHERE id=$1 AND snippet_id=$2")
        .bind(note)
        .bind(snippet)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(collection): Extension<Collection>,
    Path((project, id)): Path<(String, i64)>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<Pagination>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let page = query.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let scope = readable(&mut tx, &actor, &project, id).await?;
    let total: i64 = sqlx::query_scalar("SELECT count(*) FROM snippet_notes WHERE snippet_id=$1")
        .bind(id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let order = match collection {
        Collection::Notes => "DESC",
        Collection::Discussions => "ASC",
    };
    let rows:Vec<Note>=sqlx::query_as(&format!("SELECT n.*,a.api_id AS author_id FROM snippet_notes n
        JOIN accounts a ON a.username=n.author WHERE snippet_id=$1 ORDER BY n.id {order} LIMIT $2 OFFSET $3"))
        .bind(id).bind(i64::from(page.size)).bind(page.offset() as i64)
        .fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.iter()
            .map(|note| note.json(&app, scope.api_id, collection))
            .collect(),
        total as u64,
    )
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Body {
    body: String,
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(collection): Extension<Collection>,
    Path((project, id)): Path<(String, i64)>,
    Input(input): Input<Body>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (actor, token) = authenticated_v4(&app.db, &headers).await?;
    validate_text(&input.body, 16384, true)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let scope = readable(&mut tx, &actor, &project, id).await?;
    scope.writable(&mut tx).await?;
    sqlx::query("SELECT FROM forge_projects p JOIN snippets s ON s.project_id=p.api_id WHERE p.id=$1 AND s.id=$2 FOR SHARE")
        .bind(scope.id).bind(id).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    lock_token(&mut tx, &actor, &token).await?;
    let scope = readable(&mut tx, &actor, &project, id).await?;
    let note:Note=sqlx::query_as("INSERT INTO snippet_notes(snippet_id,author,body,individual)
        VALUES($1,$2,$3,$4) RETURNING *, (SELECT api_id FROM accounts WHERE username=$2) AS author_id")
        .bind(id).bind(&actor).bind(input.body).bind(matches!(collection,Collection::Notes))
        .fetch_one(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        Json(note.json(&app, scope.api_id, collection)),
    ))
}
