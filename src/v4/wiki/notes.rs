//! Wiki page notes share the same page, visibility and edit checks in REST and GraphQL.
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
    v4::{Pagination, bad_request, input::Input, issues, lifecycle, profiles, viewer},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/wiki_pages/{page}/notes",
            get(list).post(create),
        )
        .route(
            "/projects/{id}/wiki_pages/{page}/notes/{note}",
            get(detail).put(update).delete(remove),
        )
}

pub(in crate::v4) struct Scope {
    pub(in crate::v4) tx: sqlx::Transaction<'static, sqlx::Postgres>,
    pub(in crate::v4) project: Uuid,
    pub(in crate::v4) page: i64,
    pub(in crate::v4) level: i32,
    pub(in crate::v4) writable: bool,
    pub(in crate::v4) path: String,
}

#[derive(sqlx::FromRow)]
pub(in crate::v4) struct Thread {
    pub(in crate::v4) discussion_id: Uuid,
    pub(in crate::v4) internal: bool,
    pub(in crate::v4) resolved_at: Option<DateTime<Utc>>,
    pub(in crate::v4) resolved_by: Option<String>,
}

impl Scope {
    pub(in crate::v4) async fn load(
        app: &App,
        headers: &HeaderMap,
        user: &str,
        page: i64,
        write: bool,
    ) -> WebResult<Self> {
        let auth = if write {
            Some(authenticated_v4(&app.db, headers).await?)
        } else {
            None
        };
        let mut tx = app.db.begin().await.map_err(internal)?;
        if let Some((actor, token)) = auth {
            if actor != user {
                return Err(missing());
            }
            lock_token(&mut tx, &actor, &token).await?;
            sqlx::query("SELECT pg_advisory_xact_lock($1::bigint)")
                .bind(page)
                .execute(&mut *tx)
                .await
                .map_err(internal)?;
        }
        let (project, owner, name, slug, level): (Uuid, String, String, String, i32) =
            sqlx::query_as(
                "SELECT e.project_id, p.owner, p.name, e.slug,
                        coalesce(greatest(p.direct_level,p.group_level),0)::int
                 FROM (SELECT project_id,slug,removed FROM wiki_edits
                       WHERE page_id=$1 ORDER BY seq DESC,removed ASC LIMIT 1) e
                 JOIN forge_readable_projects($2) p ON p.id=e.project_id
                 WHERE NOT e.removed AND forge_repository_code_readable(e.project_id,$2)",
            )
            .bind(page)
            .bind(user)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        super::access(&mut tx, project, user).await?;
        let writable = !user.is_empty() && lifecycle::is_writable(&mut tx, project).await?;
        if write && !writable {
            return Err(missing());
        }
        let path = super::web::path(app, &owner, &name, Some(&slug))?;
        Ok(Self {
            tx,
            project,
            page,
            level,
            writable,
            path,
        })
    }

    pub(in crate::v4) async fn insert(
        &mut self,
        actor: &str,
        body: &str,
        thread: &Thread,
    ) -> WebResult<i64> {
        if thread.internal && self.level < 20 {
            return Err(issues::forbidden());
        }
        sqlx::query_scalar(
            "INSERT INTO wiki_notes(project_id,page_id,discussion_id,author,body,internal,resolved_at,resolved_by)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",
        )
        .bind(self.project).bind(self.page).bind(thread.discussion_id).bind(actor).bind(body)
        .bind(thread.internal).bind(thread.resolved_at).bind(&thread.resolved_by)
        .fetch_one(&mut *self.tx).await.map_err(internal)
    }

    async fn editable(&mut self, id: i64, actor: &str) -> WebResult<()> {
        let author: String = sqlx::query_scalar(
            "SELECT author FROM wiki_notes
            WHERE id=$1 AND page_id=$2 AND (NOT internal OR $3) FOR UPDATE",
        )
        .bind(id)
        .bind(self.page)
        .bind(self.level >= 20)
        .fetch_optional(&mut *self.tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        if author != actor && self.level < 40 {
            return Err(issues::forbidden());
        }
        Ok(())
    }

    pub(in crate::v4) async fn edit(
        &mut self,
        id: i64,
        actor: &str,
        body: &str,
    ) -> WebResult<Uuid> {
        self.editable(id, actor).await?;
        sqlx::query_scalar(
            "UPDATE wiki_notes SET body=$1,updated_at=now(),last_edited_by=$3 WHERE id=$2 RETURNING discussion_id",
        )
        .bind(body)
        .bind(id)
        .bind(actor)
        .fetch_one(&mut *self.tx)
        .await
        .map_err(internal)
    }

    pub(in crate::v4) async fn delete(&mut self, id: i64, actor: &str) -> WebResult<()> {
        self.editable(id, actor).await?;
        sqlx::query("DELETE FROM wiki_notes WHERE id=$1")
            .bind(id)
            .execute(&mut *self.tx)
            .await
            .map_err(internal)?;
        Ok(())
    }

    async fn rest(
        app: &App,
        headers: &HeaderMap,
        id: &str,
        page: i64,
        write: bool,
    ) -> WebResult<(Self, String)> {
        let actor = viewer(app, headers).await?;
        let mut scope = Self::load(app, headers, &actor, page, write).await?;
        let project = crate::v4::find_from_connection(
            &mut *scope.tx,
            &actor,
            id,
            crate::v4::READABLE_PROJECTS,
        )
        .await?;
        if project.id != scope.project {
            return Err(missing());
        }
        Ok((scope, actor))
    }

    async fn one(&mut self, app: &App, id: i64) -> WebResult<Json<Value>> {
        let row: Note = sqlx::query_as(&format!("{} AND n.id=$3", select()))
            .bind(self.page)
            .bind(self.level >= 20)
            .bind(id)
            .fetch_optional(&mut *self.tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        Ok(Json(row.entity(app)))
    }
}

// Keep REST and GraphQL in sync, including resolved threads whose reply was deleted.
pub(in crate::v4) const THREADED: &str =
    "(n.resolved_at IS NOT NULL OR EXISTS (SELECT FROM wiki_notes reply
    WHERE reply.discussion_id=n.discussion_id AND reply.page_id=n.page_id AND reply.id<>n.id))";

fn select() -> String {
    format!(
        "SELECT n.*,a.api_id AS author_id,coalesce(a.display_name,n.author) AS author_name,
    p.api_id AS project,r.api_id AS resolver_id,
    {THREADED} AS threaded FROM wiki_notes n
    JOIN accounts a ON a.username=n.author JOIN forge_projects p ON p.id=n.project_id
    LEFT JOIN accounts r ON r.username=n.resolved_by
    WHERE n.page_id=$1 AND (NOT n.internal OR $2)"
    )
}

#[derive(sqlx::FromRow)]
struct Note {
    id: i64,
    page_id: i64,
    project: i64,
    body: String,
    author: String,
    author_id: i64,
    author_name: String,
    internal: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    resolved_at: Option<DateTime<Utc>>,
    resolved_by: Option<String>,
    resolver_id: Option<i64>,
    threaded: bool,
}

impl Note {
    fn entity(self, app: &App) -> Value {
        let mut author = profiles::basic(app, self.author_id, &self.author);
        author["name"] = json!(self.author_name);
        let resolver = self
            .resolver_id
            .zip(self.resolved_by)
            .map(|(id, name)| profiles::basic(app, id, &name));
        let mut note = json!({"id":self.id,"body":self.body,"type":null,"author":author,
            "created_at":self.created_at,"updated_at":self.updated_at,"system":false,"project_id":self.project,
            "noteable_id":self.page_id,"noteable_iid":null,"noteable_type":"WikiPage::Meta",
            "internal":self.internal,"confidential":self.internal,"resolvable":self.threaded,
            "imported":false,"imported_from":"none","commands_changes":{}});
        if self.threaded {
            note["type"] = json!("DiscussionNote");
            note["resolved"] = json!(self.resolved_at.is_some());
            note["resolved_by"] = json!(resolver);
            note["resolved_at"] = json!(self.resolved_at);
        }
        note
    }
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    paging: Pagination,
    order_by: Option<String>,
    sort: Option<String>,
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, page)): Path<(String, i64)>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let (mut scope, _) = Scope::rest(&app, &headers, &id, page, false).await?;
    let paging = q.paging.validate()?;
    let direction = issues::direction(q.sort.as_deref())?;
    let order = match q.order_by.as_deref().unwrap_or("created_at") {
        "created_at" => "created_at",
        "updated_at" => "updated_at",
        _ => return Err(bad_request("Invalid order_by")),
    };
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM wiki_notes WHERE page_id=$1 AND (NOT internal OR $2)",
    )
    .bind(page)
    .bind(scope.level >= 20)
    .fetch_one(&mut *scope.tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Note> = sqlx::query_as(&format!(
        "{} ORDER BY n.{order} {direction},n.id {direction} LIMIT $3 OFFSET $4",
        select()
    ))
    .bind(page)
    .bind(scope.level >= 20)
    .bind(i64::from(paging.size))
    .bind(paging.offset() as i64)
    .fetch_all(&mut *scope.tx)
    .await
    .map_err(internal)?;
    let results = rows
        .into_iter()
        .map(|row| row.entity(&app))
        .collect::<Vec<_>>();
    paging.response(&app.origin, &uri, results, total as u64)
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, page, note)): Path<(String, i64, i64)>,
) -> WebResult<Json<Value>> {
    let (mut scope, _) = Scope::rest(&app, &headers, &id, page, false).await?;
    scope.one(&app, note).await
}

#[derive(Deserialize)]
struct Change {
    body: String,
    #[serde(default, alias = "confidential")]
    internal: bool,
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, page)): Path<(String, i64)>,
    Input(change): Input<Change>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (mut scope, actor) = Scope::rest(&app, &headers, &id, page, true).await?;
    crate::v4::notes::ISSUE.validate(&change.body)?;
    let thread = Thread {
        discussion_id: Uuid::new_v4(),
        internal: change.internal,
        resolved_at: None,
        resolved_by: None,
    };
    let note = scope.insert(&actor, &change.body, &thread).await?;
    let result = scope.one(&app, note).await?;
    scope.tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, result))
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, page, note)): Path<(String, i64, i64)>,
    Input(change): Input<Change>,
) -> WebResult<Json<Value>> {
    let (mut scope, actor) = Scope::rest(&app, &headers, &id, page, true).await?;
    crate::v4::notes::ISSUE.validate(&change.body)?;
    scope.edit(note, &actor, &change.body).await?;
    let result = scope.one(&app, note).await?;
    scope.tx.commit().await.map_err(internal)?;
    Ok(result)
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, page, note)): Path<(String, i64, i64)>,
) -> WebResult<StatusCode> {
    let (mut scope, actor) = Scope::rest(&app, &headers, &id, page, true).await?;
    scope.delete(note, &actor).await?;
    scope.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
