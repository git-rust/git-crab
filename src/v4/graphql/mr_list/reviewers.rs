//! CE's reviewer sidebar sends APPEND and REMOVE for individual users,
//! and REPLACE with an empty list for the Unassign action.
use super::super::{ApiRequest, DENIED, graphql_error};
use crate::{
    access::{Permission, WebResult, authenticated_v4, internal, lock_token, missing},
    push_access, reviews,
    v4::{lifecycle, merge_request_access, merge_requests, repository_for, reviewers::ReviewerIds},
};
use async_graphql::{Context, Enum, Error, ID, InputObject, Result, SimpleObject};

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(in crate::v4::graphql) enum MutationOperationMode {
    Replace,
    Remove,
    Append,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestSetReviewersInput {
    project_path: ID,
    iid: String,
    reviewer_usernames: Vec<String>,
    operation_mode: Option<MutationOperationMode>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct MergeRequestSetReviewersPayload {
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn set(
    ctx: &Context<'_>,
    input: MergeRequestSetReviewersInput,
) -> Result<MergeRequestSetReviewersPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let iid = input
        .iid
        .parse::<i64>()
        .ok()
        .filter(|n| *n > 0)
        .ok_or_else(|| Error::new(DENIED))?;
    let errors = apply(request, &input, iid).await.map_err(graphql_error)?;
    Ok(MergeRequestSetReviewersPayload {
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

async fn apply(
    request: &ApiRequest,
    input: &MergeRequestSetReviewersInput,
    iid: i64,
) -> WebResult<Vec<String>> {
    let app = &request.app;
    let (actor, digest) = authenticated_v4(&app.db, &request.headers).await?;
    let (project, repo) = repository_for(app, actor, input.project_path.as_str()).await?;
    let row = merge_requests::find_row(app, project.id, iid).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let role = push_access::lock_membership(&mut tx, repo.id, &repo.actor, repo.permission).await?;
    if role < Permission::Write
        || !merge_request_access::existing_access(&mut tx, repo.id, &repo.actor).await?
    {
        return Err(missing());
    }
    lifecycle::writable(&mut tx, repo.id).await?;
    lock_token(&mut tx, &repo.actor, &digest).await?;
    reviews::lock_review(&mut tx, repo.id, row.id).await?;
    let current: Option<String> = sqlx::query_scalar(
        "SELECT username FROM review_reviewers WHERE project_id=$1 AND review_iid=$2",
    )
    .bind(repo.id)
    .bind(iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let next = match input
        .operation_mode
        .unwrap_or(MutationOperationMode::Replace)
    {
        MutationOperationMode::Remove => {
            if !current
                .as_ref()
                .is_some_and(|user| input.reviewer_usernames.contains(user))
            {
                return Ok(Vec::new());
            }
            None
        }
        MutationOperationMode::Append if input.reviewer_usernames.is_empty() => {
            return Ok(Vec::new());
        }
        _ => input.reviewer_usernames.first(),
    };
    if next == current.as_ref() {
        return Ok(Vec::new());
    }
    let id = if let Some(username) = next {
        let id: Option<i64> = sqlx::query_scalar(
            "SELECT api_id FROM accounts WHERE username=$1 AND NOT blocked
            AND EXISTS (SELECT FROM forge_readable_projects($1) WHERE id=$2) FOR NO KEY UPDATE",
        )
        .bind(username)
        .bind(repo.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?;
        let Some(id) = id else {
            return Ok(vec![
                "Cannot assign this reviewer to the merge request.".into(),
            ]);
        };
        id
    } else {
        0
    };
    let before = reviews::webhook::before(app, &mut tx, &repo, row.id).await?;
    ReviewerIds::Number(id)
        .apply(&mut tx, repo.id, iid, &repo.actor)
        .await?;
    sqlx::query("UPDATE reviews SET updated_at=greatest(updated_at,clock_timestamp()),updated_by_id=(SELECT api_id FROM accounts WHERE username=$2) WHERE id=$1")
        .bind(row.id).bind(&repo.actor).execute(&mut *tx).await.map_err(internal)?;
    if let Some(before) = before {
        reviews::webhook::enqueue(
            app,
            &mut tx,
            &repo,
            row.id,
            &repo.actor,
            reviews::webhook::Change::Update(before),
        )
        .await?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(Vec::new())
}
