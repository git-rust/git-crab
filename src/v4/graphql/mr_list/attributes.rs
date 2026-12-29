use super::{
    ApiRequest, MergeRequestObject, ProjectObject, graphql_error, reviewers::MutationOperationMode,
};
use crate::{
    access::{Permission, internal},
    v4::{
        graphql::{DENIED, work_items::create::global_id},
        input::NestedInput,
        labels, members, merge_requests, repository_for,
    },
};
use async_graphql::{
    Context, Error, ID, InputObject, MaybeUndefined, NewType, Result, SimpleObject,
};
use axum::extract::{Path, State};

#[derive(InputObject)]
struct MergeRequestTarget {
    project_path: ID,
    iid: String,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestSetAssigneesInput {
    #[graphql(flatten)]
    target: MergeRequestTarget,
    assignee_usernames: Vec<String>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestSetLabelsInput {
    #[graphql(flatten)]
    target: MergeRequestTarget,
    label_ids: Vec<ID>,
    operation_mode: Option<MutationOperationMode>,
}

#[derive(NewType)]
#[graphql(name = "MilestoneID")]
struct MilestoneId(ID);

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestSetMilestoneInput {
    #[graphql(flatten)]
    target: MergeRequestTarget,
    milestone_id: MaybeUndefined<MilestoneId>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct MergeRequestPayload {
    merge_request: Option<Box<MergeRequestObject>>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn assignees(
    ctx: &Context<'_>,
    input: MergeRequestSetAssigneesInput,
) -> Result<MergeRequestPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let id = match input.assignee_usernames.as_slice() {
        [] => 0,
        [name] => {
            sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1 AND NOT blocked")
                .bind(name)
                .fetch_optional(&request.app.db)
                .await
                .map_err(|error| graphql_error(internal(error)))?
                .ok_or_else(|| Error::new(DENIED))?
        }
        _ => return Err(Error::new("Only one assignee is supported")),
    };
    let mut change = merge_requests::Change::default();
    change.metadata.assignment = members::Assignment::single(Some(id));
    update(ctx, input.target, change).await
}

pub(in crate::v4::graphql) async fn labels(
    ctx: &Context<'_>,
    input: MergeRequestSetLabelsInput,
) -> Result<MergeRequestPayload> {
    if input.label_ids.len() > 100 {
        return Err(Error::new("At most 100 labels are allowed"));
    }
    let ids = input
        .label_ids
        .iter()
        .map(|id| global_id(id, &["ProjectLabel", "GroupLabel", "Label"]))
        .collect::<Result<_>>()?;
    let mut change = merge_requests::Change::default();
    let destination = match input
        .operation_mode
        .unwrap_or(MutationOperationMode::Replace)
    {
        MutationOperationMode::Replace => &mut change.metadata.labels.labels,
        MutationOperationMode::Append => &mut change.metadata.labels.add_labels,
        MutationOperationMode::Remove => &mut change.metadata.labels.remove_labels,
    };
    *destination = Some(labels::Names::Ids(ids));
    update(ctx, input.target, change).await
}

pub(in crate::v4::graphql) async fn milestone(
    ctx: &Context<'_>,
    input: MergeRequestSetMilestoneInput,
) -> Result<MergeRequestPayload> {
    let id = match input.milestone_id {
        MaybeUndefined::Value(id) => global_id(&id.0, &["Milestone"])?,
        MaybeUndefined::Null => 0,
        MaybeUndefined::Undefined => return Err(Error::new("Specify milestoneId")),
    };
    let mut change = merge_requests::Change::default();
    change.milestone_id = Some(id);
    update(ctx, input.target, change).await
}

async fn update(
    ctx: &Context<'_>,
    target: MergeRequestTarget,
    change: merge_requests::Change,
) -> Result<MergeRequestPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let iid = target
        .iid
        .parse::<i64>()
        .ok()
        .filter(|n| *n > 0)
        .ok_or_else(|| Error::new(DENIED))?;
    let (project, repo) = repository_for(&request.app, request.actor.clone(), &target.project_path)
        .await
        .map_err(graphql_error)?;
    if repo.permission < Permission::Write {
        return Err(Error::new(DENIED));
    }
    let _ = merge_requests::edit(
        State(request.app.clone()),
        request.headers.clone(),
        Path((project.api_id.to_string(), iid)),
        NestedInput(change),
    )
    .await
    .map_err(|error| match error {
        merge_requests::EditError::Other(error) => graphql_error(error),
        _ => Error::new("Unable to update merge request"),
    })?;
    let project = ProjectObject::new(project);
    let merge_request = super::by_iid(ctx, &project, &target.iid)
        .await?
        .map(Box::new);
    Ok(MergeRequestPayload {
        merge_request,
        errors: vec![],
        client_mutation_id: target.client_mutation_id,
    })
}
