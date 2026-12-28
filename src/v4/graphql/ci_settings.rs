//! Read and update the settings queried by projects/settings/ci_cd/show.
use super::{
    ApiRequest, CiVariableType, Context, Enum, Error, ID, InputObject, Permission, Project, Result,
    SimpleObject, connection, graphql_error, internal,
};
use crate::{
    access::missing,
    v4::{self, ci_variables, project_settings, project_summary},
};
use serde_json::{Value, json};

#[derive(SimpleObject)]
pub(super) struct CiApplicationSettings {
    keep_latest_artifact: bool,
}

pub(super) async fn application(ctx: &Context<'_>) -> Result<CiApplicationSettings> {
    let request = ctx.data::<ApiRequest>()?;
    if request.actor.is_empty() {
        return Err(graphql_error(missing()));
    }
    let keep_latest_artifact =
        sqlx::query_scalar("SELECT keep_latest_artifact FROM ci_artifact_settings WHERE singleton")
            .fetch_one(&request.app.db)
            .await
            .map_err(|e| graphql_error(internal(e)))?;
    Ok(CiApplicationSettings {
        keep_latest_artifact,
    })
}

#[derive(SimpleObject)]
#[graphql(name = "ProjectCiCdSetting")]
pub(super) struct ProjectCiCdSettings {
    keep_latest_artifact: bool,
    pipeline_variables_minimum_override_role: String,
    skip_branch_pipelines_for_mrs: Option<bool>,
}

impl ProjectCiCdSettings {
    fn from_summary(data: &Value) -> Result<Self> {
        Ok(Self {
            keep_latest_artifact: data["keep_latest_artifact"] == true,
            pipeline_variables_minimum_override_role:
                data["ci_pipeline_variables_minimum_override_role"]
                    .as_str()
                    .ok_or_else(|| graphql_error(missing()))?
                    .to_owned(),
            skip_branch_pipelines_for_mrs: data["ci_skip_branch_pipelines_for_mrs"].as_bool(),
        })
    }
}

pub(super) async fn settings(
    ctx: &Context<'_>,
    project: &Project,
) -> Result<Option<ProjectCiCdSettings>> {
    if Permission::from_role(&project.role).map_err(graphql_error)? < Permission::Maintain {
        return Ok(None);
    }
    let request = ctx.data::<ApiRequest>()?;
    let data = project_summary::full(&request.app, &request.actor, project)
        .await
        .map_err(graphql_error)?;
    ProjectCiCdSettings::from_summary(&data).map(Some)
}

#[derive(InputObject)]
pub(super) struct ProjectCiCdSettingsUpdateInput {
    full_path: ID,
    keep_latest_artifact: Option<bool>,
    pipeline_variables_minimum_override_role: Option<String>,
    skip_branch_pipelines_for_mrs: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct ProjectCiCdSettingsUpdatePayload {
    ci_cd_settings: ProjectCiCdSettings,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn update(
    ctx: &Context<'_>,
    input: ProjectCiCdSettingsUpdateInput,
) -> Result<ProjectCiCdSettingsUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let project = v4::find(&request.app, &request.actor, input.full_path.as_str())
        .await
        .map_err(graphql_error)?;
    if Permission::from_role(&project.role).map_err(graphql_error)? < Permission::Maintain {
        return Err(graphql_error(missing()));
    }
    let mut changes = json!({});
    if let Some(keep) = input.keep_latest_artifact {
        changes["keep_latest_artifact"] = json!(keep);
    }
    if let Some(role) = input.pipeline_variables_minimum_override_role {
        changes["ci_pipeline_variables_minimum_override_role"] = json!(role);
    }
    if let Some(skip) = input.skip_branch_pipelines_for_mrs {
        changes["ci_skip_branch_pipelines_for_mrs"] = json!(skip);
    }
    let update = if changes.as_object().is_some_and(|fields| fields.is_empty()) {
        None
    } else {
        Some(
            project_settings::change(
                request.app.clone(),
                request.headers.clone(),
                &project,
                changes,
            )
            .await,
        )
    };
    let mut errors = Vec::new();
    let ci_cd_settings = match update {
        Some(Ok(data)) => ProjectCiCdSettings::from_summary(&data)?,
        other => {
            let current = if other.is_some() {
                errors.push("The project CI/CD settings could not be updated.".into());
                v4::find(&request.app, &request.actor, &project.api_id.to_string())
                    .await
                    .map_err(graphql_error)?
            } else {
                project
            };
            settings(ctx, &current)
                .await?
                .ok_or_else(|| graphql_error(missing()))?
        }
    };
    Ok(ProjectCiCdSettingsUpdatePayload {
        ci_cd_settings,
        client_mutation_id: input.client_mutation_id,
        errors,
    })
}

#[derive(Enum, Copy, Clone, PartialEq, Eq)]
pub(super) enum CiVariableSort {
    KeyAsc,
    KeyDesc,
}

use super::pipeline_needs::CiProjectVariable;

impl From<Value> for CiProjectVariable {
    fn from(row: Value) -> Self {
        let text = |name: &str| row[name].as_str().map(str::to_owned);
        Self {
            id: ID(format!("gid://gitlab/Ci::Variable/{}", row["id"])),
            key: text("key"),
            value: text("value"),
            description: text("description"),
            environment_scope: text("environment_scope"),
            hidden: row["hidden"] == true,
            protected: row["protected"] == true,
            masked: row["masked"] == true,
            raw: row["raw"].as_bool(),
            variable_type: Some(if row["variable_type"] == "file" {
                CiVariableType::File
            } else {
                CiVariableType::EnvVar
            }),
        }
    }
}

#[derive(SimpleObject)]
pub(super) struct CiProjectVariableConnection {
    limit: Option<i32>,
    page_info: connection::PageInfo,
    nodes: Vec<CiProjectVariable>,
}

pub(super) struct Window {
    pub after: Option<String>,
    pub before: Option<String>,
    pub first: Option<i32>,
    pub last: Option<i32>,
    pub sort: Option<CiVariableSort>,
}

pub(super) async fn variables(
    ctx: &Context<'_>,
    project: &Project,
    window: Window,
) -> Result<CiProjectVariableConnection> {
    let request = ctx.data::<ApiRequest>()?;
    let length = window.first.or(window.last).unwrap_or(100).clamp(1, 100) as i64;
    let parse = |cursor: String| {
        cursor
            .parse::<i32>()
            .ok()
            .filter(|n| *n >= 0)
            .map(i64::from)
            .ok_or_else(|| Error::new("Invalid page cursor"))
    };
    let offset = if let Some(before) = window.before {
        (parse(before)? - length - 1).max(0)
    } else {
        window.after.map(parse).transpose()?.unwrap_or(0)
    };
    let descending = window.sort == Some(CiVariableSort::KeyDesc);
    let mut rows = ci_variables::web::page(
        &request.app,
        &request.headers,
        project.api_id,
        descending,
        offset,
        length + 1,
    )
    .await
    .map_err(graphql_error)?;
    let has_next_page = rows.len() > length as usize;
    rows.truncate(length as usize);
    Ok(CiProjectVariableConnection {
        limit: None,
        page_info: connection::PageInfo {
            has_previous_page: offset > 0,
            has_next_page,
            start_cursor: (!rows.is_empty()).then(|| (offset + 1).to_string()),
            end_cursor: (!rows.is_empty()).then(|| (offset + rows.len() as i64).to_string()),
        },
        nodes: rows.into_iter().map(CiProjectVariable::from).collect(),
    })
}
