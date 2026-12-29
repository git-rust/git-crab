use super::{
    ApiRequest, CiInputsInput, CiVariableType, Error, Pipeline, PipelineMessageConnection, Project,
    Result, graphql_error, internal,
};
use crate::{
    access::Permission,
    ci::{ConfigVariable, PipelineSource},
    repository::Repo,
    v4::{
        ci_visibility, merge_request_pipeline, pipeline_create, pipeline_variables, pipelines,
        refs::write, tree,
    },
};
use async_graphql::{Context, ID, InputObject, Object, SimpleObject};
use axum::http::StatusCode;
use yaml_serde::{Mapping, Value};

#[Object(name = "CiConfigVariable")]
impl ConfigVariable {
    async fn key(&self) -> Option<&str> {
        Some(&self.key)
    }

    async fn description(&self) -> Option<&str> {
        self.description.as_deref()
    }

    async fn value(&self) -> Option<&str> {
        Some(&self.value)
    }

    async fn value_options(&self) -> Option<&[String]> {
        self.value_options.as_deref()
    }
}

pub(super) async fn config_variables(
    request: &ApiRequest,
    project: &Project,
    reference: &str,
) -> Result<Option<Vec<ConfigVariable>>> {
    let permission = Permission::from_role(&project.role).map_err(graphql_error)?;
    if permission < Permission::Write || !project.code_visible() || reference.trim().is_empty() {
        return Ok(None);
    }
    let eligibility =
        pipeline_create::creation_policy(&request.app.db, project.id, permission).await;
    if let Err(error) = eligibility {
        return if error.0 == StatusCode::FORBIDDEN {
            Ok(None)
        } else {
            Err(graphql_error(error))
        };
    }
    if let Err(error) = ci_visibility::existing_reader(&request.app.db, project).await {
        return if error.0 == StatusCode::FORBIDDEN {
            Ok(None)
        } else {
            Err(graphql_error(error))
        };
    }
    let repo = Repo::authorized(&request.app, request.actor.clone(), project.id, permission)
        .map_err(graphql_error)?;
    let sha = match tree::resolve(&repo, Some(reference)).await {
        Ok(sha) => sha,
        Err(error) if error.0 == StatusCode::NOT_FOUND => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    };
    if (reference == "HEAD" || reference.eq_ignore_ascii_case(&sha))
        && repo
            .output(
                &[
                    "for-each-ref",
                    "--count=1",
                    "--format=%(refname)",
                    "--contains",
                    &sha,
                    "refs/heads",
                    "refs/tags",
                ],
                4096,
            )
            .await
            .map_err(graphql_error)?
            .is_none_or(|refs| refs.is_empty())
    {
        return Ok(None);
    }
    crate::ci::config_variables(&request.app, &repo, &sha)
        .await
        .map(Some)
        .map_err(internal)
        .map_err(graphql_error)
}

#[derive(InputObject)]
pub(super) struct PipelineCreateInput {
    project_path: ID,
    #[graphql(name = "ref")]
    reference: String,
    variables: Option<Vec<CiVariableInput>>,
    inputs: Option<Vec<CiInputsInput>>,
    client_mutation_id: Option<String>,
    #[graphql(name = "async")]
    asynchronous: Option<bool>,
    merge_request_iid: Option<String>,
    forge_binding: Option<PipelineCreateBinding>,
}

#[derive(InputObject)]
struct PipelineCreateBinding {
    username: String,
    user_id: ID,
    project_id: ID,
    project_path: String,
    ref_sha: String,
}

impl PipelineCreateBinding {
    fn expected(
        &self,
        project_path: &ID,
        source: PipelineSource,
    ) -> Result<pipeline_create::ExpectedBinding<'_>> {
        let positive = |id: &ID| id.as_str().parse::<i64>().ok().filter(|id| *id > 0);
        let invalid = || Error::new("Invalid pipeline binding");
        let user_id = positive(&self.user_id).ok_or_else(invalid)?;
        let project_id = positive(&self.project_id).ok_or_else(invalid)?;
        if source != PipelineSource::Web
            || project_path.as_str() != self.project_id.as_str()
            || self.ref_sha.len() != 40
            || !self.ref_sha.bytes().all(|byte| byte.is_ascii_hexdigit())
        {
            return Err(invalid());
        }
        Ok(pipeline_create::ExpectedBinding {
            username: &self.username,
            user_id,
            project_id,
            project_path: &self.project_path,
            ref_sha: &self.ref_sha,
        })
    }
}

#[derive(InputObject)]
pub(super) struct CiVariableInput {
    key: String,
    value: String,
    variable_type: Option<CiVariableType>,
}

impl From<CiVariableInput> for pipeline_variables::Input {
    fn from(variable: CiVariableInput) -> Self {
        Self {
            key: variable.key,
            value: Some(variable.value),
            variable_type: variable.variable_type.map(|kind| match kind {
                CiVariableType::EnvVar => "env_var".into(),
                CiVariableType::File => "file".into(),
            }),
            raw: false,
        }
    }
}

#[derive(SimpleObject)]
pub(super) struct PipelineCreatePayload {
    pipeline: Option<Pipeline>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
    request_id: Option<String>,
}

pub(super) async fn create(
    ctx: &Context<'_>,
    input: PipelineCreateInput,
) -> Result<PipelineCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let asynchronous = input.asynchronous.unwrap_or(false);
    if asynchronous && input.merge_request_iid.is_none() {
        return Err(Error::new(
            "This mutation supports synchronous branch and tag pipelines",
        ));
    }
    let source = if ctx.query_env.operation_name.as_deref() == Some("internalPipelineCreate") {
        PipelineSource::Web
    } else {
        PipelineSource::Api
    };
    let inputs = input
        .inputs
        .map(|inputs| {
            inputs
                .into_iter()
                .map(|entry| {
                    let value = yaml_serde::to_value(entry.value.0)
                        .map_err(|_| Error::new("Invalid CI input value"))?;
                    Ok((Value::String(entry.name), value))
                })
                .collect::<Result<Mapping>>()
        })
        .transpose()?;
    let trigger = pipeline_create::Trigger {
        reference: Some(input.reference),
        variables: input
            .variables
            .map(|variables| variables.into_iter().map(Into::into).collect()),
        inputs,
    };
    let is_merge_request = input.merge_request_iid.is_some();
    let (project, result) = if let Some(iid) = input.merge_request_iid {
        if input.forge_binding.is_some() {
            return Err(Error::new("Invalid pipeline binding"));
        }
        let iid = iid
            .parse::<i64>()
            .ok()
            .filter(|iid| *iid > 0)
            .ok_or_else(|| Error::new("Invalid merge request IID"))?;
        let (project, result) = merge_request_pipeline::submit(
            &request.app,
            &request.headers,
            &input.project_path,
            iid,
            trigger,
            merge_request_pipeline::Mode::Graphql { asynchronous },
        )
        .await
        .map_err(graphql_error)?;
        (project, Ok(result))
    } else {
        let (project, repo, token) =
            write::writable(&request.app, &request.headers, &input.project_path)
                .await
                .map_err(graphql_error)?;
        let expected = input
            .forge_binding
            .as_ref()
            .map(|binding| binding.expected(&input.project_path, source))
            .transpose()?;
        let result = pipeline_create::submit(
            &request.app,
            &project,
            &repo,
            &token,
            trigger,
            source,
            expected,
        )
        .await;
        (project, result)
    };
    let (pipeline, errors, request_id) = match result {
        Ok(pipeline_create::Submission::Created(id)) => {
            let record = pipelines::by_id(&request.app, project.id, id)
                .await
                .map_err(graphql_error)?
                .0;
            let status = record["status"]
                .as_str()
                .ok_or_else(|| Error::new("Invalid pipeline status"))?;
            let project_path = format!("/{}/{}", project.owner, project.name);
            let mut pipeline = Pipeline::new(id, status, &project_path);
            if is_merge_request {
                pipeline.iid = record["iid"].as_i64().map(|iid| iid.to_string());
                pipeline.sha = record["sha"].as_str().map(str::to_owned);
                let reference = record["ref"]
                    .as_str()
                    .ok_or_else(|| Error::new("Invalid pipeline ref"))?;
                *pipeline.header =
                    super::pipeline_header::Fields::for_merge_request(status, reference.to_owned());
            }
            pipeline.error_messages = Some(PipelineMessageConnection::default());
            pipeline.warning_messages = Some(PipelineMessageConnection::default());
            (Some(pipeline), Vec::new(), None)
        }
        Ok(pipeline_create::Submission::Invalid(reason)) => (None, vec![reason], None),
        Ok(pipeline_create::Submission::Queued(id)) => (None, Vec::new(), Some(id.to_string())),
        Err(error) if error.0 == StatusCode::BAD_REQUEST => (None, vec![error.1.to_owned()], None),
        Err(error) => return Err(graphql_error(error)),
    };
    Ok(PipelineCreatePayload {
        pipeline,
        errors,
        client_mutation_id: input.client_mutation_id,
        request_id,
    })
}
