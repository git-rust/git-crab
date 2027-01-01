use super::{
    ApiRequest, CiInputsInput, DENIED, graphql_error, internal, pipeline_launch::CiVariableInput,
    pipeline_needs,
};
use crate::{
    ci::job_inputs,
    v4::{job_play, pipeline_cancel, pipeline_retry, pipeline_variables},
};
use async_graphql::{
    Context, Error, InputObject, InputValueError, InputValueResult, Result, Scalar, ScalarType,
    SimpleObject, Value,
};
use axum::http::StatusCode;

const BUILD_ID_PREFIX: &str = "gid://gitlab/Ci::Build/";
const BRIDGE_ID_PREFIX: &str = "gid://gitlab/Ci::Bridge/";

struct BuildId(i64);

#[Scalar(name = "CiBuildID")]
impl ScalarType for BuildId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix(BUILD_ID_PREFIX)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid CI build global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{BUILD_ID_PREFIX}{}", self.0))
    }
}

struct ProcessableId {
    number: i64,
    bridge: bool,
}

#[Scalar(name = "CiProcessableID")]
impl ScalarType for ProcessableId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        let bridge = value.starts_with(BRIDGE_ID_PREFIX);
        let prefix = if bridge {
            BRIDGE_ID_PREFIX
        } else {
            BUILD_ID_PREFIX
        };
        value
            .strip_prefix(prefix)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(|number| Self { number, bridge })
            .ok_or_else(|| InputValueError::custom("Invalid CI job global ID"))
    }

    fn to_value(&self) -> Value {
        let prefix = if self.bridge {
            BRIDGE_ID_PREFIX
        } else {
            BUILD_ID_PREFIX
        };
        Value::String(format!("{prefix}{}", self.number))
    }
}

#[derive(InputObject)]
pub(super) struct JobPlayInput {
    id: ProcessableId,
    variables: Option<Vec<CiVariableInput>>,
    inputs: Option<Vec<CiInputsInput>>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct JobPlayPayload {
    job: Option<pipeline_needs::CiJob>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(super) struct JobRetryInput {
    id: ProcessableId,
    variables: Option<Vec<CiVariableInput>>,
    inputs: Option<Vec<CiInputsInput>>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct JobRetryPayload {
    job: Option<pipeline_needs::CiJob>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(super) struct JobUnscheduleInput {
    id: BuildId,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct JobUnschedulePayload {
    job: Option<pipeline_needs::CiJob>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

enum Action {
    Cancel,
    Play(Vec<pipeline_variables::Input>, job_inputs::Overrides),
    Retry(Vec<pipeline_variables::Input>, job_inputs::Overrides),
    Unschedule,
}

async fn perform(
    request: &ApiRequest,
    id: i64,
    bridge: bool,
    action: Action,
) -> Result<(Option<pipeline_needs::CiJob>, Vec<String>)> {
    let origin: Option<(uuid::Uuid, i64, String, String)> = sqlx::query_as(
        "SELECT p.id,p.api_id, '/'||p.owner||'/'||p.name, c.source FROM ci_jobs j
         JOIN ci_pipelines c ON c.id=j.pipeline_id JOIN forge_projects p ON p.id=c.project_id
         WHERE j.id=$1 AND (j.bridge_includes IS NOT NULL)=$2",
    )
    .bind(id)
    .bind(bridge)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let (project_id, api_id, path, source) = origin.ok_or_else(|| Error::new(DENIED))?;
    let project = api_id.to_string();
    let result = match action {
        Action::Cancel => pipeline_cancel::cancel(
            &request.app,
            &project,
            &request.headers,
            pipeline_cancel::Target::Job(id),
            false,
        )
        .await
        .map(|project| (project, id))
        .map_err(job_inputs::SetError::from),
        Action::Play(variables, inputs) => job_play::play_for(
            &request.app,
            &project,
            id,
            &request.headers,
            variables,
            inputs,
        )
        .await
        .map(|project| (project, id)),
        Action::Retry(variables, inputs) => pipeline_retry::retry_job(
            &request.app,
            &project,
            id,
            &request.headers,
            variables,
            inputs,
        )
        .await
        .map(|next| (project_id, next)),
        Action::Unschedule => job_play::unschedule(&request.app, &project, id, &request.headers)
            .await
            .map(|project| (project, id))
            .map_err(job_inputs::SetError::from),
    };
    match result {
        Ok((project, job)) => {
            let job = pipeline_needs::managed_job(request, project, job, path, source).await?;
            Ok((job, Vec::new()))
        }
        Err(job_inputs::SetError::Invalid(message)) => Ok((None, vec![message])),
        Err(job_inputs::SetError::Web(error))
            if matches!(
                error.0,
                StatusCode::BAD_REQUEST | StatusCode::UNPROCESSABLE_ENTITY
            ) =>
        {
            Ok((None, vec![error.1.into()]))
        }
        Err(job_inputs::SetError::Web(error)) if error.0.is_client_error() => {
            Err(Error::new(DENIED))
        }
        Err(job_inputs::SetError::Web(error)) => Err(graphql_error(error)),
    }
}

pub(super) async fn play(ctx: &Context<'_>, input: JobPlayInput) -> Result<JobPlayPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let variables = input
        .variables
        .unwrap_or_default()
        .into_iter()
        .map(Into::into)
        .collect();
    let (job, errors) = perform(
        request,
        input.id.number,
        input.id.bridge,
        Action::Play(variables, input_values(input.inputs)),
    )
    .await?;
    Ok(JobPlayPayload {
        job,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn retry(ctx: &Context<'_>, input: JobRetryInput) -> Result<JobRetryPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let variables = input
        .variables
        .unwrap_or_default()
        .into_iter()
        .map(Into::into)
        .collect();
    let (job, errors) = perform(
        request,
        input.id.number,
        input.id.bridge,
        Action::Retry(variables, input_values(input.inputs)),
    )
    .await?;
    Ok(JobRetryPayload {
        job,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

fn input_values(values: Option<Vec<CiInputsInput>>) -> job_inputs::Overrides {
    job_inputs::Overrides::graphql(
        values
            .unwrap_or_default()
            .into_iter()
            .map(|input| (input.name, input.value.0))
            .collect(),
    )
}

pub(super) async fn unschedule(
    ctx: &Context<'_>,
    input: JobUnscheduleInput,
) -> Result<JobUnschedulePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (job, errors) = perform(request, input.id.0, false, Action::Unschedule).await?;
    Ok(JobUnschedulePayload {
        job,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(InputObject)]
pub(super) struct JobCancelInput {
    id: BuildId,
}
#[derive(SimpleObject)]
pub(super) struct JobCancelPayload {
    job: Option<pipeline_needs::CiJob>,
    errors: Vec<String>,
}

pub(super) async fn cancel(ctx: &Context<'_>, input: JobCancelInput) -> Result<JobCancelPayload> {
    let (job, errors) =
        perform(ctx.data::<ApiRequest>()?, input.id.0, false, Action::Cancel).await?;
    Ok(JobCancelPayload { job, errors })
}
