use super::{ApiRequest, Pipeline, Project, graphql_error, internal, pipeline_needs};
use crate::v4::{ci_lint, templates};
use async_graphql::{Context, Enum, InputObject, Result, SimpleObject};
use serde::Deserialize;

#[derive(SimpleObject)]
struct CiRunner {
    id: async_graphql::ID,
    tag_list: Vec<String>,
}

#[derive(SimpleObject)]
pub(super) struct CiRunnerConnection {
    nodes: Vec<CiRunner>,
}

pub(super) async fn runners(ctx: &Context<'_>) -> Result<Option<CiRunnerConnection>> {
    let request = ctx.data::<ApiRequest>()?;
    if request.actor.is_empty() {
        return Ok(None);
    }
    let rows: Vec<(i64, Vec<String>)> = sqlx::query_as(
        "SELECT r.id,r.tags FROM ci_project_runners r
            JOIN project_access p ON p.id=r.project_id AND p.actor=$1
            WHERE p.role IN ('owner','maintainer') ORDER BY r.id DESC LIMIT 100",
    )
    .bind(&request.actor)
    .fetch_all(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?;
    let nodes = rows
        .into_iter()
        .map(|(id, tag_list)| CiRunner {
            id: async_graphql::ID(format!("gid://gitlab/Ci::Runner/{id}")),
            tag_list,
        })
        .collect();
    Ok(Some(CiRunnerConnection { nodes }))
}

#[derive(SimpleObject)]
pub(super) struct CiTemplate {
    content: &'static str,
}

pub(super) async fn template(
    ctx: &Context<'_>,
    project: &Project,
    name: &str,
) -> Result<Option<CiTemplate>> {
    let request = ctx.data::<ApiRequest>()?;
    ci_lint::editor_repository(&request.app, &request.headers, &project.api_id.to_string())
        .await
        .map_err(graphql_error)?;
    Ok(templates::built_in("gitlab_ci_ymls", name).map(|content| CiTemplate { content }))
}

pub(super) async fn by_sha(
    ctx: &Context<'_>,
    project: &Project,
    sha: &str,
) -> Result<Option<Pipeline>> {
    if !project.code_visible() {
        return Ok(None);
    }
    let request = ctx.data::<ApiRequest>()?;
    let iid: Option<i64> = sqlx::query_scalar(
        "SELECT iid FROM ci_pipelines WHERE project_id=$1 AND sha=$2 ORDER BY id DESC LIMIT 1",
    )
    .bind(project.id)
    .bind(sha)
    .fetch_optional(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?;
    match iid {
        Some(iid) => {
            pipeline_needs::pipeline_for(request, project, iid, &ctx.look_ahead(), false).await
        }
        None => Ok(None),
    }
}

#[derive(InputObject)]
pub(super) struct CiLintInput {
    project_path: String,
    content: String,
    #[graphql(name = "ref")]
    reference: Option<String>,
    dry_run: Option<bool>,
}

#[derive(Deserialize, SimpleObject)]
struct CiConfigInclude {
    location: String,
    #[serde(rename = "type")]
    #[graphql(name = "type")]
    kind: String,
    blob: Option<String>,
    raw: Option<String>,
}

#[derive(Deserialize, SimpleObject)]
#[graphql(name = "CiConfigJobRestriction")]
struct CiConfigRefs {
    refs: Vec<String>,
}

#[derive(Deserialize, SimpleObject)]
struct CiConfigNeed {
    name: String,
}

#[derive(Deserialize, SimpleObject)]
#[graphql(name = "CiConfigJobV2")]
struct CiConfigJob {
    name: String,
    stage: String,
    script: Vec<String>,
    before_script: Vec<String>,
    after_script: Vec<String>,
    environment: Option<String>,
    allow_failure: bool,
    #[serde(rename = "tag_list")]
    tags: Vec<String>,
    when: String,
    only: Option<CiConfigRefs>,
    except: Option<CiConfigRefs>,
    needs: Option<Vec<CiConfigNeed>>,
}

#[derive(SimpleObject)]
#[graphql(name = "CiConfigGroupV2")]
struct CiConfigGroup {
    name: String,
    size: i32,
    jobs: Vec<CiConfigJob>,
}

#[derive(SimpleObject)]
#[graphql(name = "CiConfigStageV2")]
struct CiConfigStage {
    name: String,
    groups: Vec<CiConfigGroup>,
}

#[derive(Clone, Copy, PartialEq, Eq, Enum)]
enum CiConfigStatus {
    Valid,
    Invalid,
}

#[derive(Deserialize)]
struct Report {
    valid: bool,
    errors: Vec<String>,
    warnings: Vec<String>,
    includes: Option<Vec<CiConfigInclude>>,
    merged_yaml: Option<String>,
    jobs: Vec<CiConfigJob>,
}

#[derive(SimpleObject)]
#[graphql(name = "CiConfigV2")]
struct CiConfig {
    status: CiConfigStatus,
    errors: Vec<String>,
    warnings: Vec<String>,
    includes: Option<Vec<CiConfigInclude>>,
    merged_yaml: Option<String>,
    stages: Vec<CiConfigStage>,
}

#[derive(SimpleObject)]
pub(super) struct CiLintPayload {
    config: CiConfig,
    errors: Vec<String>,
}

pub(super) async fn lint(ctx: &Context<'_>, input: CiLintInput) -> Result<CiLintPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let value = ci_lint::editor_config(
        &request.app,
        &request.headers,
        &input.project_path,
        input.content,
        input.reference,
        input.dry_run.unwrap_or_default(),
    )
    .await
    .map_err(graphql_error)?;
    let report: Report =
        serde_json::from_value(value).map_err(|error| graphql_error(internal(error)))?;
    let mut stages = Vec::<CiConfigStage>::new();
    for mut job in report.jobs {
        job.needs.get_or_insert_default();
        let stage = match stages.iter_mut().find(|stage| stage.name == job.stage) {
            Some(stage) => stage,
            None => stages.push_mut(CiConfigStage {
                name: job.stage.clone(),
                groups: vec![],
            }),
        };
        stage.groups.push(CiConfigGroup {
            name: job.name.clone(),
            size: 1,
            jobs: vec![job],
        });
    }
    Ok(CiLintPayload {
        config: CiConfig {
            status: if report.valid {
                CiConfigStatus::Valid
            } else {
                CiConfigStatus::Invalid
            },
            errors: report.errors,
            warnings: report.warnings,
            includes: report.includes,
            merged_yaml: report.merged_yaml,
            stages,
        },
        errors: vec![],
    })
}
