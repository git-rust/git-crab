use super::{Parent, Scope, reader, snapshot, writer};
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
    v4::{Pagination, input::Input},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::collections::BTreeMap;

pub(super) fn routes(base: &str) -> Router<App> {
    Router::new()
        .route(
            &format!("{base}/{{board_id}}/lists"),
            get(list).post(create),
        )
        .route(
            &format!("{base}/{{board_id}}/lists/{{list_id}}"),
            get(detail).put(move_list).delete(remove),
        )
}

pub(in crate::v4) const SELECT: &str =
    "SELECT x.id,x.board_id,x.position,x.kind,l.id AS label_id,l.group_id AS label_group_id,
       coalesce(l.name,CASE x.kind WHEN 'backlog' THEN 'Open' ELSE 'Closed' END) AS name,
       coalesce(l.color,'#6699cc') AS color,coalesce(l.description,'') AS description,coalesce(l.archived,false) AS archived
     FROM project_board_lists x JOIN project_boards b ON b.id=x.board_id
     LEFT JOIN project_labels l ON l.id=x.label_id AND
       (forge_planning_scope(x.project_id,l.project_id,l.group_id) OR EXISTS (
            SELECT FROM namespaces n WHERE n.id=x.group_id AND n.traversal_ids @> ARRAY[l.group_id]))";

pub(in crate::v4) const VISIBLE: &str = "(x.kind='label' AND l.id IS NOT NULL
    OR x.kind='backlog' AND NOT b.hide_backlog_list
    OR x.kind='closed' AND NOT b.hide_closed_list)";

#[derive(sqlx::FromRow)]
pub(in crate::v4) struct BoardList {
    pub(in crate::v4) id: i64,
    board_id: i64,
    pub(in crate::v4) position: Option<i64>,
    pub(in crate::v4) kind: String,
    pub(in crate::v4) label_id: Option<i64>,
    pub(in crate::v4) label_group_id: Option<i64>,
    pub(in crate::v4) name: String,
    pub(in crate::v4) color: String,
    pub(in crate::v4) description: String,
    pub(in crate::v4) archived: bool,
}

fn relative_luminance(rgb: [u8; 3]) -> f64 {
    let [red, green, blue] = rgb.map(|channel| {
        let value = f64::from(channel) / 255.0;
        if value <= 0.03928 {
            value / 12.92
        } else {
            ((value + 0.055) / 1.055).powf(2.4)
        }
    });
    0.2126 * red + 0.7152 * green + 0.0722 * blue
}

pub(in crate::v4) fn text_color(color: &str) -> &'static str {
    let rgb = u32::from_str_radix(&color[1..], 16).expect("database label color constraint");
    let luminance = relative_luminance([(rgb >> 16) as u8, (rgb >> 8) as u8, rgb as u8]);
    let contrast_light = 1.05 / (luminance + 0.05);
    let contrast_dark = (luminance + 0.05) / (relative_luminance([31, 30, 36]) + 0.05);
    if contrast_light >= 2.4 || contrast_light > contrast_dark {
        "#FFFFFF"
    } else {
        "#1F1E24"
    }
}

impl BoardList {
    fn json(self) -> Value {
        json!({
            "id":self.id,"position":self.position,
            "label":self.label_id.map(|id| json!({
                "id":id,"name":self.name,"description":self.description,"text_color":text_color(&self.color),
                "description_html":crate::v4::labels::description_html(&self.description),"color":self.color,"archived":self.archived,
            })),
        })
    }
}

pub(super) async fn embedded(
    db: &mut PgConnection,
    scope: Scope,
    boards: &[i64],
) -> WebResult<BTreeMap<i64, Vec<Value>>> {
    let rows: Vec<BoardList> = sqlx::query_as(&format!(
        "{SELECT} WHERE (x.project_id=$1 OR x.group_id=$2) AND x.board_id=ANY($3)
                    AND l.id IS NOT NULL ORDER BY x.board_id,x.position,x.id"
    ))
    .bind(scope.project())
    .bind(scope.group())
    .bind(boards)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    let mut by_board = BTreeMap::<i64, Vec<Value>>::new();
    for row in rows {
        by_board.entry(row.board_id).or_default().push(row.json());
    }
    Ok(by_board)
}

async fn one(db: &mut PgConnection, board: i64, list: i64) -> WebResult<BoardList> {
    sqlx::query_as(&format!(
        "{SELECT} WHERE x.board_id=$1 AND x.id=$2 AND l.id IS NOT NULL"
    ))
    .bind(board)
    .bind(list)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(super::board_missing)
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    OriginalUri(uri): OriginalUri,
    Path((id, board_id)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = pagination.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let (scope, _) = reader(&mut tx, &actor, &id, parent).await?;
    super::find(&mut tx, scope, board_id)
        .await?
        .ok_or_else(super::board_missing)?;
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM ({SELECT}
        WHERE x.board_id=$1 AND l.id IS NOT NULL) lists"
    ))
    .bind(board_id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<BoardList> = sqlx::query_as(&format!(
        "{SELECT} WHERE x.board_id=$1 AND l.id IS NOT NULL ORDER BY x.position,x.id LIMIT $2 OFFSET $3"
    )).bind(board_id).bind(i64::from(page.size)).bind(page.offset() as i64)
    .fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter().map(BoardList::json).collect::<Vec<_>>(),
        total as u64,
    )
}

async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    Path((id, board_id, list_id)): Path<(String, i64, i64)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let (scope, _) = reader(&mut tx, &actor, &id, parent).await?;
    super::find(&mut tx, scope, board_id)
        .await?
        .ok_or_else(super::board_missing)?;
    let row = one(&mut tx, board_id, list_id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.json()))
}

#[derive(Deserialize)]
struct NewList {
    label_id: Option<i64>,
}

fn list_error(reason: &str) -> Response {
    (
        StatusCode::BAD_REQUEST,
        Json(json!({"message":{"error":reason}})),
    )
        .into_response()
}

// Serialize allocation, positional changes and deletion on the owning board.
pub(in crate::v4) async fn lock_board(
    db: &mut PgConnection,
    scope: Scope,
    board: i64,
) -> WebResult<()> {
    sqlx::query(
        "SELECT id FROM project_boards WHERE (project_id=$1 OR group_id=$2) AND id=$3 FOR UPDATE",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(board)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok(())
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    Path((id, board_id)): Path<(String, i64)>,
    Input(input): Input<NewList>,
) -> WebResult<Response> {
    let (scope, _, mut tx) = writer(&app, &headers, &id, parent).await?;
    let Some(label_id) = input.label_id else {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"label_id is missing"})),
        )
            .into_response());
    };
    lock_board(&mut tx, scope, board_id).await?;
    let id = match insert(&mut tx, scope, board_id, label_id).await? {
        Ok(id) => id,
        Err(reason) => return Ok(list_error(reason)),
    };
    let row = one(&mut tx, board_id, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(row.json())).into_response())
}

// Caller holds a row lock on the board for all positional changes.
pub(in crate::v4) async fn insert(
    db: &mut PgConnection,
    scope: Scope,
    board_id: i64,
    label_id: i64,
) -> WebResult<Result<i64, &'static str>> {
    let visible = sqlx::query("SELECT l.id FROM project_labels l WHERE l.id=$3 AND NOT l.archived AND
        (forge_planning_scope($1,l.project_id,l.group_id) OR EXISTS(
          SELECT FROM namespaces n WHERE n.id=$2 AND n.traversal_ids @> ARRAY[l.group_id])) FOR KEY SHARE")
        .bind(scope.project()).bind(scope.group()).bind(label_id)
        .fetch_optional(&mut *db).await.map_err(internal)?.is_some();
    if !visible {
        return Ok(Err("Label not found"));
    }
    let id: Option<i64> = sqlx::query_scalar(
        "INSERT INTO project_board_lists(project_id,group_id,board_id,label_id,position)
         SELECT $1,$2,$3,$4,coalesce(max(position)+1,0) FROM project_board_lists WHERE board_id=$3
         ON CONFLICT(board_id,label_id) DO NOTHING RETURNING id",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(board_id)
    .bind(label_id)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?;
    let Some(id) = id else {
        return Ok(Err("Label has already been taken"));
    };
    Ok(Ok(id))
}

#[derive(Deserialize)]
struct MoveList {
    position: Option<i64>,
}

async fn move_list(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    Path((id, board_id, list_id)): Path<(String, i64, i64)>,
    Input(input): Input<MoveList>,
) -> WebResult<Response> {
    let (scope, _, mut tx) = writer(&app, &headers, &id, parent).await?;
    let Some(position) = input.position else {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"position is missing"})),
        )
            .into_response());
    };
    lock_board(&mut tx, scope, board_id).await?;
    if !reorder(&mut tx, board_id, list_id, position).await? {
        return Ok(list_error("List could not be moved!"));
    }
    let row = one(&mut tx, board_id, list_id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.json()).into_response())
}

pub(in crate::v4) async fn reorder(
    db: &mut PgConnection,
    board_id: i64,
    list_id: i64,
    position: i64,
) -> WebResult<bool> {
    let (previous,last): (i64,i64) = sqlx::query_as(
        "SELECT x.position,(SELECT max(y.position) FROM project_board_lists y WHERE y.board_id=x.board_id)
         FROM project_board_lists x WHERE x.board_id=$1 AND x.id=$2 AND x.kind='label'",
    ).bind(board_id).bind(list_id).fetch_optional(&mut *db).await.map_err(internal)?.ok_or_else(missing)?;
    if position == previous || !(0..=last).contains(&position) {
        return Ok(false);
    }
    sqlx::query(
        "UPDATE project_board_lists
       SET position=CASE WHEN id=$2 THEN $3 WHEN position<$4 THEN position+1 ELSE position-1 END
       WHERE board_id=$1 AND position BETWEEN least($3::bigint,$4::bigint) AND greatest($3,$4)",
    )
    .bind(board_id)
    .bind(list_id)
    .bind(position)
    .bind(previous)
    .execute(&mut *db)
    .await
    .map_err(internal)?;
    Ok(true)
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(parent): Extension<Parent>,
    Path((id, board_id, list_id)): Path<(String, i64, i64)>,
) -> WebResult<StatusCode> {
    let (scope, _, mut tx) = writer(&app, &headers, &id, parent).await?;
    lock_board(&mut tx, scope, board_id).await?;
    delete(&mut tx, board_id, list_id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(in crate::v4) async fn delete(
    db: &mut PgConnection,
    board_id: i64,
    list_id: i64,
) -> WebResult<()> {
    let position: i64 = sqlx::query_scalar(
        "DELETE FROM project_board_lists WHERE board_id=$1 AND id=$2 AND kind='label' RETURNING position",
    ).bind(board_id).bind(list_id).fetch_optional(&mut *db).await.map_err(internal)?.ok_or_else(missing)?;
    sqlx::query(
        "UPDATE project_board_lists SET position=position-1 WHERE board_id=$1 AND position>$2",
    )
    .bind(board_id)
    .bind(position)
    .execute(&mut *db)
    .await
    .map_err(internal)?;
    Ok(())
}
