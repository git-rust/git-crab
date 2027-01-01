//! CE pipeline list queries and actions. The project pipeline detail resolver
//! supplies each selected node, including its stages and protected-ref checks.
use super::{
    ApiRequest, DENIED, PipelineConnection, PipelineSchedule, graphql_error,
    mr_list::{Pagination, Window},
    pipeline_header, pipeline_needs, schedule_table,
};
use crate::{
    access::internal,
    v4::{
        Project, ci_visibility, issues, pipeline_cancel,
        pipeline_index::{FILTER, Scope},
        pipeline_retry,
    },
};
use async_graphql::{
    Context, Error, ID, InputObject, InputValueError, InputValueResult, Result, Scalar, ScalarType,
    SimpleObject, Value,
    connection::{CursorType, OpaqueCursor, PageInfo},
};
use axum::extract::{Path, State};

const PREFIX: &str = "gid://gitlab/Ci::Pipeline/";

struct PipelineId(i64);

#[Scalar(name = "CiPipelineID")]
impl ScalarType for PipelineId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix(PREFIX)
            .and_then(|v| v.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid CI pipeline global ID"))
    }
    fn to_value(&self) -> Value {
        Value::String(format!("{PREFIX}{}", self.0))
    }
}

pub(super) struct Query {
    pub scope: Scope,
    pub source: Option<String>,
    pub reference: Option<String>,
    pub username: Option<String>,
    pub status: Option<pipeline_header::Status>,
    pub ids: Option<Vec<ID>>,
    pub paging: Pagination,
}

impl Query {
    pub(super) async fn load(
        self,
        ctx: &Context<'_>,
        project: &Project,
    ) -> Result<Option<PipelineConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        if project.direct_level.max(project.group_level) < Some(20) || !project.code_visible() {
            return Ok(None);
        }
        ci_visibility::existing_reader(&request.app.db, project)
            .await
            .map_err(graphql_error)?;
        let window = Window::new(self.paging)?;
        let ids = self
            .ids
            .map(|ids| {
                ids.into_iter()
                    .map(|id| {
                        id.strip_prefix(PREFIX)
                            .unwrap_or(&id)
                            .parse::<i64>()
                            .ok()
                            .filter(|n| *n > 0)
                            .ok_or_else(|| Error::new("Invalid pipeline ID"))
                    })
                    .collect::<Result<Vec<_>>>()
            })
            .transpose()?;
        let status = self
            .status
            .map(|status| format!("{status:?}").to_ascii_lowercase());
        let filter = format!("{FILTER} AND ($8::bigint[] IS NULL OR c.id=ANY($8))");
        let mut tx = issues::snapshot(&request.app.db)
            .await
            .map_err(graphql_error)?;
        let bind = |sql| {
            sqlx::query_scalar::<_, i64>(sql)
                .bind(project.id)
                .bind(self.scope.tag())
                .bind(matches!(self.scope, Scope::Finished))
                .bind(&self.reference)
                .bind(&status)
                .bind(&self.source)
                .bind(&self.username)
                .bind(&ids)
        };
        let count_sql = format!("SELECT count(*) {filter}");
        let count = bind(&count_sql)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        let (offset, size) = window.bounds(count);
        let fields = ctx.look_ahead().field("nodes");
        let mut nodes = Vec::new();
        if fields.exists() {
            let sql = format!("SELECT c.iid {filter} ORDER BY c.id DESC LIMIT $9 OFFSET $10");
            let iids = bind(&sql)
                .bind(size)
                .bind(offset)
                .fetch_all(&mut *tx)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            tx.commit().await.map_err(internal).map_err(graphql_error)?;
            for iid in iids {
                if let Some(node) =
                    pipeline_needs::pipeline_for(request, project, iid, &fields, false).await?
                {
                    nodes.push(node);
                }
            }
        }
        let end = offset + nodes.len() as i64;
        Ok(Some(PipelineConnection {
            count: count.min(i64::from(i32::MAX)) as i32,
            nodes,
            page_info: PageInfo {
                has_previous_page: offset > 0,
                has_next_page: end < count,
                start_cursor: (end > offset).then(|| OpaqueCursor(offset).encode_cursor()),
                end_cursor: (end > offset).then(|| OpaqueCursor(end - 1).encode_cursor()),
            },
        }))
    }
}

pub(super) async fn schedule(ctx: &Context<'_>, number: i64) -> Result<Option<PipelineSchedule>> {
    let request = ctx.data::<ApiRequest>()?;
    let Some((project, id)) = sqlx::query_as::<_, (i64, i64)>(
        "SELECT p.api_id,c.schedule_id FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id
         WHERE c.id=$1 AND c.schedule_id IS NOT NULL",
    )
    .bind(number)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?
    else {
        return Ok(None);
    };
    let query = schedule_table::PageRequest {
        ids: Some(vec![ID(id.to_string())]),
        first: Some(1),
        status: None,
        sort: None,
        after: None,
        before: None,
        last: None,
    };
    Ok(query
        .load(ctx, project)
        .await?
        .and_then(|mut result| result.edges.pop().map(|edge| edge.node)))
}

#[derive(InputObject)]
pub(super) struct PipelineCancelInput {
    id: PipelineId,
}
#[derive(InputObject)]
pub(super) struct PipelineRetryInput {
    id: PipelineId,
}

#[derive(SimpleObject)]
pub(super) struct PipelineActionPayload {
    errors: Vec<String>,
}

async fn project(request: &ApiRequest, id: i64) -> Result<String> {
    sqlx::query_scalar::<_,String>("SELECT p.api_id::text FROM ci_pipelines c JOIN project_access p ON p.id=c.project_id WHERE c.id=$1 AND p.actor=$2")
        .bind(id).bind(&request.actor).fetch_optional(&request.app.db).await.map_err(internal).map_err(graphql_error)?
        .ok_or_else(||Error::new(DENIED))
}

pub(super) async fn cancel(
    ctx: &Context<'_>,
    input: PipelineCancelInput,
) -> Result<PipelineActionPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let id = input.id.0;
    let project = project(request, id).await?;
    pipeline_cancel::cancel(
        &request.app,
        &project,
        &request.headers,
        pipeline_cancel::Target::Pipeline(id),
        false,
    )
    .await
    .map_err(graphql_error)?;
    Ok(PipelineActionPayload { errors: vec![] })
}

pub(super) async fn retry(
    ctx: &Context<'_>,
    input: PipelineRetryInput,
) -> Result<PipelineActionPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let id = input.id.0;
    let project = project(request, id).await?;
    let _ = pipeline_retry::pipeline(
        State(request.app.clone()),
        Path((project, id)),
        request.headers.clone(),
    )
    .await
    .map_err(graphql_error)?;
    Ok(PipelineActionPayload { errors: vec![] })
}
