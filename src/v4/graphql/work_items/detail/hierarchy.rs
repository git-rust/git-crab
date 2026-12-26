use super::{
    ApiRequest, WidgetType, WorkItem, WorkItemCountsByState, WorkItemHierarchyChildren,
    WorkItemHierarchyDepth, WorkItemType, WorkItemTypeCountsByState, count, graphql_error,
    internal, read_global, readable_path,
};
use crate::{
    access::{WebResult, authenticated_v4, lock_token, missing},
    v4::{
        graphql::{
            DENIED,
            mr_list::{Pagination, Window},
            work_items::WorkItemId,
        },
        input::WriteError,
        issues,
    },
};
use async_graphql::{
    Context, Enum, Error, InputObject, MaybeUndefined, Object, Result, SimpleObject,
    connection::{CursorType, OpaqueCursor, PageInfo},
};
use tokio::sync::OnceCell;
use uuid::Uuid;

// Resolve both ends in the same visibility scope, including the roll-up counts.
// The parent is not an entitlement to inspect confidential children.
const VISIBLE_LINKS: &str = "
    FROM work_item_parent_links l
    JOIN forge_readable_issues($1,$2) related
        ON related.id=CASE WHEN l.child_id=$3 THEN l.parent_id ELSE l.child_id END
    WHERE (l.child_id=$3 OR l.parent_id=$3)
      AND EXISTS(SELECT FROM forge_readable_issues($1,$2) source WHERE source.id=$3)";

#[derive(sqlx::FromRow)]
struct Totals {
    parent: Option<i64>,
    children: i64,
    closed: i64,
}

pub(super) struct WorkItemWidgetHierarchy {
    project: Uuid,
    id: i64,
    allows_tasks: bool,
    totals: OnceCell<Totals>,
}

impl WorkItemWidgetHierarchy {
    pub(super) fn new(project: Uuid, id: i64, kind: &str) -> Self {
        Self {
            project,
            id,
            allows_tasks: kind != "task",
            totals: OnceCell::new(),
        }
    }

    async fn totals(&self, ctx: &Context<'_>) -> Result<&Totals> {
        self.totals
            .get_or_try_init(|| async {
                let request = ctx.data::<ApiRequest>()?;
                sqlx::query_as(&format!(
                    "SELECT max(l.parent_id) FILTER (WHERE l.child_id=$3) AS parent,
                        count(*) FILTER (WHERE l.parent_id=$3) AS children,
                        count(*) FILTER (WHERE l.parent_id=$3 AND related.is_closed) AS closed
                 {VISIBLE_LINKS}"
                ))
                .bind(&request.actor)
                .bind(self.project)
                .bind(self.id)
                .fetch_one(&request.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)
            })
            .await
    }
}

#[Object]
impl WorkItemWidgetHierarchy {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::Hierarchy
    }

    async fn has_children(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(self.totals(ctx).await?.children > 0)
    }

    async fn has_parent(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(self.totals(ctx).await?.parent.is_some())
    }

    #[graphql(complexity = "5 + child_complexity")]
    async fn parent(&self, ctx: &Context<'_>) -> Result<Option<WorkItem>> {
        match self.totals(ctx).await?.parent {
            Some(id) => read_global(ctx, id).await,
            None => Ok(None),
        }
    }

    async fn depth_limit_reached_by_type(&self) -> Vec<WorkItemHierarchyDepth> {
        if !self.allows_tasks {
            return Vec::new();
        }
        vec![WorkItemHierarchyDepth {
            work_item_type: WorkItemType::for_kind("task", false),
            depth_limit_reached: false,
        }]
    }

    async fn rolled_up_counts_by_type(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Vec<WorkItemTypeCountsByState>> {
        if !self.allows_tasks {
            return Ok(Vec::new());
        }
        let totals = self.totals(ctx).await?;
        Ok(vec![WorkItemTypeCountsByState {
            work_item_type: WorkItemType::for_kind("task", false),
            counts_by_state: WorkItemCountsByState {
                all: count(totals.children),
                opened: count(totals.children - totals.closed),
                closed: count(totals.closed),
            },
        }])
    }

    #[graphql(complexity = "5 + child_complexity")]
    async fn children(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        last: Option<i32>,
        before: Option<String>,
    ) -> Result<Option<WorkItemHierarchyChildren>> {
        let request = ctx.data::<ApiRequest>()?;
        let total = self.totals(ctx).await?.children;
        let (offset, size) = Window::new(Pagination {
            first,
            after: after.filter(|cursor| !cursor.is_empty()),
            last,
            before: before.filter(|cursor| !cursor.is_empty()),
        })?
        .bounds(total);
        let mut nodes = Vec::new();
        if size > 0 {
            let ids: Vec<i64> = sqlx::query_scalar(&format!(
                "SELECT related.id {VISIBLE_LINKS} AND l.parent_id=$3
                 ORDER BY l.linked_at DESC, l.child_id DESC LIMIT $4 OFFSET $5"
            ))
            .bind(&request.actor)
            .bind(self.project)
            .bind(self.id)
            .bind(size)
            .bind(offset)
            .fetch_all(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
            for id in ids {
                if let Some(item) = read_global(ctx, id).await? {
                    nodes.push(item);
                }
            }
        }
        let end = offset + nodes.len() as i64;
        Ok(Some(WorkItemHierarchyChildren {
            count: count(total),
            page_info: PageInfo {
                start_cursor: nodes.first().map(|_| OpaqueCursor(offset).encode_cursor()),
                end_cursor: nodes.last().map(|_| OpaqueCursor(end - 1).encode_cursor()),
                has_previous_page: offset > 0,
                has_next_page: end < total,
            },
            nodes,
        }))
    }
}

#[derive(InputObject)]
struct WorkItemWidgetHierarchyUpdateInput {
    parent_id: MaybeUndefined<WorkItemId>,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum WorkItemStateEvent {
    Close,
    Reopen,
}

use super::super::create::{
    WorkItemWidgetDescriptionInput, WorkItemWidgetMilestoneInput,
    WorkItemWidgetStartAndDueDateUpdateInput, date_error,
};

#[derive(InputObject)]
pub(in crate::v4::graphql) struct WorkItemUpdateInput {
    id: WorkItemId,
    title: MaybeUndefined<String>,
    description_widget: Option<WorkItemWidgetDescriptionInput>,
    milestone_widget: Option<WorkItemWidgetMilestoneInput>,
    start_and_due_date_widget: Option<WorkItemWidgetStartAndDueDateUpdateInput>,
    hierarchy_widget: Option<WorkItemWidgetHierarchyUpdateInput>,
    state_event: Option<WorkItemStateEvent>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct WorkItemUpdatePayload {
    work_item: Option<WorkItem>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn update(
    ctx: &Context<'_>,
    input: WorkItemUpdateInput,
) -> Result<WorkItemUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let child = input.id.0;
    let (path, iid) = readable_path(request, child)
        .await?
        .ok_or_else(|| Error::new(DENIED))?;
    let edits_content = !input.title.is_undefined()
        || input.description_widget.is_some()
        || input.milestone_widget.is_some()
        || input.start_and_due_date_widget.is_some();
    let error = match (input.hierarchy_widget, input.state_event) {
        (Some(widget), None) if !edits_content => {
            let parent = match widget.parent_id {
                MaybeUndefined::Value(id) => Some(id.0),
                MaybeUndefined::Null => None,
                MaybeUndefined::Undefined => return Err(Error::new("Specify parentId")),
            };
            set_parent(request, &path, child, parent)
                .await
                .map_err(graphql_error)?
        }
        (None, event) if edits_content || event.is_some() => {
            let description = match input.description_widget {
                Some(widget) => Some(widget.description.ok_or_else(|| {
                    Error::new(
                        "One and only one of [description, taskListToggle] arguments is required.",
                    )
                })?),
                None => None,
            };
            let state = event.map(|event| match event {
                WorkItemStateEvent::Close => "close",
                WorkItemStateEvent::Reopen => "reopen",
            });
            let mut edit = issues::Edit::work_item(input.title.into(), description, state);
            if let Some(widget) = input.milestone_widget {
                // In the REST issue editor 0 clears a milestone and None keeps it.
                edit.milestone_id = Some(widget.value()?.unwrap_or(0));
            }
            if let Some(dates) = input.start_and_due_date_widget {
                [edit.start_date, edit.due_date] = dates.fields();
            }
            match issues::edit_report(
                &request.app,
                &request.headers,
                &path,
                iid,
                Some(child),
                edit,
            )
            .await
            {
                Ok(_) => None,
                Err(WriteError::Access(error)) => return Err(graphql_error(error)),
                Err(WriteError::Validation(_, axum::Json(body))) => Some(
                    body["message"]["title"][0]
                        .as_str()
                        .map(|message| format!("Title {message}"))
                        .or_else(|| date_error(&body))
                        .unwrap_or_else(|| "Invalid work item update".to_owned()),
                ),
            }
        }
        (None, None) => return Err(Error::new("Specify a work item change")),
        // Parent links and issue edits have separate transactions. Never commit half a request.
        _ => return Err(Error::new("Update hierarchyWidget separately")),
    };
    let work_item = if error.is_none() {
        read_global(ctx, child).await?
    } else {
        None
    };
    Ok(WorkItemUpdatePayload {
        work_item,
        errors: error.into_iter().collect(),
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(sqlx::FromRow)]
struct Target {
    id: i64,
    iid: i64,
    issue_type: String,
    confidential: bool,
}

async fn set_parent(
    request: &ApiRequest,
    path: &str,
    child_id: i64,
    parent_id: Option<i64>,
) -> WebResult<Option<String>> {
    let (actor, token) = authenticated_v4(&request.app.db, &request.headers).await?;
    let ctx = issues::Context::issue_reader_for(&request.app, actor, path).await?;
    let denied = || {
        let message = if parent_id.is_some() {
            "No matching work item found. Make sure that you are adding a valid work item ID."
        } else {
            "No Work Item Link found"
        };
        Some(message.to_owned())
    };
    if ctx
        .project
        .direct_level
        .max(ctx.project.group_level)
        .is_none()
    {
        return Ok(denied());
    }
    let mut tx = request.app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_membership(&mut tx).await?;
    issues::lock_hierarchy(&mut tx, ctx.project.id).await?;
    let targets: Vec<Target> = sqlx::query_as(
        "SELECT i.id,i.iid,i.issue_type,i.confidential FROM issues i
         JOIN forge_readable_issues($1,$2) readable ON readable.id=i.id
         WHERE i.id=$3 OR i.id=$4 ORDER BY i.id FOR UPDATE OF i",
    )
    .bind(&ctx.actor)
    .bind(ctx.project.id)
    .bind(child_id)
    .bind(parent_id)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    lock_token(&mut tx, &ctx.actor, &token).await?;
    let child = targets
        .iter()
        .find(|t| t.id == child_id)
        .ok_or_else(missing)?;
    let can_update_incident = ctx.permission >= crate::access::Permission::Read;
    let hidden_parent: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM work_item_parent_links l WHERE l.child_id=$3
         AND NOT EXISTS(SELECT FROM forge_readable_issues($1,$2) p WHERE p.id=l.parent_id
                         AND ($4 OR p.issue_type<>'incident')))",
    )
    .bind(&ctx.actor)
    .bind(ctx.project.id)
    .bind(child_id)
    .bind(parent_id.is_some() || can_update_incident)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if hidden_parent {
        return Ok(denied());
    }
    if let Some(id) = parent_id {
        let Some(parent) = targets.iter().find(|t| t.id == id) else {
            return Ok(denied());
        };
        if parent.issue_type == "incident" && !can_update_incident {
            return Ok(denied());
        }
        if child.issue_type != "task" || !matches!(parent.issue_type.as_str(), "issue" | "incident")
        {
            return Ok(Some(format!(
                "#{} cannot be added: it's not allowed to add this type of parent item",
                parent.iid
            )));
        }
        if !child.confidential && parent.confidential {
            return Ok(Some(format!(
                "#{} cannot be added: cannot assign a non-confidential task to a confidential parent. Make the task confidential and try again.",
                parent.iid
            )));
        }
        sqlx::query(
            "INSERT INTO work_item_parent_links(child_id,parent_id) VALUES($1,$2)
             ON CONFLICT(child_id) DO UPDATE SET parent_id=EXCLUDED.parent_id,linked_at=clock_timestamp()
             WHERE work_item_parent_links.parent_id<>EXCLUDED.parent_id"
        ).bind(child_id).bind(id).execute(&mut *tx).await.map_err(internal)?;
    } else {
        sqlx::query("DELETE FROM work_item_parent_links WHERE child_id=$1")
            .bind(child_id)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(None)
}
