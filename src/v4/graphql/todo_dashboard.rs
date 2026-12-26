//! CE dashboard and home widget. Visibility is shared with the REST to-do list.
use super::{
    ApiRequest, DENIED, ProjectObject, ScheduleOwner, Time,
    boards::{self, label_lists::cards},
    graphql_error,
    mr_list::{self, todos::TodoState},
    work_items::detail::{WorkItem, designs::Design},
};
use crate::{
    access::internal,
    v4::{
        PROJECT_FIELDS, Project, issues,
        personal::{AWAKE, TODO_FROM},
    },
    web::escape,
};
use async_graphql::{
    ComplexObject, Context, Enum, Error, ID, InputType, Interface, Object, Result, SimpleObject,
    connection::{self, CursorType, OpaqueCursor, PageInfo},
};
use chrono::{DateTime, Utc};
use sqlx::{Arguments, Postgres, QueryBuilder, postgres::PgArguments};
use tokio::sync::OnceCell;

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
#[graphql(rename_items = "snake_case")]
pub(super) enum TodoActionEnum {
    Assigned,
    ReviewRequested,
    Mentioned,
    BuildFailed,
    Marked,
    ApprovalRequired,
    Unmergeable,
    DirectlyAddressed,
    MemberAccessRequested,
    ReviewSubmitted,
    ReviewApproved,
    ReviewChangesRequested,
    SshKeyExpired,
    SshKeyExpiringSoon,
    TransferFailed,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(super) enum TodoTargetEnum {
    Issue,
    #[graphql(name = "WORKITEM")]
    WorkItem,
    #[graphql(name = "MERGEREQUEST")]
    MergeRequest,
    Commit,
    Design,
    Alert,
    Project,
    Namespace,
    Key,
    #[graphql(name = "WIKIPAGEMETA")]
    WikiPageMeta,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum, Default)]
pub(super) enum TodoSort {
    #[default]
    CreatedDesc,
    CreatedAsc,
    UpdatedDesc,
    UpdatedAsc,
    LabelPriorityAsc,
    LabelPriorityDesc,
}

impl TodoSort {
    fn order(self) -> &'static str {
        match self {
            Self::CreatedAsc => "t.created_at ASC, t.id ASC",
            Self::CreatedDesc => "t.created_at DESC, t.id DESC",
            Self::UpdatedAsc => "coalesce(t.done_at,t.created_at) ASC, t.id ASC",
            Self::UpdatedDesc => "coalesce(t.done_at,t.created_at) DESC, t.id DESC",
            Self::LabelPriorityAsc => "label_priority ASC NULLS LAST, t.id DESC",
            Self::LabelPriorityDesc => "label_priority DESC NULLS LAST, t.id DESC",
        }
    }
}

pub(super) struct Filters {
    pub state: Option<Vec<TodoState>>,
    pub is_snoozed: Option<bool>,
    pub project_id: Option<Vec<ID>>,
    pub group_id: Option<Vec<ID>>,
    pub author_id: Option<Vec<ID>>,
    pub action: Option<Vec<TodoActionEnum>>,
    pub kind: Option<Vec<TodoTargetEnum>>,
    pub sort: Option<TodoSort>,
}

fn ids(input: &[ID], model: &str) -> Result<Vec<i64>> {
    let prefix = format!("gid://gitlab/{model}/");
    input
        .iter()
        .map(|value| {
            value
                .strip_prefix(&prefix)
                .unwrap_or(value.as_str())
                .parse::<i64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or_else(|| Error::new("Invalid to-do filter ID"))
        })
        .collect()
}

const PRIORITY: &str = ",(SELECT min(l.priority) FROM project_labels l WHERE l.id IN (
    SELECT label_id FROM issue_labels WHERE project_id=t.project_id AND issue_iid=t.issue_iid
    UNION ALL SELECT label_id FROM review_labels WHERE project_id=t.project_id AND review_iid=t.review_iid
)) AS label_priority";

impl Filters {
    fn select<'a>(&self, actor: &'a str, fields: &str) -> Result<QueryBuilder<'a, Postgres>> {
        let mut args = PgArguments::default();
        args.add(actor).map_err(|_| Error::new(DENIED))?;
        let mut q = QueryBuilder::with_arguments(format!("SELECT {fields} {TODO_FROM}"), args);
        let states = self.state.as_deref().unwrap_or_default();
        if !states.contains(&TodoState::Done) {
            q.push(" AND t.done_at IS NULL");
        } else if !states.contains(&TodoState::Pending) {
            q.push(" AND t.done_at IS NOT NULL");
        }
        q.push(" AND ");
        if self.is_snoozed.unwrap_or(false) {
            q.push("NOT ");
        }
        q.push(AWAKE);
        for (values, model, column) in [
            (&self.project_id, "Project", "p.api_id"),
            (&self.author_id, "User", "u.api_id"),
        ] {
            if let Some(values) = values.as_ref().filter(|v| !v.is_empty()) {
                q.push(" AND ")
                    .push(column)
                    .push("=ANY(")
                    .push_bind(ids(values, model)?)
                    .push(")");
            }
        }
        if let Some(groups) = self.group_id.as_ref().filter(|v| !v.is_empty()) {
            q.push(" AND n.traversal_ids && ")
                .push_bind(ids(groups, "Group")?);
        }
        if let Some(actions) = self.action.as_ref().filter(|v| !v.is_empty()) {
            let names = actions
                .iter()
                .map(|action| action.to_value().to_string())
                .collect::<Vec<_>>();
            q.push(" AND t.action=ANY(").push_bind(names).push(")");
        }
        if let Some(kinds) = self.kind.as_ref().filter(|v| !v.is_empty()) {
            let names = kinds
                .iter()
                .filter_map(|kind| match kind {
                    TodoTargetEnum::WorkItem | TodoTargetEnum::Issue => Some("Issue"),
                    TodoTargetEnum::MergeRequest => Some("MergeRequest"),
                    _ => None,
                })
                .collect::<Vec<_>>();
            q.push(" AND i.kind=ANY(").push_bind(names).push(")");
        }
        Ok(q)
    }
}

#[derive(sqlx::FromRow)]
struct Row {
    todo_id: i64,
    created_at: DateTime<Utc>,
    done_at: Option<DateTime<Utc>>,
    snoozed_until: Option<DateTime<Utc>>,
    title: String,
    iid: i64,
    kind: String,
    action: String,
    author_id: i64,
    author_name: String,
    author_display: String,
    note_id: Option<i64>,
    graphql_note_id: Option<i64>,
    note_body: Option<String>,
    #[sqlx(flatten)]
    project: Project,
}

const FIELDS: &str =
    "t.id AS todo_id,t.created_at,t.done_at,t.snoozed_until,i.title,i.iid,i.kind,t.action,
    u.api_id AS author_id,t.author_name,coalesce(u.display_name,u.username) AS author_display,
    coalesce(note.id,c.id) AS note_id,coalesce(note.id,c.legacy_graphql_id,c.id) AS graphql_note_id,
    coalesce(note.body,c.body) AS note_body";

#[derive(SimpleObject)]
#[graphql(complex)]
pub(super) struct Todo {
    id: ID,
    state: TodoState,
    #[graphql(skip)]
    key: i64,
    #[graphql(skip)]
    row: OnceCell<Row>,
}

impl Todo {
    pub(super) fn new(id: i64, done: bool) -> Self {
        Self {
            id: ID(format!("gid://gitlab/Todo/{id}")),
            state: if done {
                TodoState::Done
            } else {
                TodoState::Pending
            },
            key: id,
            row: OnceCell::new(),
        }
    }

    fn from_row(row: Row) -> Self {
        let mut todo = Self::new(row.todo_id, row.done_at.is_some());
        todo.row = OnceCell::new_with(Some(row));
        todo
    }

    // Sidebar and mutation responses normally select only id and state.
    async fn details(&self, ctx: &Context<'_>) -> Result<&Row> {
        self.row
            .get_or_try_init(|| async {
                let req = ctx.data::<ApiRequest>()?;
                sqlx::query_as(&format!(
                    "SELECT {FIELDS},{PROJECT_FIELDS} {TODO_FROM} AND t.id=$2"
                ))
                .bind(&req.actor)
                .bind(self.key)
                .fetch_optional(&req.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)?
                .ok_or_else(|| Error::new(DENIED))
            })
            .await
    }
}

#[derive(SimpleObject)]
struct TodoNote {
    id: ID,
    body_first_line_html: String,
}

// The pinned widget includes fragments for every CE target. GitCrab currently
// stores only issue and merge request assignments, reminders and mentions.
struct AlertManagementAlert {
    name: String,
    status: String,
}

#[Object]
impl AlertManagementAlert {
    async fn name(&self) -> &str {
        &self.name
    }

    async fn status(&self) -> &str {
        &self.status
    }
}

#[derive(Interface)]
#[graphql(field(name = "name", ty = "&str"))]
enum Todoable {
    Issue(Box<cards::Card>),
    MergeRequest(Box<mr_list::MergeRequestObject>),
    WorkItem(Box<WorkItem>),
    Design(Box<Design>),
    Alert(AlertManagementAlert),
}

#[ComplexObject]
impl Todo {
    async fn created_at(&self, ctx: &Context<'_>) -> Result<Time> {
        Ok(Time::millis(self.details(ctx).await?.created_at))
    }
    async fn snoozed_until(&self, ctx: &Context<'_>) -> Result<Option<Time>> {
        Ok(self
            .details(ctx)
            .await?
            .snoozed_until
            .filter(|until| *until > Utc::now())
            .map(Time::millis))
    }
    async fn action(&self, ctx: &Context<'_>) -> Result<&str> {
        Ok(&self.details(ctx).await?.action)
    }
    async fn body(&self, ctx: &Context<'_>) -> Result<&str> {
        let row = self.details(ctx).await?;
        Ok(row.note_body.as_deref().unwrap_or(&row.title))
    }
    async fn author(&self, ctx: &Context<'_>) -> Result<ScheduleOwner> {
        let row = self.details(ctx).await?;
        Ok(ScheduleOwner::account(
            &ctx.data::<ApiRequest>()?.app,
            row.author_id,
            row.author_name.clone(),
            row.author_display.clone(),
        ))
    }
    async fn project(&self, ctx: &Context<'_>) -> Result<ProjectObject> {
        Ok(ProjectObject::new(self.details(ctx).await?.project.clone()))
    }
    async fn group(&self) -> Option<boards::GroupObject> {
        None
    }
    async fn transfer_failed_retry_url(&self) -> Option<String> {
        None
    }
    async fn transfer_failure_reason(&self) -> Option<String> {
        None
    }
    async fn member_access_type(&self) -> Option<String> {
        None
    }
    async fn note(&self, ctx: &Context<'_>) -> Result<Option<TodoNote>> {
        let row = self.details(ctx).await?;
        Ok(row
            .graphql_note_id
            .zip(row.note_body.as_deref())
            .map(|(id, body)| TodoNote {
                id: ID(format!("gid://gitlab/Note/{id}")),
                body_first_line_html: escape(body.lines().next().unwrap_or_default()),
            }))
    }
    async fn target_type(&self, ctx: &Context<'_>) -> Result<TodoTargetEnum> {
        Ok(if self.details(ctx).await?.kind == "Issue" {
            TodoTargetEnum::Issue
        } else {
            TodoTargetEnum::MergeRequest
        })
    }
    async fn target_url(&self, ctx: &Context<'_>) -> Result<String> {
        let row = self.details(ctx).await?;
        let section = if row.kind == "Issue" {
            "work_items"
        } else {
            "merge_requests"
        };
        let note = row
            .note_id
            .map(|id| format!("#note_{id}"))
            .unwrap_or_default();
        Ok(format!(
            "{}{}/{}/-/{section}/{}{note}",
            ctx.data::<ApiRequest>()?.app.origin,
            row.project.owner,
            row.project.name,
            row.iid
        ))
    }
    async fn target_entity(&self, ctx: &Context<'_>) -> Result<Option<Todoable>> {
        let row = self.details(ctx).await?;
        if row.kind == "Issue" {
            let mut page =
                cards::project_issues(ctx, row.project.id, Some(row.iid), None, Some(1)).await?;
            Ok(page
                .edges
                .pop()
                .map(|edge| Todoable::Issue(Box::new(edge.node))))
        } else {
            let project = ProjectObject::new(row.project.clone());
            Ok(mr_list::by_iid(ctx, &project, &row.iid.to_string())
                .await?
                .map(|mr| Todoable::MergeRequest(Box::new(mr))))
        }
    }
}

pub(super) struct TodoConnection {
    total: i64,
    offset: i64,
    nodes: Vec<Todo>,
}

impl TodoConnection {
    pub(super) fn new(rows: Vec<(i64, bool)>) -> Self {
        Self {
            total: rows.len() as i64,
            offset: 0,
            nodes: rows
                .into_iter()
                .map(|(id, done)| Todo::new(id, done))
                .collect(),
        }
    }
}

#[Object]
impl TodoConnection {
    async fn nodes(&self) -> &[Todo] {
        &self.nodes
    }
    async fn count(&self, limit: Option<i32>) -> Result<i64> {
        if limit.is_some_and(|n| n <= 0) {
            return Err(Error::new("To-do count limit must be positive"));
        }
        Ok(limit.map_or(self.total, |n| self.total.min(i64::from(n) + 1)))
    }
    async fn page_info(&self) -> PageInfo {
        let end = self.offset + self.nodes.len() as i64;
        PageInfo {
            has_previous_page: self.offset > 0,
            has_next_page: end < self.total,
            start_cursor: self
                .nodes
                .first()
                .map(|_| OpaqueCursor(self.offset + 1).encode_cursor()),
            end_cursor: self.nodes.last().map(|_| OpaqueCursor(end).encode_cursor()),
        }
    }
}

pub(super) async fn list(
    ctx: &Context<'_>,
    filters: Filters,
    first: Option<i32>,
    last: Option<i32>,
    before: Option<String>,
    after: Option<String>,
) -> Result<TodoConnection> {
    let req = ctx.data::<ApiRequest>()?;
    let look = ctx.look_ahead();
    let data = look.field("nodes").exists() || look.field("pageInfo").exists();
    connection::query_with(
        after,
        before,
        first,
        last,
        |after: Option<OpaqueCursor<i64>>, before: Option<OpaqueCursor<i64>>, first, last| async move {
            let mut tx = issues::snapshot(&req.app.db).await.map_err(graphql_error)?;
            let total: i64 = filters
                .select(&req.actor, "count(*)")?
                .build_query_scalar()
                .fetch_one(&mut *tx)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            let first = last.is_none().then(|| first.unwrap_or(20).min(100));
            let (start, end) = boards::window(total, after, before, first, last.map(|n| n.min(100)));
            let mut nodes = vec![];
            if data && end > start {
                let sort = filters.sort.unwrap_or_default();
                let priority = match sort {
                    TodoSort::LabelPriorityAsc | TodoSort::LabelPriorityDesc => PRIORITY,
                    _ => "",
                };
                let fields = format!("{FIELDS},{PROJECT_FIELDS}{priority}");
                let mut query = filters.select(&req.actor, &fields)?;
                query.push(" ORDER BY ")
                    .push(sort.order())
                    .push(" LIMIT ").push_bind(end - start)
                    .push(" OFFSET ").push_bind(start);
                let rows = query
                    .build_query_as::<Row>()
                    .fetch_all(&mut *tx)
                    .await
                    .map_err(internal)
                    .map_err(graphql_error)?;
                nodes = rows.into_iter().map(Todo::from_row).collect();
            }
            tx.commit().await.map_err(internal).map_err(graphql_error)?;
            Ok::<_, Error>(TodoConnection { total, offset: start, nodes })
        },
    ).await
}
