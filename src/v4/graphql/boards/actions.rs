//! CE's global board and list IDs are resolved to a parent before using the
//! same permission checks, transactions and row locks as the v4 board API.
use super::{
    ApiRequest, BoardId, BoardObject, Context, Result, Scope, graphql_error, internal,
    label_lists::{ListId, ListObject, cards::CardFilters},
    storage,
};
use crate::{
    access::{WebResult, authenticated_v4, lock_token, missing},
    v4::{
        boards::{Parent, lists},
        graphql::DENIED,
        issues,
    },
};
use async_graphql::{
    Error, InputObject, InputValueError, InputValueResult, Scalar, ScalarType, SimpleObject, Value,
};
use sqlx::{PgConnection, Postgres, Transaction};

struct Target {
    board: i64,
    path: String,
    parent: Parent,
}

impl Target {
    async fn lookup(db: &sqlx::PgPool, board: Option<i64>, list: Option<i64>) -> WebResult<Self> {
        let (board, path, group): (i64, String, bool) = sqlx::query_as(
            "SELECT b.id, coalesce(p.owner||'/'||p.name,g.full_path), b.group_id IS NOT NULL
             FROM project_boards b
             LEFT JOIN forge_projects p ON p.id=b.project_id
             LEFT JOIN namespaces g ON g.id=b.group_id
             WHERE b.id=coalesce($1,(SELECT board_id FROM project_board_lists WHERE id=$2))",
        )
        .bind(board)
        .bind(list)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        Ok(Self {
            board,
            path,
            parent: if group {
                Parent::Group
            } else {
                Parent::Project
            },
        })
    }

    async fn write(&self, req: &ApiRequest) -> WebResult<(Scope, Transaction<'static, Postgres>)> {
        let (scope, _, mut tx) =
            storage::writer(&req.app, &req.headers, &self.path, self.parent).await?;
        lists::lock_board(&mut tx, scope, self.board).await?;
        Ok((scope, tx))
    }

    async fn read(&self, db: &mut PgConnection, actor: &str) -> WebResult<()> {
        let (scope, _) = storage::reader(db, actor, &self.path, self.parent).await?;
        storage::find(db, scope, self.board)
            .await?
            .ok_or_else(missing)?;
        Ok(())
    }
}

async fn read_list(
    db: &mut PgConnection,
    actor: &str,
    board: i64,
    id: i64,
    filters: Option<CardFilters>,
) -> WebResult<ListObject> {
    let row = sqlx::query_as(&format!(
        "{} WHERE x.board_id=$1 AND x.id=$2 AND {}",
        lists::SELECT,
        lists::VISIBLE
    ))
    .bind(board)
    .bind(id)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let collapsed = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM collapsed_board_lists WHERE username=$1 AND list_id=$2)",
    )
    .bind(actor)
    .bind(id)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    Ok(ListObject::new(board, row, filters, collapsed))
}

pub(in crate::v4::graphql) async fn detail(
    ctx: &Context<'_>,
    id: ListId,
    filters: Option<CardFilters>,
) -> Result<Option<ListObject>> {
    let req = ctx.data::<ApiRequest>()?;
    let result = async {
        let target = Target::lookup(&req.app.db, None, Some(id.0)).await?;
        let mut tx = issues::snapshot(&req.app.db).await?;
        target.read(&mut tx, &req.actor).await?;
        let list = read_list(&mut tx, &req.actor, target.board, id.0, filters).await?;
        tx.commit().await.map_err(internal)?;
        Ok(list)
    }
    .await;
    match result {
        Ok(list) => Ok(Some(list)),
        Err(crate::access::WebError(
            axum::http::StatusCode::NOT_FOUND
            | axum::http::StatusCode::FORBIDDEN
            | axum::http::StatusCode::UNAUTHORIZED,
            _,
        )) => Ok(None),
        Err(error) => Err(graphql_error(error)),
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct UpdateBoardInput {
    id: BoardId,
    name: Option<String>,
    hide_backlog_list: Option<bool>,
    hide_closed_list: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct DestroyBoardInput {
    id: BoardId,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct BoardPayload {
    board: Option<BoardObject>,
    errors: Vec<&'static str>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn update_board(
    ctx: &Context<'_>,
    input: UpdateBoardInput,
) -> Result<BoardPayload> {
    let req = ctx.data::<ApiRequest>()?;
    let target = Target::lookup(&req.app.db, Some(input.id.0), None)
        .await
        .map_err(graphql_error)?;
    let (scope, mut tx) = target.write(req).await.map_err(graphql_error)?;
    if let Some(reason) = input.name.as_deref().and_then(storage::invalid_name) {
        return Ok(BoardPayload {
            board: None,
            errors: vec![reason],
            client_mutation_id: input.client_mutation_id,
        });
    }
    let changes = storage::Update {
        name: input.name,
        hide_backlog_list: input.hide_backlog_list,
        hide_closed_list: input.hide_closed_list,
    };
    let row = storage::edit(&mut tx, scope, target.board, changes)
        .await
        .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(BoardPayload {
        board: Some(BoardObject::new(row)),
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(in crate::v4::graphql) async fn destroy_board(
    ctx: &Context<'_>,
    input: DestroyBoardInput,
) -> Result<BoardPayload> {
    let req = ctx.data::<ApiRequest>()?;
    let target = Target::lookup(&req.app.db, Some(input.id.0), None)
        .await
        .map_err(graphql_error)?;
    if !matches!(target.parent, Parent::Project) {
        return Err(Error::new(DENIED));
    }
    let (scope, mut tx) = target.write(req).await.map_err(graphql_error)?;
    storage::delete(&mut tx, scope, target.board)
        .await
        .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(BoardPayload {
        board: None,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(in crate::v4::graphql) struct LabelId(i64, &'static str);
#[Scalar(name = "LabelID")]
impl ScalarType for LabelId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        let invalid = || InputValueError::custom("Invalid Label global ID");
        let (model, key) = value
            .strip_prefix("gid://gitlab/")
            .and_then(|raw| raw.split_once('/'))
            .ok_or_else(invalid)?;
        let model = ["GroupLabel", "ProjectLabel", "Label"]
            .into_iter()
            .find(|kind| *kind == model)
            .ok_or_else(invalid)?;
        let id = key.parse().ok().filter(|n| *n > 0).ok_or_else(invalid)?;
        Ok(Self(id, model))
    }
    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/{}/{}", self.1, self.0))
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct BoardListCreateInput {
    board_id: BoardId,
    label_id: Option<LabelId>,
    backlog: Option<bool>,
    position: Option<i32>,
    client_mutation_id: Option<String>,
}
#[derive(InputObject)]
pub(in crate::v4::graphql) struct DestroyBoardListInput {
    list_id: ListId,
    client_mutation_id: Option<String>,
}
#[derive(InputObject)]
pub(in crate::v4::graphql) struct UpdateBoardListInput {
    list_id: ListId,
    position: Option<i32>,
    collapsed: Option<bool>,
    client_mutation_id: Option<String>,
}
#[derive(SimpleObject, Default)]
pub(in crate::v4::graphql) struct BoardListPayload {
    list: Option<ListObject>,
    errors: Vec<&'static str>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn create_list(
    ctx: &Context<'_>,
    input: BoardListCreateInput,
) -> Result<BoardListPayload> {
    let req = ctx.data::<ApiRequest>()?;
    let board = input.board_id.0;
    let target = Target::lookup(&req.app.db, Some(board), None)
        .await
        .map_err(graphql_error)?;
    let (scope, mut tx) = target.write(req).await.map_err(graphql_error)?;
    let mut payload = BoardListPayload {
        client_mutation_id: input.client_mutation_id,
        ..Default::default()
    };
    let id = if let Some(label) = input.label_id {
        let id = match lists::insert(&mut tx, scope, board, label.0)
            .await
            .map_err(graphql_error)?
        {
            Ok(id) => id,
            Err(reason) => {
                payload.errors.push(reason);
                return Ok(payload);
            }
        };
        if let Some(position) = input.position.filter(|v| *v >= 0) {
            lists::reorder(&mut tx, board, id, i64::from(position))
                .await
                .map_err(graphql_error)?;
        }
        id
    } else if input.backlog == Some(true) {
        sqlx::query("UPDATE project_boards SET hide_backlog_list=false WHERE id=$1")
            .bind(board)
            .execute(&mut *tx)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        sqlx::query_scalar(
            "SELECT id FROM project_board_lists WHERE board_id=$1 AND kind='backlog'",
        )
        .bind(board)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?
    } else {
        payload.errors.push("Choose a label for this list.");
        return Ok(payload);
    };
    payload.list = Some(
        read_list(&mut tx, &req.actor, board, id, None)
            .await
            .map_err(graphql_error)?,
    );
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(payload)
}

pub(in crate::v4::graphql) async fn update_list(
    ctx: &Context<'_>,
    input: UpdateBoardListInput,
) -> Result<BoardListPayload> {
    let req = ctx.data::<ApiRequest>()?;
    let id = input.list_id.0;
    let target = Target::lookup(&req.app.db, None, Some(id))
        .await
        .map_err(graphql_error)?;
    let mut payload = BoardListPayload {
        client_mutation_id: input.client_mutation_id,
        ..Default::default()
    };
    let mut tx = if let Some(position) = input.position {
        let (_, mut tx) = target.write(req).await.map_err(graphql_error)?;
        // CE succeeds if either the personal preference or position is updated.
        if !lists::reorder(&mut tx, target.board, id, i64::from(position))
            .await
            .map_err(graphql_error)?
            && input.collapsed.is_none()
        {
            payload.errors.push("List could not be moved!");
            return Ok(payload);
        }
        tx
    } else {
        // Collapse is a personal preference. Readers need no board admin role.
        let (actor, token) = authenticated_v4(&req.app.db, &req.headers)
            .await
            .map_err(graphql_error)?;
        let mut tx = req
            .app
            .db
            .begin()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        target.read(&mut tx, &actor).await.map_err(graphql_error)?;
        lock_token(&mut tx, &actor, &token)
            .await
            .map_err(graphql_error)?;
        tx
    };
    if let Some(collapsed) = input.collapsed {
        let sql = if collapsed {
            "INSERT INTO collapsed_board_lists(username,list_id) VALUES($1,$2) ON CONFLICT DO NOTHING"
        } else {
            "DELETE FROM collapsed_board_lists WHERE username=$1 AND list_id=$2"
        };
        sqlx::query(sql)
            .bind(&req.actor)
            .bind(id)
            .execute(&mut *tx)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
    }
    payload.list = Some(
        read_list(&mut tx, &req.actor, target.board, id, None)
            .await
            .map_err(graphql_error)?,
    );
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(payload)
}

pub(in crate::v4::graphql) async fn destroy_list(
    ctx: &Context<'_>,
    input: DestroyBoardListInput,
) -> Result<BoardListPayload> {
    let req = ctx.data::<ApiRequest>()?;
    let id = input.list_id.0;
    let target = Target::lookup(&req.app.db, None, Some(id))
        .await
        .map_err(graphql_error)?;
    let (_, mut tx) = target.write(req).await.map_err(graphql_error)?;
    lists::delete(&mut tx, target.board, id)
        .await
        .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(BoardListPayload {
        client_mutation_id: input.client_mutation_id,
        ..Default::default()
    })
}
