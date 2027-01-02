pub(super) mod lists;

use super::{
    Pagination, Project, VISIBLE_PROJECTS, find_from_connection,
    group_planning::{self, Scope},
    input::Input,
    issues::{Context, forbidden, snapshot},
};
use crate::{
    App,
    access::{WebResult, authenticated_v4, identify_v4, internal, lock_token, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};

#[derive(Clone, Copy)]
pub(crate) enum Parent {
    Project,
    Group,
}

mod page;
pub(crate) use page::page;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/boards", get(list).post(create))
        .route(
            "/projects/{id}/boards/{board_id}",
            get(detail).put(update).delete(remove),
        )
        .merge(lists::routes("/projects/{id}/boards"))
        .layer(Extension(Parent::Project))
        .merge(
            Router::new()
                .route("/groups/{id}/boards", get(list))
                .route("/groups/{id}/boards/{board_id}", get(detail).put(update))
                .merge(lists::routes("/groups/{id}/boards"))
                .layer(Extension(Parent::Group)),
        )
}

#[derive(sqlx::FromRow)]
pub(super) struct Board {
    pub(super) id: i64,
    pub(super) name: String,
    pub(super) hide_backlog_list: bool,
    pub(super) hide_closed_list: bool,
}

impl Board {
    fn json(self, project: &Value, lists: Vec<Value>) -> Value {
        json!({
            "id": self.id,
            "name": self.name,
            "hide_backlog_list": self.hide_backlog_list,
            "hide_closed_list": self.hide_closed_list,
            "project": project,
            "lists": lists,
        })
    }
}

pub(super) async fn reader(
    db: &mut PgConnection,
    actor: &str,
    id: &str,
    parent: Parent,
) -> WebResult<(Scope, Option<Project>)> {
    match parent {
        Parent::Project => {
            let project = find_from_connection(&mut *db, actor, id, VISIBLE_PROJECTS).await?;
            if !super::issues::available(&mut *db, project.id, actor).await? {
                return Err(if actor.is_empty() {
                    crate::access::WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized")
                } else {
                    crate::access::WebError(StatusCode::FORBIDDEN, "403 Forbidden")
                });
            }
            Ok((Scope::Project(project.id), Some(project)))
        }
        Parent::Group => {
            let group = super::groups::planning(db, actor, id).await?;
            Ok((Scope::Group(group.id), None))
        }
    }
}

pub(super) async fn writer(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    parent: Parent,
) -> WebResult<(Scope, Option<Project>, Transaction<'static, Postgres>)> {
    if matches!(parent, Parent::Group) {
        let (group, tx) = group_planning::writer(app, headers, id, 15).await?;
        return Ok((Scope::Group(group.id), None, tx));
    }
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let ctx = Context::issue_reader_for(app, actor, id).await?;
    if ctx
        .project
        .direct_level
        .max(ctx.project.group_level)
        .unwrap_or_default()
        < 15
    {
        return Err(forbidden());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_membership(&mut tx).await?;
    if !super::issues::available(&mut *tx, ctx.project.id, &ctx.actor).await? {
        return Err(forbidden());
    }
    lock_token(&mut tx, &ctx.actor, &token).await?;
    Ok((Scope::Project(ctx.project.id), Some(ctx.project), tx))
}

#[derive(sqlx::FromRow)]
struct ProjectMetadata {
    topics: Vec<String>,
    created_at: DateTime<Utc>,
    last_activity_at: DateTime<Utc>,
    star_count: i64,
}

async fn basic_project(app: &App, db: &mut PgConnection, project: &Project) -> WebResult<Value> {
    let metadata: ProjectMetadata = sqlx::query_as(
        "SELECT topics,created_at,last_activity_at,
            (SELECT count(*) FROM project_stars WHERE project_id=p.id) AS star_count
         FROM forge_projects p WHERE p.id=$1",
    )
    .bind(project.id)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    let mut value = project.json(app);
    value
        .as_object_mut()
        .expect("project is an object")
        .retain(|field, _| {
            matches!(
                field.as_str(),
                "id" | "description"
                    | "name"
                    | "name_with_namespace"
                    | "path"
                    | "path_with_namespace"
                    | "ssh_url_to_repo"
                    | "http_url_to_repo"
                    | "web_url"
                    | "visibility"
                    | "namespace"
            )
        });
    if project.description.is_empty() {
        value["description"] = Value::Null;
    }
    value["topics"] = json!(metadata.topics);
    value["tag_list"] = json!(metadata.topics);
    value["created_at"] = json!(metadata.created_at);
    value["last_activity_at"] = json!(metadata.last_activity_at);
    value["star_count"] = json!(metadata.star_count);
    value["avatar_url"] = Value::Null;
    Ok(value)
}

async fn project_json(
    app: &App,
    db: &mut PgConnection,
    project: Option<&Project>,
) -> WebResult<Value> {
    match project {
        Some(project) => basic_project(app, db, project).await,
        None => Ok(Value::Null),
    }
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = pagination.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let (scope, project) = reader(&mut tx, &actor, &id, parent).await?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM project_boards WHERE project_id=$1 OR group_id=$2",
    )
    .bind(scope.project())
    .bind(scope.group())
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let boards: Vec<Board> = sqlx::query_as(
        "SELECT id,name,hide_backlog_list,hide_closed_list FROM project_boards
         WHERE project_id=$1 OR group_id=$2 ORDER BY id LIMIT $3 OFFSET $4",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let ids = boards.iter().map(|board| board.id).collect::<Vec<_>>();
    let mut lists = lists::embedded(&mut tx, scope, &ids).await?;
    let project = project_json(&app, &mut tx, project.as_ref()).await?;
    let items = boards
        .into_iter()
        .map(|board| {
            let rows = lists.remove(&board.id).unwrap_or_default();
            board.json(&project, rows)
        })
        .collect::<Vec<_>>();
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, items, total as u64)
}

pub(super) async fn find(db: &mut PgConnection, scope: Scope, id: i64) -> WebResult<Option<Board>> {
    sqlx::query_as(
        "SELECT id,name,hide_backlog_list,hide_closed_list FROM project_boards
         WHERE (project_id=$1 OR group_id=$2) AND id=$3",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(id)
    .fetch_optional(db)
    .await
    .map_err(internal)
}

async fn response_body(
    app: &App,
    db: &mut PgConnection,
    scope: Scope,
    project: Option<&Project>,
    board: Board,
) -> WebResult<Value> {
    let rows = lists::embedded(db, scope, &[board.id])
        .await?
        .remove(&board.id)
        .unwrap_or_default();
    let project = project_json(app, db, project).await?;
    Ok(board.json(&project, rows))
}

fn board_missing() -> crate::access::WebError {
    crate::access::WebError(StatusCode::NOT_FOUND, "404 Not found")
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    Path((id, board_id)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let (scope, project) = reader(&mut tx, &actor, &id, parent).await?;
    let board = find(&mut tx, scope, board_id)
        .await?
        .ok_or_else(board_missing)?;
    let result = response_body(&app, &mut tx, scope, project.as_ref(), board).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(result))
}

#[derive(Deserialize)]
struct Fields {
    name: Option<String>,
}

#[derive(Deserialize)]
pub(super) struct Update {
    pub(super) name: Option<String>,
    pub(super) hide_backlog_list: Option<bool>,
    pub(super) hide_closed_list: Option<bool>,
}

pub(super) fn invalid_name(name: &str) -> Option<&'static str> {
    if name.trim().is_empty() {
        Some("can't be blank")
    } else if name.chars().count() > 255 {
        Some("is too long (maximum is 255 characters)")
    } else if name.contains('\0') {
        Some("is invalid")
    } else {
        None
    }
}

fn name_error(reason: &str) -> Response {
    (
        StatusCode::BAD_REQUEST,
        Json(json!({"message":{"name":[reason]}})),
    )
        .into_response()
}

pub(super) async fn insert(db: &mut PgConnection, scope: Scope, name: String) -> WebResult<Board> {
    let board: Board = sqlx::query_as(
        "INSERT INTO project_boards(project_id,group_id,name) VALUES($1,$2,$3)
         RETURNING id,name,hide_backlog_list,hide_closed_list",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(name)
    .fetch_one(&mut *db)
    .await
    .map_err(internal)?;
    sqlx::query(
        "INSERT INTO project_board_lists(project_id,group_id,board_id,kind)
        VALUES($1,$2,$3,'backlog'),($1,$2,$3,'closed')",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(board.id)
    .execute(&mut *db)
    .await
    .map_err(internal)?;
    Ok(board)
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(fields): Input<Fields>,
) -> WebResult<Response> {
    let (scope, project, mut tx) = writer(&app, &headers, &id, Parent::Project).await?;
    let Some(name) = fields.name else {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":"name is missing"})),
        )
            .into_response());
    };
    if let Some(reason) = invalid_name(&name) {
        return Ok(name_error(reason));
    }
    let board = insert(&mut tx, scope, name).await?;
    let project = project_json(&app, &mut tx, project.as_ref()).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(board.json(&project, Vec::new()))).into_response())
}

async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    Path((id, board_id)): Path<(String, i64)>,
    Input(fields): Input<Update>,
) -> WebResult<Response> {
    let (scope, project, mut tx) = writer(&app, &headers, &id, parent).await?;
    if let Some(reason) = fields.name.as_deref().and_then(invalid_name) {
        return Ok(name_error(reason));
    }
    let board = edit(&mut tx, scope, board_id, fields).await?;
    let result = response_body(&app, &mut tx, scope, project.as_ref(), board).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(result).into_response())
}

pub(super) async fn edit(
    db: &mut PgConnection,
    scope: Scope,
    board_id: i64,
    fields: Update,
) -> WebResult<Board> {
    let board: Board = sqlx::query_as(
        "UPDATE project_boards SET name=coalesce($4,name),
         hide_backlog_list=coalesce($5,hide_backlog_list),hide_closed_list=coalesce($6,hide_closed_list)
         WHERE (project_id=$1 OR group_id=$2) AND id=$3
         RETURNING id,name,hide_backlog_list,hide_closed_list",
    ).bind(scope.project()).bind(scope.group()).bind(board_id).bind(fields.name)
    .bind(fields.hide_backlog_list).bind(fields.hide_closed_list)
    .fetch_optional(db).await.map_err(internal)?.ok_or_else(missing)?;
    Ok(board)
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, board_id)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (scope, _, mut tx) = writer(&app, &headers, &id, Parent::Project).await?;
    delete(&mut tx, scope, board_id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn delete(db: &mut PgConnection, scope: Scope, board_id: i64) -> WebResult<()> {
    let deleted = sqlx::query("DELETE FROM project_boards WHERE project_id=$1 AND id=$2")
        .bind(scope.project())
        .bind(board_id)
        .execute(db)
        .await
        .map_err(internal)?;
    if deleted.rows_affected() == 0 {
        return Err(missing());
    }
    Ok(())
}

// The CE inline form supplies the first issue as moveAfterId, without a board
// ID. Keep the new issue before that visible neighbor on shared boards. A stale
// anchor must not prevent issue creation. Existing positions remain unchanged.
pub(super) async fn position_new(
    db: &mut PgConnection,
    ctx: &Context,
    issue: i64,
    anchor: i64,
) -> WebResult<()> {
    sqlx::query(
        "INSERT INTO board_issue_positions(board_id,issue_id,position)
         SELECT b.id,$2,coalesce(pos.position,0)-1 FROM project_boards b
         JOIN forge_issues a ON a.id=$3 AND NOT a.is_closed
         JOIN LATERAL forge_readable_issues($1,a.project_id) i ON i.id=a.id
         LEFT JOIN board_issue_positions pos ON pos.board_id=b.id AND pos.issue_id=a.id
         WHERE (b.project_id=$4 AND b.project_id=a.project_id)
            OR (forge_project_in_group($4,b.group_id) AND forge_project_in_group(a.project_id,b.group_id)
              AND EXISTS(SELECT FROM namespace_membership m WHERE m.namespace_id=b.group_id
                  AND m.actor=$1 AND m.access_level>=15))",
    )
    .bind(&ctx.actor)
    .bind(issue)
    .bind(anchor)
    .bind(ctx.project.id)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}
