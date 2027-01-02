use super::{
    ApiRequest, CiInputsValue, CiVariableType, DetailedStatus, Error, Permission, Pipeline,
    PipelineConnection, Project, ProjectObject, Result, StatusAction, Time, graphql_error,
    internal, pipeline_header, pipeline_inputs::CiInputsSpec,
};
use crate::{
    ci::job_inputs,
    repository::Repo,
    v4::{
        READABLE_PROJECTS, ci_visibility, find_from_connection, issues, job_variables,
        pipeline_create,
    },
};
use async_graphql::connection::PageInfo;
use async_graphql::{
    ComplexObject, Context, Enum, ID, InputValueError, InputValueResult, Interface, Lookahead,
    Scalar, ScalarType, SimpleObject, Value,
};
use chrono::{DateTime, SecondsFormat, Utc};
use std::{
    cmp::Ordering,
    collections::{BTreeMap, BTreeSet},
    sync::Arc,
};

const MAX_JOBS: i64 = 10_000;

pub(super) mod artifact_management;
use artifact_management::{Inventory, JobArtifactFileType};

#[derive(SimpleObject)]
pub(super) struct CiStageConnection {
    nodes: Vec<CiStage>,
}

#[derive(SimpleObject)]
#[graphql(complex)]
struct CiStage {
    id: ID,
    name: String,
    groups: CiGroupConnection,
    #[graphql(skip)]
    key: String,
    #[graphql(skip)]
    pipeline_path: String,
}

#[ComplexObject]
impl CiStage {
    async fn detailed_status(&self) -> DetailedStatus {
        let group = composite(self.groups.nodes.iter().flat_map(|group| &group.jobs.nodes));
        let mut status = DetailedStatus::new(group, format!("{0}-{0}", self.key));
        if matches!(group, "manual" | "scheduled" | "skipped") {
            const STAGE_PATH: &percent_encoding::AsciiSet = &percent_encoding::NON_ALPHANUMERIC
                .remove(b'-')
                .remove(b'.')
                .remove(b'_')
                .remove(b'~');
            let stage = percent_encoding::utf8_percent_encode(&self.name, STAGE_PATH);
            status.action = Some(StatusAction {
                method: "post",
                id: format!("Ci::Stage-{group}-{}", self.key),
                icon: "play",
                path: format!("{}/stages/{stage}/play_manual", self.pipeline_path),
                title: "Run all manual",
                button_title: "Run all manual",
                confirmation_message: None,
            });
        }
        status
    }
}

#[derive(SimpleObject)]
struct CiGroupConnection {
    nodes: Vec<CiGroup>,
}

#[derive(SimpleObject)]
#[graphql(complex)]
struct CiGroup {
    id: String,
    name: String,
    size: usize,
    jobs: CiJobConnection,
    #[graphql(skip)]
    key: String,
}

#[ComplexObject]
impl CiGroup {
    async fn detailed_status(&self) -> DetailedStatus {
        if let [job] = self.jobs.nodes.as_slice() {
            return job.status_for(&self.key);
        }
        DetailedStatus::new(
            composite(self.jobs.nodes.iter()),
            format!("{0}-{0}", self.key),
        )
    }
}

#[derive(SimpleObject)]
pub(super) struct CiJobConnection {
    count: i64,
    nodes: Vec<CiJob>,
    page_info: Option<PageInfo>,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
#[graphql(name = "SecurityReportTypeEnum")]
pub(super) enum SecurityReportType {
    Sast,
    SastAdvanced,
    SastIac,
    Dast,
    DependencyScanning,
    ContainerScanning,
    SecretDetection,
    CoverageFuzzing,
    ApiFuzzing,
    ClusterImageScanning,
    BusinessLogic,
    Skillguard,
}

#[derive(Clone, SimpleObject)]
struct CiJobArtifact {
    id: ID,
    download_path: String,
    file_type: JobArtifactFileType,
    name: Option<String>,
    size: i64,
    expire_at: Option<Time>,
}

#[derive(SimpleObject)]
struct CiJobArtifactConnection {
    nodes: Vec<CiJobArtifact>,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
pub(super) enum CiJobKind {
    Build,
    Bridge,
}

pub(super) struct JobId(pub(super) i64);

#[Scalar(name = "JobID")]
impl ScalarType for JobId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix("gid://gitlab/Ci::Build/")
            .or_else(|| value.strip_prefix("gid://gitlab/CommitStatus/"))
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid job global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/Ci::Build/{}", self.0))
    }
}

#[derive(SimpleObject)]
pub(super) struct CiManualVariable {
    id: ID,
    key: Option<String>,
    value: Option<String>,
    #[graphql(owned)]
    raw: Option<bool>,
    #[graphql(owned)]
    variable_type: Option<CiVariableType>,
}

#[derive(SimpleObject)]
pub(super) struct CiProjectVariable {
    pub(super) id: ID,
    pub(super) key: Option<String>,
    pub(super) value: Option<String>,
    pub(super) description: Option<String>,
    pub(super) environment_scope: Option<String>,
    pub(super) hidden: bool,
    pub(super) protected: bool,
    pub(super) masked: bool,
    #[graphql(owned)]
    pub(super) raw: Option<bool>,
    #[graphql(owned)]
    pub(super) variable_type: Option<CiVariableType>,
}

#[derive(Interface)]
#[expect(
    clippy::duplicated_attributes,
    reason = "GraphQL fields share return types"
)]
#[graphql(
    field(name = "id", ty = "&ID"),
    field(name = "key", ty = "&Option<String>"),
    field(name = "value", ty = "&Option<String>"),
    field(name = "raw", ty = "Option<bool>"),
    field(
        name = "variableType",
        method = "variable_type",
        ty = "Option<CiVariableType>"
    )
)]
pub(super) enum CiVariable {
    Manual(CiManualVariable),
    Project(CiProjectVariable),
}

#[derive(SimpleObject)]
struct CiManualVariableConnection {
    nodes: Vec<CiManualVariable>,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
pub(super) enum CiJobStatus {
    WaitingForResource,
    Preparing,
    WaitingForCallback,
    Created,
    Pending,
    Running,
    Canceling,
    Success,
    Failed,
    Skipped,
    Canceled,
    Manual,
    Scheduled,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
pub(super) enum CiJobSource {
    Push,
    Web,
    Trigger,
    Schedule,
    Api,
    External,
    Pipeline,
    Chat,
    Webide,
    MergeRequestEvent,
    ExternalPullRequestEvent,
    ParentPipeline,
    ContainerRegistryPush,
    Unknown,
}

#[derive(SimpleObject)]
struct JobPermissions {
    read_build: bool,
    read_job_artifacts: bool,
    update_build: bool,
    cancel_build: bool,
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(super) struct CiJob {
    id: ID,
    name: String,
    kind: CiJobKind,
    retried: bool,
    scheduled: bool,
    scheduled_at: Option<Time>,
    scheduling_type: &'static str,
    needs: CiBuildNeedConnection,
    manual_job: bool,
    created_at: Option<Time>,
    started_at: Option<Time>,
    #[graphql(skip)]
    number: i64,
    #[graphql(skip)]
    status: String,
    #[graphql(skip)]
    allow_failure: bool,
    #[graphql(skip)]
    failure_reason: Option<String>,
    #[graphql(skip)]
    possible_to_play: bool,
    #[graphql(skip)]
    outdated_deployment: bool,
    #[graphql(skip)]
    target_permitted: bool,
    #[graphql(skip)]
    downstream_path: Option<String>,
    #[graphql(skip)]
    presentation: Arc<JobPresentation>,
    #[graphql(skip)]
    parent_pipeline: Option<Box<Pipeline>>,
    #[graphql(skip)]
    inventory: Option<Inventory>,
}

struct JobPresentation {
    path: String,
    source: String,
    can_manage: bool,
}

#[ComplexObject]
impl CiJob {
    async fn status(&self) -> Option<CiJobStatus> {
        Some(match self.status.as_str() {
            "created" => CiJobStatus::Created,
            "pending" => CiJobStatus::Pending,
            "running" => CiJobStatus::Running,
            "canceling" => CiJobStatus::Canceling,
            "success" => CiJobStatus::Success,
            "failed" => CiJobStatus::Failed,
            "skipped" => CiJobStatus::Skipped,
            "canceled" => CiJobStatus::Canceled,
            "manual" => CiJobStatus::Manual,
            "scheduled" => CiJobStatus::Scheduled,
            _ => return None,
        })
    }

    async fn stage(&self) -> Option<&CiStage> {
        self.inventory.as_ref().map(|row| &row.stage)
    }

    async fn allow_failure(&self) -> bool {
        self.allow_failure
    }

    async fn tags(&self) -> Option<&[String]> {
        self.inventory.as_ref().map(|row| row.tags.as_slice())
    }

    async fn created_by_tag(&self) -> bool {
        self.inventory.as_ref().is_some_and(|row| row.tag)
    }

    async fn triggered(&self) -> bool {
        self.presentation.source == "trigger"
    }

    async fn active(&self) -> bool {
        matches!(
            self.status.as_str(),
            "created" | "running" | "pending" | "canceling"
        )
    }

    async fn stuck(&self) -> bool {
        self.inventory.as_ref().is_some_and(|row| row.stuck)
    }

    async fn coverage(&self) -> Option<f64> {
        None
    }

    async fn cancelable(&self) -> bool {
        cancelable(&self.status) && !self.retried
    }

    async fn retryable(&self) -> bool {
        !self.retried && matches!(self.status.as_str(), "success" | "failed" | "canceled")
    }

    async fn duration(&self) -> Option<f64> {
        let start = self.started_at.as_ref()?.0;
        let end = self
            .inventory
            .as_ref()?
            .finished_at
            .as_ref()
            .map_or_else(Utc::now, |t| t.0);
        Some((end - start).num_milliseconds().max(0) as f64 / 1000.0)
    }

    async fn user_permissions(&self) -> JobPermissions {
        JobPermissions {
            read_build: true,
            read_job_artifacts: self
                .inventory
                .as_ref()
                .is_some_and(|row| row.can_read_files),
            update_build: self.presentation.can_manage,
            cancel_build: self.presentation.can_manage,
        }
    }

    async fn playable(&self) -> bool {
        self.possible_to_play
    }

    async fn can_play_job(&self) -> bool {
        self.presentation.can_manage
            && self.possible_to_play
            && self.target_permitted
            && !self.outdated_deployment
    }

    async fn detailed_status(&self) -> DetailedStatus {
        self.status_for(&self.number.to_string())
    }

    async fn source(&self) -> Option<&str> {
        (self.kind == CiJobKind::Build).then_some(self.presentation.source.as_str())
    }

    async fn web_path(&self) -> Option<String> {
        match self.kind {
            CiJobKind::Build => Some(format!("{}/-/jobs/{}", self.presentation.path, self.number)),
            CiJobKind::Bridge => self.downstream_path.clone(),
        }
    }

    async fn pipeline(&self) -> Option<&Pipeline> {
        self.inventory
            .as_ref()
            .map(|job| &job.pipeline)
            .or(self.parent_pipeline.as_deref())
    }

    async fn downstream_pipeline(&self, ctx: &Context<'_>) -> Result<Option<Pipeline>> {
        if self.kind != CiJobKind::Bridge {
            return Ok(None);
        }
        let request = ctx.data::<ApiRequest>()?;
        let child: Option<(i64, i64, i64, String)> = sqlx::query_as(
            "SELECT p.api_id,c.id,c.iid,c.status FROM ci_jobs j
             JOIN ci_pipelines c ON c.id=j.downstream_pipeline_id JOIN forge_projects p ON p.id=c.project_id
             WHERE j.id=$1",
        )
        .bind(self.number)
        .fetch_optional(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        let Some((project_id, id, iid, status)) = child else {
            return Ok(None);
        };
        let Some(project) = pipeline_job_project(request, &project_id.to_string()).await? else {
            return Ok(None);
        };
        let path = format!("/{}/{}", project.owner, project.name);
        let mut pipeline = Pipeline::new(id, &status, &path);
        pipeline.iid = Some(iid.to_string());
        pipeline.project = Some(Box::new(ProjectObject::new(project)));
        Ok(Some(pipeline))
    }

    async fn retry_path(&self) -> Option<String> {
        (!self.retried
            && matches!(
                self.status.as_str(),
                "success" | "failed" | "canceled" | "canceling"
            ))
        .then(|| format!("{}/-/jobs/{}/retry", self.presentation.path, self.number))
    }

    async fn ref_name(&self) -> Option<&str> {
        self.inventory.as_ref().map(|job| job.reference.as_str())
    }

    async fn ref_path(&self) -> Option<&str> {
        self.inventory
            .as_ref()
            .map(|job| job.reference_path.as_str())
    }

    async fn short_sha(&self) -> Option<&str> {
        self.inventory.as_ref().and_then(|job| job.sha.get(..8))
    }

    async fn commit_path(&self) -> Option<&str> {
        self.inventory.as_ref().map(|job| job.commit_path.as_str())
    }

    async fn finished_at(&self) -> Option<&Time> {
        self.inventory
            .as_ref()
            .and_then(|job| job.finished_at.as_ref())
    }

    async fn browse_artifacts_path(&self) -> Option<&str> {
        self.inventory
            .as_ref()
            .and_then(|job| job.archive_path.as_deref())
    }

    async fn manual_variables(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<CiManualVariableConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        let mut tx = issues::snapshot(&request.app.db)
            .await
            .map_err(graphql_error)?;
        let project = match find_from_connection(
            &mut *tx,
            &request.actor,
            self.presentation.path.trim_start_matches('/'),
            READABLE_PROJECTS,
        )
        .await
        {
            Ok(project) => project,
            Err(error) if error.0.is_client_error() => return Ok(None),
            Err(error) => return Err(graphql_error(error)),
        };
        if project
            .direct_level
            .max(project.group_level)
            .unwrap_or_default()
            < 20
        {
            return Ok(None);
        }
        match ci_visibility::existing_reader(&mut *tx, &project).await {
            Ok(()) => {}
            Err(error) if error.0.is_client_error() => return Ok(None),
            Err(error) => return Err(graphql_error(error)),
        }
        let nodes = if self.manual_job && self.kind == CiJobKind::Build {
            job_variables::load(&request.app, &mut tx, project.id, self.number)
                .await
                .map_err(graphql_error)?
                .into_iter()
                .map(|variable| CiManualVariable {
                    id: ID(format!("gid://gitlab/Ci::JobVariable/{}", variable.id)),
                    key: Some(variable.key),
                    value: Some(variable.value),
                    raw: Some(false),
                    variable_type: Some(if variable.variable_type == "file" {
                        CiVariableType::File
                    } else {
                        CiVariableType::EnvVar
                    }),
                })
                .collect()
        } else {
            Vec::new()
        };
        tx.commit().await.map_err(internal).map_err(graphql_error)?;
        Ok(Some(CiManualVariableConnection { nodes }))
    }

    async fn inputs_spec(&self, ctx: &Context<'_>) -> Result<Option<Vec<CiInputsSpec>>> {
        if self.kind != CiJobKind::Build {
            return Ok(Some(Vec::new()));
        }
        Ok(load_job_inputs(ctx, self)
            .await?
            .map(|(specs, _)| specs.into_iter().map(CiInputsSpec::from).collect()))
    }

    async fn inputs(&self, ctx: &Context<'_>) -> Result<Option<Vec<CiInputsField>>> {
        if self.kind != CiJobKind::Build {
            return Ok(None);
        }
        Ok(load_job_inputs(ctx, self).await?.map(|(_, values)| {
            values
                .into_iter()
                .map(|(name, value)| CiInputsField {
                    name,
                    value: (!value.is_null()).then_some(CiInputsValue(value)),
                })
                .collect()
        }))
    }

    async fn artifacts(&self, ctx: &Context<'_>) -> Result<Option<CiJobArtifactConnection>> {
        if let Some(inventory) = &self.inventory {
            return Ok(Some(artifact_management::artifacts(inventory)));
        }
        let request = ctx.data::<ApiRequest>()?;
        let Some(project) =
            pipeline_job_project(request, self.presentation.path.trim_start_matches('/')).await?
        else {
            return Ok(None);
        };
        let access = i16::from(
            Permission::from_role(&project.role)
                .map_err(graphql_error)?
                .level(),
        );
        let available: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id
             JOIN ci_pipelines p ON p.id=j.pipeline_id WHERE j.id=$1 AND p.project_id=$2
             AND a.file_type='archive' AND j.artifact_access<=$3 AND (a.expires_at<=statement_timestamp()
                 AND j.finished_at IS NOT NULL AND forge_ci_artifacts_released(p.id)) IS NOT TRUE)",
        )
        .bind(self.number)
        .bind(project.id)
        .bind(access)
        .fetch_one(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        let nodes = available
            .then(|| CiJobArtifact {
                id: artifact_management::artifact_id(self.number, JobArtifactFileType::Archive),
                download_path: format!(
                    "/api/v4/projects/{}/jobs/{}/artifacts",
                    project.api_id, self.number
                ),
                file_type: JobArtifactFileType::Archive,
                name: None,
                size: 0,
                expire_at: None,
            })
            .into_iter()
            .collect();
        Ok(Some(CiJobArtifactConnection { nodes }))
    }
}

#[derive(SimpleObject)]
struct CiInputsField {
    name: String,
    value: Option<CiInputsValue>,
}

async fn load_job_inputs(
    ctx: &Context<'_>,
    job: &CiJob,
) -> Result<Option<(job_inputs::Specifications, job_inputs::Values)>> {
    let request = ctx.data::<ApiRequest>()?;
    let mut tx = issues::snapshot(&request.app.db)
        .await
        .map_err(graphql_error)?;
    let project = match find_from_connection(
        &mut *tx,
        &request.actor,
        job.presentation.path.trim_start_matches('/'),
        READABLE_PROJECTS,
    )
    .await
    {
        Ok(project) => project,
        Err(error) if error.0.is_client_error() => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    };
    if project
        .direct_level
        .max(project.group_level)
        .unwrap_or_default()
        < 20
    {
        return Ok(None);
    }
    match ci_visibility::existing_reader(&mut *tx, &project).await {
        Ok(()) => {}
        Err(error) if error.0.is_client_error() => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    }
    let result = job_inputs::load(&request.app, &mut tx, project.id, job.number)
        .await
        .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(Some(result))
}

#[derive(SimpleObject)]
struct CiBuildNeedConnection {
    nodes: Vec<CiBuildNeed>,
}

#[derive(SimpleObject)]
struct CiBuildNeed {
    id: ID,
    name: String,
}

#[derive(sqlx::FromRow)]
#[cfg_attr(test, derive(Default))]
struct GraphJob {
    id: i64,
    name: String,
    stage: String,
    stage_index: i32,
    status: String,
    allow_failure: bool,
    failure_reason: Option<String>,
    needs: Option<Vec<String>>,
    scheduled_at: Option<DateTime<Utc>>,
    created_at: Option<DateTime<Utc>>,
    started_at: Option<DateTime<Utc>>,
    manual_job: bool,
    retried: bool,
    is_bridge: bool,
    linked: bool,
    downstream_path: Option<String>,
    outdated_deployment: bool,
    #[sqlx(skip)]
    target_permitted: Option<bool>,
}

async fn pipeline_job_project(request: &ApiRequest, path: &str) -> Result<Option<Project>> {
    use crate::v4::find_from;
    let project = match find_from(&request.app, &request.actor, path, READABLE_PROJECTS).await {
        Ok(project) => project,
        Err(error)
            if matches!(
                error.0,
                axum::http::StatusCode::NOT_FOUND | axum::http::StatusCode::FORBIDDEN
            ) =>
        {
            return Ok(None);
        }
        Err(error) => return Err(graphql_error(error)),
    };
    if project
        .direct_level
        .max(project.group_level)
        .unwrap_or_default()
        < 20
    {
        return Ok(None);
    }
    match ci_visibility::existing_reader(&request.app.db, &project).await {
        Ok(()) => Ok(Some(project)),
        Err(error) if error.0 == axum::http::StatusCode::FORBIDDEN => Ok(None),
        Err(error) => Err(graphql_error(error)),
    }
}

fn may_manage_jobs(writable: bool, role: Permission, retried: bool) -> bool {
    writable && role >= Permission::Write && !retried
}

pub(super) async fn pipeline_jobs(
    ctx: &Context<'_>,
    pipeline: i64,
    security_report_types: Option<&[SecurityReportType]>,
    when_executed: Option<Vec<String>>,
    retried: bool,
) -> Result<Option<CiJobConnection>> {
    let request = ctx.data::<ApiRequest>()?;
    let source: Option<(i64, String, String, bool, bool)> = sqlx::query_as(
        "SELECT p.api_id,c.source,c.branch,c.tag,
                NOT c.imported_history AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
         FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id WHERE c.id=$1",
    )
    .bind(pipeline)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let Some((project_id, source, branch, tag, writable)) = source else {
        return Ok(None);
    };
    let Some(project) = pipeline_job_project(request, &project_id.to_string()).await? else {
        return Ok(None);
    };
    // The coordinator accepts ZIP archives. Ordinary archives never match a security report filter.
    if security_report_types.is_some_and(|types| !types.is_empty()) {
        return Ok(Some(CiJobConnection {
            count: 0,
            nodes: Vec::new(),
            page_info: None,
        }));
    }
    let rows = sqlx::query_as(
        "SELECT j.id,j.name,j.stage,j.stage_index,j.status,j.allow_failure,j.failure_reason,j.needs,j.scheduled_at,
            j.created_at,j.started_at,j.manual_job,j.retried,ci_job_has_outdated_deployment(j.id) AS outdated_deployment,
            false AS is_bridge,false AS linked,NULL::text AS downstream_path
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
         WHERE c.project_id=$1 AND j.pipeline_id=$2 AND j.retried=$3 AND j.bridge_includes IS NULL
           AND ($4::text[] IS NULL OR (CASE WHEN j.manual_job THEN 'manual'
                    WHEN j.delayed_seconds IS NOT NULL THEN 'delayed'
                    ELSE j.run_when END)=ANY($4))
         ORDER BY j.id DESC LIMIT 100",
    ).bind(project.id).bind(pipeline).bind(retried).bind(when_executed)
        .fetch_all(&request.app.db).await
        .map_err(internal).map_err(graphql_error)?;
    let fields = ctx.look_ahead().field("nodes");
    let role = Permission::from_role(&project.role).map_err(graphql_error)?;
    let can_manage = if may_manage_jobs(writable, role, retried)
        && (fields.field("detailedStatus").field("action").exists()
            || fields.field("canPlayJob").exists())
    {
        let repo = Repo::authorized(&request.app, request.actor.clone(), project.id, role)
            .map_err(graphql_error)?;
        pipeline_create::ref_allowed(&repo, &branch, tag, role)
            .await
            .map_err(graphql_error)?
    } else {
        false
    };
    let path = format!("/{}/{}", project.owner, project.name);
    let presentation = Arc::new(JobPresentation {
        path,
        source,
        can_manage,
    });
    Ok(Some(CiJobConnection {
        count: rows.len() as i64,
        nodes: rows
            .into_iter()
            .map(|job| CiJob::new(job, presentation.clone()))
            .collect(),
        page_info: None,
    }))
}

pub(super) async fn managed_job(
    request: &ApiRequest,
    project: uuid::Uuid,
    id: i64,
    path: String,
    source: String,
) -> Result<Option<CiJob>> {
    let row = job_row(request, project, id).await?;
    Ok(row.map(|job| {
        CiJob::new(
            job,
            Arc::new(JobPresentation {
                path,
                source,
                can_manage: true,
            }),
        )
    }))
}

async fn job_row(request: &ApiRequest, project: uuid::Uuid, id: i64) -> Result<Option<GraphJob>> {
    let row: Option<GraphJob> = sqlx::query_as(
        "SELECT j.id,j.name,j.stage,j.stage_index,j.status,j.allow_failure,j.failure_reason,
            j.needs,j.scheduled_at,j.created_at,j.started_at,j.manual_job,j.retried,
            ci_job_has_outdated_deployment(j.id) AS outdated_deployment,
            j.bridge_includes IS NOT NULL AS is_bridge,
            j.downstream_pipeline_id IS NOT NULL AS linked,NULL::text AS downstream_path
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
         WHERE j.id=$1 AND c.project_id=$2",
    )
    .bind(id)
    .bind(project)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    Ok(row)
}

pub(super) async fn project_job(
    ctx: &Context<'_>,
    project: &Project,
    id: JobId,
) -> Result<Option<CiJob>> {
    let request = ctx.data::<ApiRequest>()?;
    let path = format!("{}/{}", project.owner, project.name);
    let Some(project) = pipeline_job_project(request, &path).await? else {
        return Ok(None);
    };
    let Some(job) = job_row(request, project.id, id.0)
        .await?
        .filter(|job| !job.is_bridge)
    else {
        return Ok(None);
    };
    let (source, branch, tag, writable, pipeline_id, pipeline_iid, status, sha):
        (String, String, bool, bool, i64, i64, String, String) = sqlx::query_as(
        "SELECT c.source,c.branch,c.tag,
                NOT c.imported_history AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id),
                c.id,c.iid,c.status,c.sha
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id JOIN forge_projects p ON p.id=c.project_id
         WHERE j.id=$1 AND c.project_id=$2",
    )
    .bind(job.id)
    .bind(project.id)
    .fetch_one(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let role = Permission::from_role(&project.role).map_err(graphql_error)?;
    let fields = ctx.look_ahead();
    let can_manage = if may_manage_jobs(writable, role, job.retried)
        && (fields.field("detailedStatus").field("action").exists()
            || fields.field("canPlayJob").exists())
    {
        let repo = Repo::authorized(&request.app, request.actor.clone(), project.id, role)
            .map_err(graphql_error)?;
        pipeline_create::ref_allowed(&repo, &branch, tag, role)
            .await
            .map_err(graphql_error)?
    } else {
        false
    };
    let path = format!("/{path}");
    let parent_pipeline = fields.field("pipeline").exists().then(|| {
        let mut pipeline = Pipeline::new(pipeline_id, &status, &path);
        pipeline.iid = Some(pipeline_iid.to_string());
        pipeline.sha = Some(sha);
        pipeline.project = Some(Box::new(ProjectObject::new(project)));
        Box::new(pipeline)
    });
    let mut job = CiJob::new(
        job,
        Arc::new(JobPresentation {
            path,
            source,
            can_manage,
        }),
    );
    job.parent_pipeline = parent_pipeline;
    Ok(Some(job))
}

#[derive(sqlx::FromRow)]
struct PipelineLink {
    pipeline_id: i64,
    pipeline_iid: i64,
    pipeline_status: String,
    pipeline_source: String,
    pipeline_retryable: bool,
    project_api_id: i64,
    job_id: i64,
    job_name: String,
    job_stage: String,
    job_stage_index: i32,
    job_status: String,
    job_allow_failure: bool,
    job_failure_reason: Option<String>,
    job_needs: Option<Vec<String>>,
    job_retried: bool,
    job_is_bridge: bool,
    total: i64,
}

async fn pipeline_links(
    request: &ApiRequest,
    pipeline: i64,
    limit: i32,
    incoming: bool,
) -> Result<(Vec<(Pipeline, CiJob)>, i32)> {
    let subject: Option<(i64, String)> = sqlx::query_as(
        "SELECT p.api_id,c.source FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id WHERE c.id=$1",
    ).bind(pipeline).fetch_optional(&request.app.db).await.map_err(internal).map_err(graphql_error)?;
    let Some((project_id, subject_source)) = subject else {
        return Ok((Vec::new(), 0));
    };
    let Some(subject_project) = pipeline_job_project(request, &project_id.to_string()).await?
    else {
        return Ok((Vec::new(), 0));
    };
    let rows: Vec<PipelineLink> = sqlx::query_as(
        "WITH linked AS (
           SELECT j.*,j.downstream_pipeline_id AS linked_pipeline FROM ci_jobs j
           WHERE NOT $4 AND j.pipeline_id=$1 AND NOT j.retried AND j.downstream_pipeline_id IS NOT NULL
           UNION ALL
           SELECT j.*,j.pipeline_id AS linked_pipeline FROM ci_jobs j
           WHERE $4 AND j.downstream_pipeline_id=$1
           UNION ALL
           SELECT j.*,CASE WHEN $4 THEN j.pipeline_id ELSE edge.pipeline_id END AS linked_pipeline
           FROM ci_job_triggered_pipelines edge JOIN ci_jobs j ON j.id=edge.source_job_id
           WHERE ($4 AND edge.pipeline_id=$1) OR (NOT $4 AND j.pipeline_id=$1 AND NOT j.retried)
         )
         SELECT c.id AS pipeline_id,c.iid AS pipeline_iid,c.status AS pipeline_status,
            c.source AS pipeline_source,p.api_id AS project_api_id,
            (NOT c.imported_history AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id) AND EXISTS(SELECT FROM ci_jobs
             WHERE pipeline_id=c.id AND NOT retried AND bridge_includes IS NULL AND status IN ('failed','canceled'))) AS pipeline_retryable,
            j.id AS job_id,j.name AS job_name,j.stage AS job_stage,j.stage_index AS job_stage_index,
            j.status AS job_status,j.allow_failure AS job_allow_failure,j.failure_reason AS job_failure_reason,
            j.needs AS job_needs,j.retried AS job_retried,j.bridge_includes IS NOT NULL AS job_is_bridge,
            count(*) OVER () AS total
         FROM linked j JOIN ci_pipelines c ON c.id=j.linked_pipeline
         JOIN forge_projects p ON p.id=c.project_id JOIN project_access a ON a.id=p.id AND a.actor=$2
           AND greatest(a.direct_level,a.group_level)>=20 AND p.ready
           AND p.builds_access_level IS DISTINCT FROM 'disabled'
         ORDER BY j.id,c.id LIMIT $3",
    ).bind(pipeline).bind(&request.actor).bind(limit).bind(incoming).fetch_all(&request.app.db).await
        .map_err(internal).map_err(graphql_error)?;
    let count = rows
        .first()
        .map_or(0, |row| row.total.min(i64::from(i32::MAX)) as i32);
    let mut nodes = Vec::with_capacity(rows.len());
    let subject_path = format!("/{}/{}", subject_project.owner, subject_project.name);
    for row in rows {
        let Some(project) = pipeline_job_project(request, &row.project_api_id.to_string()).await?
        else {
            continue;
        };
        let project_path = format!("/{}/{}", project.owner, project.name);
        let mut linked = Pipeline::new(row.pipeline_id, &row.pipeline_status, &project_path);
        linked.iid = Some(row.pipeline_iid.to_string());
        linked.project = Some(Box::new(ProjectObject::new(project)));
        linked.cancelable = Some(cancelable(&row.pipeline_status));
        linked.retryable = Some(row.pipeline_retryable);
        let (bridge_project, bridge_source, downstream_path) = if incoming {
            (
                project_path,
                row.pipeline_source,
                format!("{subject_path}/-/pipelines/{pipeline}"),
            )
        } else {
            (
                subject_path.clone(),
                subject_source.clone(),
                format!("{project_path}/-/pipelines/{}", row.pipeline_id),
            )
        };
        let mut job = CiJob::new(
            GraphJob {
                id: row.job_id,
                name: row.job_name,
                stage: row.job_stage,
                stage_index: row.job_stage_index,
                status: row.job_status,
                allow_failure: row.job_allow_failure,
                failure_reason: row.job_failure_reason,
                needs: row.job_needs,
                scheduled_at: None,
                created_at: None,
                started_at: None,
                manual_job: false,
                retried: row.job_retried,
                is_bridge: row.job_is_bridge,
                linked: true,
                downstream_path: Some(downstream_path),
                outdated_deployment: false,
                target_permitted: None,
            },
            Arc::new(JobPresentation {
                path: bridge_project,
                source: bridge_source,
                can_manage: false,
            }),
        );
        job.retried = row.job_retried;
        nodes.push((linked, job));
    }
    Ok((nodes, count))
}

pub(super) async fn downstream_pipelines(
    request: &ApiRequest,
    parent: i64,
    limit: i32,
) -> Result<PipelineConnection> {
    let (nodes, count) = pipeline_links(request, parent, limit, false).await?;
    let mut connection = PipelineConnection::complete(
        nodes
            .into_iter()
            .map(|(mut pipeline, job)| {
                pipeline.source_job = Some(Arc::new(job));
                pipeline
            })
            .collect(),
    );
    connection.count = count;
    Ok(connection)
}

pub(super) async fn upstream_pipeline(
    request: &ApiRequest,
    child: i64,
) -> Result<Option<Pipeline>> {
    Ok(pipeline_links(request, child, 1, true)
        .await?
        .0
        .pop()
        .map(|(pipeline, _)| pipeline))
}

pub(super) async fn source_job(request: &ApiRequest, child: i64) -> Result<Option<CiJob>> {
    Ok(pipeline_links(request, child, 1, true)
        .await?
        .0
        .pop()
        .map(|(_, job)| job))
}

fn cancelable(status: &str) -> bool {
    matches!(
        status,
        "created"
            | "pending"
            | "running"
            | "manual"
            | "scheduled"
            | "preparing"
            | "waiting_for_callback"
            | "waiting_for_resource"
    )
}

impl CiJob {
    fn new(job: GraphJob, presentation: Arc<JobPresentation>) -> Self {
        let scheduling_type = if job.needs.is_some() { "dag" } else { "stage" };
        let (kind, model) = if job.is_bridge {
            (CiJobKind::Bridge, "Bridge")
        } else {
            (CiJobKind::Build, "Build")
        };
        let possible_to_play = matches!(job.status.as_str(), "scheduled" | "manual") && !job.linked;
        Self {
            id: ID(format!("gid://gitlab/Ci::{model}/{}", job.id)),
            name: job.name,
            kind,
            retried: job.retried,
            scheduled: job.status == "scheduled",
            scheduled_at: job.scheduled_at.map(|time| Time(time, SecondsFormat::Secs)),
            scheduling_type,
            manual_job: job.manual_job,
            created_at: job.created_at.map(Time::millis),
            started_at: job.started_at.map(Time::millis),
            needs: CiBuildNeedConnection {
                nodes: job
                    .needs
                    .unwrap_or_default()
                    .into_iter()
                    .enumerate()
                    .map(|(index, name)| CiBuildNeed {
                        id: ID(format!("gid://gitlab/Ci::BuildNeed/{}:{index}", job.id)),
                        name,
                    })
                    .collect(),
            },
            number: job.id,
            status: job.status,
            allow_failure: job.allow_failure,
            failure_reason: job.failure_reason,
            possible_to_play,
            outdated_deployment: job.outdated_deployment,
            target_permitted: job.target_permitted.unwrap_or(true),
            downstream_path: job.downstream_path,
            presentation,
            parent_pipeline: None,
            inventory: None,
        }
    }

    fn status_for(&self, parent: &str) -> DetailedStatus {
        let number = self.number;
        let group = if self.status == "failed" && self.allow_failure {
            "failed-with-warnings"
        } else {
            &self.status
        };
        let mut status = DetailedStatus::new(group, format!("{number}-{parent}"));
        let job_path = format!("{}/-/jobs/{number}", self.presentation.path);
        let (presenter, details_path) = match self.kind {
            CiJobKind::Build => ("BuildPresenter", Some(job_path.clone())),
            CiJobKind::Bridge => ("BridgePresenter", self.downstream_path.clone()),
        };
        status.has_details = details_path.is_some();
        status.details_path = details_path;
        status.tooltip = Some(match self.failure_reason.as_deref() {
            Some("script_failure") => failed_tooltip(status.label, "script failure"),
            Some("job_execution_timeout" | "job_execution_server_timeout") => {
                failed_tooltip(status.label, "job execution timeout")
            }
            Some("failed_outdated_deployment_job") => {
                failed_tooltip(status.label, "failed outdated deployment job")
            }
            _ => status.label.into(),
        });
        if self.presentation.can_manage && !self.outdated_deployment {
            let action = match self.status.as_str() {
                "success" | "failed" | "canceled" | "canceling" => {
                    Some(("retry", "Run again", "Run this job again"))
                }
                "created" | "pending" | "running" if self.kind == CiJobKind::Build => {
                    Some(("cancel", "Cancel", "Cancel this job"))
                }
                "scheduled" => Some(("time-out", "Unschedule", "Unschedule job")),
                "manual" if self.possible_to_play && self.target_permitted => {
                    Some(("play", "Run", "Run job"))
                }
                _ => None,
            };
            if let Some((icon, title, button_title)) = action {
                let route = if icon == "time-out" {
                    status.label = "unschedule action";
                    "unschedule"
                } else {
                    if icon == "play" {
                        status.label = "manual play action";
                    }
                    icon
                };
                status.action = Some(StatusAction {
                    method: "post",
                    id: format!("Ci::{presenter}-{group}-{number}"),
                    path: format!("{job_path}/{route}"),
                    icon,
                    title,
                    button_title,
                    confirmation_message: None,
                });
            }
        }
        status
    }
}

fn failed_tooltip(label: &str, reason: &str) -> String {
    if label == "failed" {
        format!("Failed - ({reason})")
    } else {
        format!("Failed - ({reason}) (allowed to fail)")
    }
}

fn composite<'a>(jobs: impl Iterator<Item = &'a CiJob>) -> &'static str {
    let statuses: BTreeSet<&str> = jobs
        .map(|job| match (job.status.as_str(), job.allow_failure) {
            ("failed" | "canceled", true) => "warning",
            ("manual", true) => "ignored",
            (status, _) => status,
        })
        .collect();
    let only = |allowed: &[&str]| statuses.iter().all(|status| allowed.contains(status));
    if only(&["skipped", "ignored"]) {
        "skipped"
    } else if only(&["success", "skipped", "warning", "ignored"]) {
        if statuses.contains("warning") {
            "success-with-warnings"
        } else {
            "success"
        }
    } else if only(&["created", "warning", "ignored"]) {
        "created"
    } else if only(&["canceled", "success", "skipped", "warning", "ignored"]) {
        "canceled"
    } else if only(&["pending", "created", "skipped", "warning", "ignored"]) {
        "pending"
    } else if statuses.contains("running") || statuses.contains("pending") {
        "running"
    } else if statuses.contains("manual") {
        "manual"
    } else if statuses.contains("scheduled") {
        "scheduled"
    } else if statuses.contains("created") {
        "running"
    } else if statuses.contains("canceling") {
        "canceling"
    } else {
        "failed"
    }
}

fn compare_job_names(left: &str, right: &str) -> Ordering {
    let chunks = |a: &u8, b: &u8| a.is_ascii_digit() == b.is_ascii_digit();
    fn trim_zeros(digits: &[u8]) -> &[u8] {
        let start = digits
            .iter()
            .position(|&c| c != b'0')
            .unwrap_or(digits.len());
        &digits[start..]
    }
    for (a, b) in left
        .as_bytes()
        .chunk_by(chunks)
        .zip(right.as_bytes().chunk_by(chunks))
    {
        let order = if a[0].is_ascii_digit() && b[0].is_ascii_digit() {
            let (a, b) = (trim_zeros(a), trim_zeros(b));
            a.len().cmp(&b.len()).then_with(|| a.cmp(b))
        } else {
            a.cmp(b)
        };
        if order != Ordering::Equal {
            return order;
        }
    }
    left.cmp(right)
}

fn stage_groups(
    pipeline: i64,
    jobs: Vec<GraphJob>,
    presentation: Arc<JobPresentation>,
) -> Result<CiStageConnection> {
    if jobs.len() > MAX_JOBS as usize {
        return Err(Error::new("This pipeline topology is unavailable"));
    }
    let mut stages: BTreeMap<(i32, String), BTreeMap<String, Vec<CiJob>>> = BTreeMap::new();
    for job in jobs {
        let group = crate::ci::parallel::group_name(&job.name).to_owned();
        stages
            .entry((job.stage_index, job.stage.clone()))
            .or_default()
            .entry(group)
            .or_default()
            .push(CiJob::new(job, presentation.clone()));
    }
    Ok(CiStageConnection {
        nodes: stages
            .into_iter()
            .map(|((index, name), groups)| {
                let key = format!("{pipeline}:{index}");
                let mut groups: Vec<_> = groups
                    .into_iter()
                    .map(|(name, mut jobs)| {
                        jobs.sort_by(|a, b| compare_job_names(&a.name, &b.name));
                        let group_key = format!("{key}-{name}");
                        CiGroup {
                            id: format!("gid://gitlab/Ci::Group/{group_key}"),
                            name,
                            size: jobs.len(),
                            key: group_key,
                            jobs: CiJobConnection {
                                count: jobs.len() as i64,
                                nodes: jobs,
                                page_info: None,
                            },
                        }
                    })
                    .collect();
                groups.sort_by(|a, b| {
                    compare_job_names(&a.jobs.nodes[0].name, &b.jobs.nodes[0].name)
                });
                CiStage {
                    id: ID(format!("gid://gitlab/Ci::Stage/{key}")),
                    name,
                    key,
                    pipeline_path: format!("{}/-/pipelines/{pipeline}", presentation.path),
                    groups: CiGroupConnection { nodes: groups },
                }
            })
            .collect(),
    })
}

#[derive(sqlx::FromRow)]
pub(super) struct GraphPipeline {
    pub(super) id: i64,
    pub(super) status: String,
    pub(super) sha: String,
    pub(super) source: String,
    pub(super) branch: String,
    pub(super) tag: bool,
    pub(super) role: String,
    pub(super) writable: bool,
    uses_needs: Option<bool>,
    retryable: Option<bool>,
}

fn pipeline_iid(iid: &ID) -> Result<i64> {
    iid.as_str()
        .parse::<i64>()
        .ok()
        .filter(|iid| *iid > 0)
        .ok_or_else(|| Error::new("Invalid pipeline IID"))
}

pub(super) async fn guest_summary(
    ctx: &Context<'_>,
    project: &Project,
    iid: ID,
) -> Result<Option<Pipeline>> {
    use crate::v4::ci_visibility::{Level, Settings};

    let request = ctx.data::<ApiRequest>()?;
    let Ok(iid) = pipeline_iid(&iid) else {
        return Ok(None);
    };
    if request.actor.is_empty() || project.visibility != "private" || project.role != "guest" {
        return Ok(None);
    }
    // Read policy, effective membership and status in one snapshot. Do not select
    // Git metadata, pipeline variables, jobs or the triggering account.
    let row: Option<(i64, String, bool, Level, i32)> = sqlx::query_as(
        "SELECT c.id,c.status,p.public_jobs,p.builds_access_level,
                greatest(a.direct_level,a.group_level)
         FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id
         JOIN project_membership a ON a.id=p.id AND a.actor=$3 AND a.role='guest'
         WHERE c.project_id=$1 AND c.iid=$2 AND p.ready AND p.visibility='private'
           AND p.public_jobs IS NOT NULL AND p.builds_access_level IS NOT NULL",
    )
    .bind(project.id)
    .bind(iid)
    .bind(&request.actor)
    .fetch_optional(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?;
    let Some((id, status, public_jobs, builds_access_level, level)) = row else {
        return Ok(None);
    };
    let settings = Settings {
        public_jobs,
        builds_access_level,
    };
    if !settings.permits("private", Some(level)) {
        return Ok(None);
    }
    let mut result = Pipeline::summary(id, &status);
    result.iid = Some(iid.to_string());
    *result.header = pipeline_header::Fields::status_summary(&status);
    Ok(Some(result))
}

pub(super) async fn pipeline(
    ctx: &Context<'_>,
    project: &Project,
    iid: ID,
) -> Result<Option<Pipeline>> {
    let iid = pipeline_iid(&iid)?;
    let request = ctx.data::<ApiRequest>()?;
    pipeline_for(request, project, iid, &ctx.look_ahead(), false).await
}

pub(super) async fn pipeline_for(
    request: &ApiRequest,
    project: &Project,
    iid: i64,
    fields: &Lookahead<'_>,
    read_only: bool,
) -> Result<Option<Pipeline>> {
    match super::super::ci_visibility::existing_reader(&request.app.db, project).await {
        Ok(()) => {}
        Err(error) if error.0 == axum::http::StatusCode::FORBIDDEN => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    }
    let stages = fields.field("stages");
    let jobs = stages
        .field("nodes")
        .field("groups")
        .field("nodes")
        .field("jobs")
        .field("nodes");
    let want_job_actions =
        jobs.field("detailedStatus").field("action").exists() || jobs.field("canPlayJob").exists();
    let mut tx = issues::snapshot(&request.app.db)
        .await
        .map_err(graphql_error)?;
    let row: Option<GraphPipeline> = sqlx::query_as(
        "SELECT c.id,c.status,c.sha,c.source,c.branch,c.tag,a.role,
           (NOT c.imported_history AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)) writable,
           CASE WHEN $4 THEN EXISTS(SELECT FROM ci_jobs WHERE pipeline_id=c.id AND needs IS NOT NULL) END uses_needs,
           CASE WHEN $5 THEN NOT c.imported_history AND EXISTS(
               SELECT FROM ci_jobs WHERE pipeline_id=c.id AND NOT retried AND status IN ('failed','canceled')
           ) END retryable
         FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id JOIN project_access a ON a.id=p.id
         WHERE c.project_id=$1 AND c.iid=$2 AND a.actor=$3
           AND greatest(a.direct_level,a.group_level)>=20",
    )
    .bind(project.id)
    .bind(iid)
    .bind(&request.actor)
    .bind(fields.field("usesNeeds").exists())
    .bind(fields.field("retryable").exists())
    .fetch_optional(&mut *tx)
    .await
    .map_err(|error| graphql_error(internal(error)))?;
    let Some(mut row) = row else {
        return Ok(None);
    };
    let path = format!("/{}/{}", project.owner, project.name);
    if read_only {
        row.writable = false;
    }
    let mut pipeline = Pipeline::new(row.id, &row.status, &path);
    pipeline.sha = Some(row.sha.clone());
    pipeline.iid = Some(iid.to_string());
    pipeline.uses_needs = row.uses_needs;
    pipeline.cancelable = Some(!read_only && cancelable(&row.status));
    pipeline.retryable = row.retryable.map(|value| !read_only && value);
    if fields.field("project").exists() {
        pipeline.project = Some(Box::new(ProjectObject::new(project.clone())));
    }
    let header = if pipeline_header::Fields::requested(fields) {
        Some(pipeline_header::load(&mut tx, row.id).await?)
    } else {
        None
    };
    let graph_jobs = if stages.exists() {
        Some(sqlx::query_as::<_, GraphJob>(
            "SELECT j.id,j.name,j.stage,j.stage_index,j.status,j.allow_failure,j.failure_reason,j.needs,j.scheduled_at,
                j.created_at,j.started_at,j.manual_job,j.retried,
                ci_job_has_outdated_deployment(j.id) AS outdated_deployment,
                j.bridge_includes IS NOT NULL AS is_bridge,j.downstream_pipeline_id IS NOT NULL AS linked,
                CASE WHEN a.id IS NOT NULL THEN '/' || p.owner || '/' || p.name || '/-/pipelines/' || c.id END AS downstream_path
             FROM ci_jobs j LEFT JOIN ci_pipelines c ON c.id=j.downstream_pipeline_id
             LEFT JOIN forge_projects p ON p.id=c.project_id AND p.ready AND p.builds_access_level IS DISTINCT FROM 'disabled'
             LEFT JOIN project_access a ON a.id=p.id AND a.actor=$3 AND greatest(a.direct_level,a.group_level)>=20
             WHERE j.pipeline_id=$1 AND NOT j.retried
             ORDER BY j.stage_index,j.name COLLATE \"C\",j.id LIMIT $2",
        ).bind(row.id).bind(MAX_JOBS + 1).bind(&request.actor).fetch_all(&mut *tx).await
        .map_err(|error| graphql_error(internal(error)))?)
    } else {
        None
    };
    tx.commit()
        .await
        .map_err(|error| graphql_error(internal(error)))?;
    if let Some(header) = header {
        header
            .attach(&mut pipeline, request, project, &row, &path, fields)
            .await?;
    }
    if let Some(mut jobs) = graph_jobs {
        let role = Permission::from_role(&row.role).map_err(graphql_error)?;
        let can_manage = if want_job_actions && row.writable && role >= Permission::Write {
            let repo = Repo::authorized(&request.app, request.actor.clone(), project.id, role)
                .map_err(graphql_error)?;
            pipeline_create::ref_allowed(&repo, &row.branch, row.tag, role)
                .await
                .map_err(graphql_error)?
        } else {
            false
        };
        let is_manual_bridge =
            |job: &GraphJob| job.is_bridge && job.status == "manual" && !job.linked;
        if can_manage && jobs.iter().any(is_manual_bridge) {
            let mut connection = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            for job in &mut jobs {
                if !is_manual_bridge(job) {
                    continue;
                }
                job.target_permitted = Some(
                    crate::ci::children::manual_bridge_can_play(
                        &request.app,
                        &mut connection,
                        project.id,
                        row.id,
                        job.id,
                        &request.actor,
                    )
                    .await
                    .map_err(graphql_error)?,
                );
            }
        }
        let presentation = Arc::new(JobPresentation {
            path,
            source: row.source,
            can_manage,
        });
        pipeline.stages = Some(stage_groups(row.id, jobs, presentation)?);
    }
    Ok(Some(pipeline))
}

#[cfg(test)]
#[test]
fn retry_action_requires_current_job_and_write_access_to_project_and_ref() {
    let action = |role, writable, retried, ref_allowed, outdated_deployment| {
        let job = GraphJob {
            id: 21,
            status: "success".into(),
            retried,
            outdated_deployment,
            ..Default::default()
        };
        let presentation = Arc::new(JobPresentation {
            path: "/owner/project".into(),
            source: "api".into(),
            can_manage: may_manage_jobs(writable, role, retried) && ref_allowed,
        });
        CiJob::new(job, presentation).status_for("21").action
    };
    let retry = action(Permission::Manage, true, false, true, false).unwrap();
    assert_eq!(retry.icon, "retry");
    assert_eq!(retry.path, "/owner/project/-/jobs/21/retry");
    assert!(action(Permission::Read, true, false, true, false).is_none());
    assert!(action(Permission::Manage, false, false, true, false).is_none());
    assert!(action(Permission::Write, true, false, false, false).is_none());
    assert!(action(Permission::Manage, true, true, true, false).is_none());
    assert!(action(Permission::Manage, true, false, true, true).is_none());
}

#[cfg(test)]
#[test]
fn compares_parallel_job_names_numerically() {
    let mut jobs = ["shard 10/10", "shard 2/10", "shard 1/10"];
    jobs.sort_by(|a, b| compare_job_names(a, b));
    assert_eq!(jobs, ["shard 1/10", "shard 2/10", "shard 10/10"]);
}
