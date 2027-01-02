use crate::{
    access::internal,
    v4::{PROJECT_FIELDS, Project, visible_issue::VISIBLE},
};
use async_graphql::{
    ComplexObject, Context, Enum, Error, ID, Interface, Object, Result, SimpleObject,
    connection::{Connection, Edge, OpaqueCursor, query},
};
use chrono::{DateTime, Utc};

use super::{
    ApiRequest, Time, Tracking, WidgetType, WorkItem, WorkItemState, WorkItemWidgetDesigns,
    WorkItemWidgetEmailParticipants, WorkItemWidgetLinkedResources, graphql_error, read,
};

const MAX_LINKS: i64 = 100;

#[derive(Clone, Copy)]
pub(super) struct WorkItemWidgetLinkedItems {
    item_id: i64,
}

impl WorkItemWidgetLinkedItems {
    pub(super) fn new(item_id: i64) -> Self {
        Self { item_id }
    }
}

#[derive(Interface)]
#[graphql(
    name = "WorkItemWidget",
    field(name = "type", method = "kind", ty = "WidgetType")
)]
pub(super) enum WorkItemWidget {
    Description(std::sync::Arc<super::WorkItemWidgetDescription>),
    Designs(WorkItemWidgetDesigns),
    EmailParticipants(WorkItemWidgetEmailParticipants),
    TimeTracking(Tracking),
    LinkedItems(WorkItemWidgetLinkedItems),
    LinkedResources(WorkItemWidgetLinkedResources),
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum WorkItemRelatedLinkType {
    Related,
}

#[derive(sqlx::FromRow)]
struct StoredLink {
    #[sqlx(flatten)]
    project: Project,
    iid: i64,
    link: i64,
    linked_at: DateTime<Utc>,
    is_closed: bool,
}

#[derive(SimpleObject)]
#[graphql(name = "LinkedWorkItemType", complex)]
struct LinkedWorkItem {
    link_id: ID,
    link_type: &'static str,
    link_created_at: Time,
    link_updated_at: Time,
    work_item_state: WorkItemState,
    #[graphql(skip)]
    project: Project,
    #[graphql(skip)]
    iid: String,
}

#[ComplexObject]
impl LinkedWorkItem {
    async fn work_item(&self, ctx: &Context<'_>) -> Result<Option<WorkItem>> {
        read(ctx, &self.project, &self.iid).await
    }
}

#[Object]
impl WorkItemWidgetLinkedItems {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::LinkedItems
    }

    async fn blocked_by_count(&self) -> i32 {
        0
    }

    async fn blocking_count(&self) -> i32 {
        0
    }

    #[graphql(complexity = "5 + child_complexity")]
    async fn linked_items(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
        filter: Option<WorkItemRelatedLinkType>,
    ) -> Result<Connection<OpaqueCursor<i64>, LinkedWorkItem>> {
        if first.is_some() && last.is_some() {
            return Err(Error::new("Choose first or last for linked work items"));
        }
        let link_type = match filter.unwrap_or(WorkItemRelatedLinkType::Related) {
            WorkItemRelatedLinkType::Related => "relates_to",
        };
        let request = ctx.data::<ApiRequest>()?;
        query(
            after,
            before,
            first,
            last,
            |after: Option<OpaqueCursor<i64>>, before: Option<OpaqueCursor<i64>>, first, last| async move {
                let rows: Vec<StoredLink> = sqlx::query_as(&format!(
                    "SELECT {PROJECT_FIELDS},raw.iid,l.id AS link,l.created_at AS linked_at,i.is_closed
                     FROM issue_links l
                     JOIN forge_issues raw ON raw.id=CASE WHEN l.source_id=$2 THEN l.target_id ELSE l.source_id END
                     {VISIBLE}
                     JOIN namespaces n ON n.id=p.namespace_id
                     WHERE (l.source_id=$2 OR l.target_id=$2) AND EXISTS (
                         SELECT FROM forge_issues source
                         JOIN LATERAL forge_readable_issues($1,source.project_id) readable ON readable.id=source.id
                         WHERE source.id=$2
                     )
                     ORDER BY l.created_at,l.id LIMIT $3",
                ))
                .bind(&request.actor)
                .bind(self.item_id)
                .bind(MAX_LINKS)
                .fetch_all(&request.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
                let total = rows.len() as i64;
                let start = after.map_or(0, |cursor| cursor.0.clamp(0, total));
                let end = before.map_or(total, |cursor| cursor.0.saturating_sub(1).clamp(start, total));
                let size = first.or(last).unwrap_or(MAX_LINKS as usize).min(MAX_LINKS as usize) as i64;
                let (start, end) = if last.is_some() {
                    (start.max(end - size), end)
                } else {
                    (start, end.min(start + size))
                };
                let mut connection = Connection::new(start > 0, end < total);
                connection.edges.extend(
                    rows.into_iter()
                        .enumerate()
                        .skip(start as usize)
                        .take((end - start) as usize)
                        .map(|(index, row)| {
                            Edge::new(OpaqueCursor(index as i64 + 1), LinkedWorkItem {
                                link_id: ID(format!("gid://gitlab/WorkItems::RelatedWorkItemLink/{}", row.link)),
                                link_type,
                                link_created_at: Time::millis(row.linked_at),
                                link_updated_at: Time::millis(row.linked_at),
                                work_item_state: if row.is_closed { WorkItemState::Closed } else { WorkItemState::Open },
                                project: row.project,
                                iid: row.iid.to_string(),
                            })
                        }),
                );
                Ok::<_, Error>(connection)
            },
        )
        .await
    }
}
