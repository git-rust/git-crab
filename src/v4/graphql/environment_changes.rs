use super::{
    ApiRequest, AutoStopSetting, DENIED, DeploymentTier, EnvironmentId, EnvironmentObject,
    graphql_error,
};
use crate::{
    access::{Permission, WebResult, internal},
    v4::{
        Project,
        environments::{self, Changes, Environment},
    },
};
use async_graphql::{
    Context, Error, ID, InputObject, InputValueResult, MaybeUndefined, Result, Scalar, ScalarType,
    SimpleObject, Value,
};
use axum::http::StatusCode;

struct ClusterAgentId(i64);

#[Scalar(name = "ClustersAgentID")]
impl ScalarType for ClusterAgentId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(async_graphql::InputValueError::expected_type(value));
        };
        value
            .strip_prefix("gid://gitlab/Clusters::Agent/")
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| {
                async_graphql::InputValueError::custom("Invalid cluster agent global ID")
            })
    }

    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/Clusters::Agent/{}", self.0))
    }
}

#[derive(InputObject)]
struct EnvironmentFields {
    description: MaybeUndefined<String>,
    external_url: MaybeUndefined<String>,
    tier: Option<DeploymentTier>,
    auto_stop_setting: Option<AutoStopSetting>,
    cluster_agent_id: Option<ClusterAgentId>,
    kubernetes_namespace: Option<String>,
    flux_resource_path: Option<String>,
}

impl From<EnvironmentFields> for Changes {
    fn from(fields: EnvironmentFields) -> Self {
        fn change(value: MaybeUndefined<String>) -> Option<Option<String>> {
            match value {
                MaybeUndefined::Undefined => None,
                MaybeUndefined::Null => Some(None),
                MaybeUndefined::Value(value) => Some(Some(value)),
            }
        }
        Self {
            description: change(fields.description),
            external_url: change(fields.external_url),
            tier: fields.tier.map(|tier| {
                match tier {
                    DeploymentTier::Production => "production",
                    DeploymentTier::Staging => "staging",
                    DeploymentTier::Testing => "testing",
                    DeploymentTier::Development => "development",
                    DeploymentTier::Other => "other",
                }
                .to_owned()
            }),
            auto_stop_setting: fields.auto_stop_setting.map(|setting| {
                match setting {
                    AutoStopSetting::Always => "always",
                    AutoStopSetting::WithAction => "with_action",
                }
                .to_owned()
            }),
            cluster_agent_id: fields.cluster_agent_id.map(|agent| agent.0),
            kubernetes_namespace: fields.kubernetes_namespace,
            flux_resource_path: fields.flux_resource_path,
            ..Self::default()
        }
    }
}

#[derive(InputObject)]
pub(super) struct EnvironmentCreateInput {
    project_path: ID,
    name: String,
    #[graphql(flatten)]
    fields: EnvironmentFields,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(super) struct EnvironmentUpdateInput {
    id: EnvironmentId,
    #[graphql(flatten)]
    fields: EnvironmentFields,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct EnvironmentCreatePayload {
    environment: Option<EnvironmentObject>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct EnvironmentUpdatePayload {
    environment: Option<EnvironmentObject>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

fn payload(
    project: &Project,
    result: WebResult<Environment>,
) -> Result<(Option<EnvironmentObject>, Vec<String>)> {
    match result {
        Ok(environment) => Ok((
            Some(EnvironmentObject::new(project, environment)),
            Vec::new(),
        )),
        Err(error) if error.0 == StatusCode::BAD_REQUEST => Ok((None, vec![error.1.to_owned()])),
        Err(error) => Err(graphql_error(error)),
    }
}

pub(super) async fn create(
    ctx: &Context<'_>,
    input: EnvironmentCreateInput,
) -> Result<EnvironmentCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let ctx = environments::authorized(
        &request.app,
        &request.headers,
        input.project_path.as_str(),
        Permission::Write,
    )
    .await
    .map_err(graphql_error)?;
    let changes = Changes {
        name: Some(input.name),
        ..input.fields.into()
    };
    let result = environments::create_for_project(&request.app, &ctx, changes).await;
    let (environment, errors) = payload(&ctx.project, result)?;
    Ok(EnvironmentCreatePayload {
        environment,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn update(
    ctx: &Context<'_>,
    input: EnvironmentUpdateInput,
) -> Result<EnvironmentUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let project: i64 = sqlx::query_scalar(
        "SELECT p.api_id FROM ci_environments e JOIN forge_projects p ON p.id=e.project_id WHERE e.id=$1",
    )
    .bind(input.id.0)
    .fetch_optional(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?
    .ok_or_else(|| Error::new(DENIED))?;
    let ctx = environments::authorized(
        &request.app,
        &request.headers,
        &project.to_string(),
        Permission::Write,
    )
    .await
    .map_err(graphql_error)?;
    let result =
        environments::update_for_project(&request.app, &ctx, input.id.0, input.fields.into()).await;
    let (environment, errors) = payload(&ctx.project, result)?;
    Ok(EnvironmentUpdatePayload {
        environment,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}
