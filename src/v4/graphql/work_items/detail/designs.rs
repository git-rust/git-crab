pub(in crate::v4::graphql) mod upload;
mod version;
use super::{
    ApiRequest, PipelineUser, Time, TodoConnection, TodoState, WidgetType, graphql_error, internal,
    resources::page,
};
use crate::v4::graphql::mr_list::Pagination;
use async_graphql::{
    Context, Enum, ID, InputValueError, InputValueResult, Object, Result, Scalar, ScalarType,
    SimpleObject, Value,
    connection::{Connection, OpaqueCursor},
};
pub(in crate::v4::graphql) use version::DesignManagement;

#[derive(Clone, Copy)]
pub(super) struct WorkItemWidgetDesigns {
    pub project: uuid::Uuid,
    pub issue: i64,
}

#[Object]
impl WorkItemWidgetDesigns {
    #[graphql(name = "type")]
    pub(super) async fn kind(&self) -> WidgetType {
        WidgetType::Designs
    }

    async fn design_collection(&self) -> Option<DesignCollection> {
        Some(DesignCollection(*self))
    }
}

struct VersionId(i64);

#[Scalar(name = "DesignManagementVersionID")]
impl ScalarType for VersionId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix("gid://gitlab/DesignManagement::Version/")
            .and_then(|id| id.parse().ok())
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid design version ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/DesignManagement::Version/{}", self.0))
    }
}

#[derive(Enum, Clone, Copy, Eq, PartialEq)]
enum DesignCollectionCopyState {
    Ready,
    InProgress,
    Error,
}

#[derive(Enum, Clone, Copy, Eq, PartialEq)]
enum DesignVersionEvent {
    None,
    Creation,
    Modification,
    Deletion,
}

#[derive(SimpleObject)]
struct DesignVersion {
    id: ID,
    sha: ID,
    created_at: Time,
    author: PipelineUser,
}

#[derive(SimpleObject)]
pub(super) struct DiffRefs {
    pub(super) base_sha: Option<String>,
    pub(super) head_sha: String,
    pub(super) start_sha: String,
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(in crate::v4::graphql) struct Design {
    #[graphql(skip)]
    scope: WorkItemWidgetDesigns,
    #[graphql(skip)]
    pub(super) design_id: i64,
    imported: bool,
    id: ID,
    event: DesignVersionEvent,
    filename: String,
    notes_count: i32,
    image: String,
    #[graphql(name = "imageV432x230")]
    image_v432x230: Option<String>,
    description: Option<String>,
    description_html: Option<String>,
    full_path: ID,
    pub(super) diff_refs: DiffRefs,
}

#[async_graphql::ComplexObject]
impl Design {
    pub(in crate::v4::graphql) async fn name(&self) -> &str {
        &self.filename
    }

    async fn issue(&self, ctx: &Context<'_>) -> Result<Option<super::WorkItem>> {
        super::read_global(ctx, self.scope.issue).await
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn discussions(&self, ctx: &Context<'_>) -> Result<super::notes::DiscussionConnection> {
        super::notes::design::discussions(ctx.data::<ApiRequest>()?, self).await
    }

    async fn versions(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Connection<OpaqueCursor<i64>, DesignVersion>> {
        self.scope
            .versions(
                ctx,
                Some(self.design_id),
                Pagination {
                    after,
                    before,
                    first,
                    last,
                },
            )
            .await
    }

    async fn current_user_todos(
        &self,
        #[graphql(name = "state")] _state: Option<TodoState>,
    ) -> TodoConnection {
        TodoConnection::new(Vec::new())
    }
}

struct DesignCollection(WorkItemWidgetDesigns);

#[derive(sqlx::FromRow)]
struct DesignRow {
    notes_count: i64,
    design_id: i64,
    filename: String,
    iid: i64,
    event: String,
    sha: String,
    base_sha: String,
    path: String,
    imported: bool,
}

#[derive(sqlx::FromRow)]
struct VersionRow {
    id: i64,
    sha: String,
    created_at: chrono::DateTime<chrono::Utc>,
    api_id: i64,
    username: String,
    name: String,
}

#[Object]
impl DesignCollection {
    async fn copy_state(&self) -> Option<DesignCollectionCopyState> {
        Some(DesignCollectionCopyState::Ready)
    }

    async fn designs(
        &self,
        ctx: &Context<'_>,
        at_version: Option<VersionId>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Connection<OpaqueCursor<i64>, Design>> {
        let request = ctx.data::<ApiRequest>()?;
        let designs = self
            .0
            .load(request, at_version.map(|id| id.0), None)
            .await?;
        page(
            designs,
            Pagination {
                after,
                before,
                first,
                last,
            },
        )
    }

    async fn versions(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Connection<OpaqueCursor<i64>, DesignVersion>> {
        self.0
            .versions(
                ctx,
                None,
                Pagination {
                    after,
                    before,
                    first,
                    last,
                },
            )
            .await
    }
}

impl WorkItemWidgetDesigns {
    async fn load(
        self,
        request: &ApiRequest,
        at_version: Option<i64>,
        ids: Option<&[i64]>,
    ) -> Result<Vec<Design>> {
        let rows: Vec<DesignRow> = sqlx::query_as(
            "SELECT d.*,original.imported,p.owner||'/'||p.name AS path,
              (SELECT count(*) FROM issue_design_discussions t JOIN issue_design_notes n
                ON n.discussion_id=t.id WHERE t.design_id=d.design_id
                  AND ($4::bigint IS NULL OR t.version_id <= $4)) AS notes_count
            FROM forge_issue_designs($1,$2,$3,$4) d JOIN forge_projects p ON p.id=$2
            JOIN issue_designs original ON original.id=d.design_id
            WHERE ($5::bigint[] IS NULL OR d.design_id=ANY($5))
            ORDER BY array_position($5,d.design_id),d.position_value,d.design_id",
        )
        .bind(&request.actor)
        .bind(self.project)
        .bind(self.issue)
        .bind(at_version)
        .bind(ids)
        .fetch_all(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        let origin = request.app.origin.origin().ascii_serialization();
        Ok(rows
            .into_iter()
            .map(|row| Design {
                scope: self,
                design_id: row.design_id,
                imported: row.imported,
                id: ID(format!(
                    "gid://gitlab/DesignManagement::Design/{}",
                    row.design_id
                )),
                event: match row.event.as_str() {
                    "creation" => DesignVersionEvent::Creation,
                    "modification" => DesignVersionEvent::Modification,
                    _ => DesignVersionEvent::None,
                },
                full_path: ID(format!("designs/issue-{}/{}", row.iid, row.filename)),
                image: format!(
                    "{origin}/{}/-/design_management/designs/{}/{}/raw_image",
                    row.path, row.design_id, row.sha
                ),
                filename: row.filename,
                notes_count: super::count(row.notes_count),
                image_v432x230: None,
                description: None,
                description_html: None,
                diff_refs: DiffRefs {
                    base_sha: Some(row.base_sha.clone()),
                    start_sha: row.base_sha,
                    head_sha: row.sha,
                },
            })
            .collect())
    }
    async fn versions(
        &self,
        ctx: &Context<'_>,
        design: Option<i64>,
        pagination: Pagination,
    ) -> Result<Connection<OpaqueCursor<i64>, DesignVersion>> {
        let request = ctx.data::<ApiRequest>()?;
        let rows:Vec<VersionRow>=sqlx::query_as("SELECT v.id,v.sha,v.created_at,a.api_id,a.username,coalesce(a.display_name,a.username) AS name
            FROM forge_readable_issues($1,$2) i JOIN issue_design_versions v ON v.issue_id=i.id
            JOIN accounts a ON a.username=v.author WHERE i.id=$3
            AND ($4::bigint IS NULL OR EXISTS (SELECT FROM issue_design_actions da
                WHERE da.design_id=$4 AND da.version_id=v.id))
            ORDER BY v.id DESC")
            .bind(&request.actor).bind(self.project).bind(self.issue).bind(design)
            .fetch_all(&request.app.db).await.map_err(internal).map_err(graphql_error)?;
        let versions = rows.into_iter().map(|row| row.version(request)).collect();
        page(versions, pagination)
    }
}
