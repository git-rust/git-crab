//! Reuse repository write authorization, protected-tag policies and receive hooks.
use super::{ApiRequest, Context, ID, InputObject, Result, SimpleObject, graphql_error};
use crate::v4::{input::Input, refs::write};
use axum::extract::{Path, State};

#[derive(InputObject)]
pub(super) struct TagCreateInput {
    project_path: ID,
    name: String,
    #[graphql(name = "ref")]
    source: String,
    message: Option<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(super) struct TagDeleteInput {
    project_path: ID,
    name: String,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct TagCreatePayload {
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct TagDeletePayload {
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn create(ctx: &Context<'_>, input: TagCreateInput) -> Result<TagCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let result = write::create_tag(
        State(request.app.clone()),
        request.headers.clone(),
        Path(input.project_path.0),
        Input(write::NewTag {
            tag_name: input.name,
            source: input.source,
            message: input.message,
        }),
    )
    .await;
    Ok(TagCreatePayload {
        errors: result
            .err()
            .map(|error| graphql_error(error).message)
            .into_iter()
            .collect(),
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn delete(ctx: &Context<'_>, input: TagDeleteInput) -> Result<TagDeletePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let result = write::delete_tag(
        State(request.app.clone()),
        request.headers.clone(),
        Path((input.project_path.0, input.name)),
    )
    .await;
    Ok(TagDeletePayload {
        errors: result
            .err()
            .map(|error| graphql_error(error).message)
            .into_iter()
            .collect(),
        client_mutation_id: input.client_mutation_id,
    })
}
