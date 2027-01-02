use super::super::super::BoardId;
use super::{BOARD_VISIBLE, Card, card_query, graphql_error, internal, stored_card};
use crate::{
    access::{authenticated_v4, lock_token, missing},
    v4::{
        boards::lists::{BoardList, SELECT, VISIBLE, lock_board},
        graphql::ApiRequest,
        group_planning::Scope,
        issues::{self, Context as IssueContext, forbidden},
        labels,
    },
};
use async_graphql::{Context, Error, ID, InputObject, Result, SimpleObject};
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(InputObject)]
#[graphql(name = "IssueMoveListInput")]
pub(in crate::v4::graphql) struct MoveInput {
    board_id: BoardId,
    project_path: ID,
    iid: String,
    from_list_id: Option<ID>,
    to_list_id: Option<ID>,
    move_before_id: Option<ID>,
    move_after_id: Option<ID>,
    position_in_list: Option<i32>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
#[graphql(name = "IssueMoveListPayload")]
pub(in crate::v4::graphql) struct MovePayload {
    issue: Option<Card>,
    errors: Vec<&'static str>,
    client_mutation_id: Option<String>,
}

fn id(value: &ID, prefix: &str) -> Result<i64> {
    value
        .strip_prefix(prefix)
        .unwrap_or(value.as_str())
        .parse::<i64>()
        .ok()
        .filter(|id| *id > 0)
        .ok_or_else(|| Error::new("Invalid board resource ID"))
}

async fn ordered(db: &mut PgConnection, actor: &str, board: i64, list: i64) -> Result<Vec<i64>> {
    let mut query = card_query("i.id", actor, board, list);
    query.push(" ORDER BY pos.position NULLS LAST,i.iid,i.id");
    query
        .build_query_scalar()
        .fetch_all(db)
        .await
        .map_err(|error| graphql_error(internal(error)))
}

pub(in crate::v4::graphql) async fn move_card(
    ctx: &Context<'_>,
    input: MoveInput,
) -> Result<MovePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (actor, token) = authenticated_v4(&request.app.db, &request.headers)
        .await
        .map_err(graphql_error)?;
    let issue_ctx = IssueContext::issue_member_for(&request.app, actor, &input.project_path)
        .await
        .map_err(graphql_error)?;
    if issue_ctx
        .project
        .direct_level
        .max(issue_ctx.project.group_level)
        .unwrap_or_default()
        < 15
    {
        return Err(graphql_error(forbidden()));
    }
    let iid = input
        .iid
        .parse::<i64>()
        .ok()
        .filter(|iid| *iid > 0)
        .ok_or_else(|| Error::new("Invalid issue IID"))?;
    let board = input.board_id.0;
    let before = input
        .move_before_id
        .as_ref()
        .map(|value| id(value, "gid://gitlab/Issue/"))
        .transpose()?;
    let after = input
        .move_after_id
        .as_ref()
        .map(|value| id(value, "gid://gitlab/Issue/"))
        .transpose()?;
    if input.position_in_list.is_some_and(|position| position < -1)
        || (input.position_in_list.is_some() && (before.is_some() || after.is_some()))
    {
        return Err(Error::new("Invalid position for board move"));
    }
    let from = input
        .from_list_id
        .as_ref()
        .map(|value| id(value, "gid://gitlab/List/"))
        .transpose()?;
    let to = input
        .to_list_id
        .as_ref()
        .map(|value| id(value, "gid://gitlab/List/"))
        .transpose()?;
    let (Some(from), Some(to)) = (from, to) else {
        return Err(Error::new("Both fromListId and toListId are required"));
    };
    let mut tx = request
        .app
        .db
        .begin()
        .await
        .map_err(|error| graphql_error(internal(error)))?;
    issue_ctx
        .lock_issue_membership(&mut tx)
        .await
        .map_err(graphql_error)?;
    let project = issue_ctx.project.id;
    labels::lock(&mut tx, project)
        .await
        .map_err(graphql_error)?;
    let (issue, closed): (i64, bool) = sqlx::query_as(
        "SELECT id,is_closed FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE",
    )
    .bind(project)
    .bind(iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(|error| graphql_error(internal(error)))?
    .ok_or_else(|| graphql_error(missing()))?;
    issue_ctx
        .readable_issue_id(&mut tx, iid)
        .await
        .map_err(graphql_error)?;
    lock_token(&mut tx, &issue_ctx.actor, &token)
        .await
        .map_err(graphql_error)?;
    let row: (Option<Uuid>,Option<i64>) = sqlx::query_as(&format!(
        "SELECT board.project_id,board.group_id FROM project_boards board
         WHERE board.id=$2 AND (board.project_id=$3 OR forge_project_in_group($3,board.group_id)) AND {BOARD_VISIBLE}"
    )).bind(&issue_ctx.actor).bind(board).bind(project).fetch_optional(&mut *tx)
       .await.map_err(|error|graphql_error(internal(error)))?.ok_or_else(||graphql_error(missing()))?;
    let scope = row.1.map_or(Scope::Project(project), Scope::Group);
    lock_board(&mut tx, scope, board)
        .await
        .map_err(graphql_error)?;
    let lists: Vec<BoardList> = sqlx::query_as(&format!(
        "{SELECT} WHERE x.board_id=$1 AND x.id=ANY($2) AND {VISIBLE}"
    ))
    .bind(board)
    .bind(&[from, to][..])
    .fetch_all(&mut *tx)
    .await
    .map_err(|error| graphql_error(internal(error)))?;
    let source = lists.iter().find(|list| list.id == from);
    let destination = lists.iter().find(|list| list.id == to);
    let mut payload = MovePayload {
        issue: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    };
    let (Some(source), Some(destination)) = (source, destination) else {
        payload.errors.push(
            "Item could not be moved. Check the list IDs and your permissions on this board.",
        );
        return Ok(payload);
    };
    let mut source_cards = card_query("EXISTS(SELECT 1)", &issue_ctx.actor, board, from);
    source_cards.push(" AND i.id=").push_bind(issue);
    if source_cards
        .build_query_scalar::<bool>()
        .fetch_optional(&mut *tx)
        .await
        .map_err(|error| graphql_error(internal(error)))?
        .is_none()
    {
        payload.errors.push(
            "Item could not be moved. Check the list IDs and your permissions on this board.",
        );
        return Ok(payload);
    }
    if from != to {
        let removed = if destination.kind == "label" {
            source.label_id.into_iter().collect::<Vec<_>>()
        } else {
            sqlx::query_scalar("SELECT label_id FROM project_board_lists WHERE board_id=$1 AND label_id IS NOT NULL")
                .bind(board).fetch_all(&mut *tx).await.map_err(|error|graphql_error(internal(error)))?
        };
        let close = destination.kind == "closed" || (closed && source.kind != "closed");
        issues::move_on_board(
            &request.app,
            &mut tx,
            &issue_ctx,
            iid,
            &removed,
            destination.label_id,
            close,
        )
        .await
        .map_err(graphql_error)?;
    }
    let mut cards = ordered(&mut tx, &issue_ctx.actor, board, to).await?;
    cards.retain(|card| *card != issue);
    let index = if let Some(anchor) = before.or(after) {
        let index = cards
            .iter()
            .position(|card| *card == anchor)
            .ok_or_else(|| Error::new("The neighboring card is outside this list"))?;
        index + usize::from(before.is_some())
    } else {
        input
            .position_in_list
            .filter(|position| *position >= 0)
            .map_or(cards.len(), |position| (position as usize).min(cards.len()))
    };
    cards.insert(index, issue);
    sqlx::query("INSERT INTO board_issue_positions(board_id,issue_id,position)
        SELECT $1,id,((rank-1)*1024)+257 FROM unnest($2::bigint[]) WITH ORDINALITY AS ordered(id,rank)
        ON CONFLICT(board_id,issue_id) DO UPDATE SET position=excluded.position")
        .bind(board).bind(&cards).execute(&mut *tx).await.map_err(|error|graphql_error(internal(error)))?;
    payload.issue = stored_card(&mut tx, &request.app, &issue_ctx.actor, board, issue).await?;
    tx.commit()
        .await
        .map_err(|error| graphql_error(internal(error)))?;
    Ok(payload)
}
