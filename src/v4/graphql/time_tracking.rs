pub(super) mod duration;
pub(super) mod mutations;
pub(in crate::v4) mod rest;

use super::{
    ApiRequest, Time, graphql_error,
    mr_list::{Pagination, Window},
    pipeline_header::PipelineUser,
    repository::BigInt,
    work_items::{WidgetType, detail::notes::WorkItemNote},
};
use crate::{
    access::{WebResult, internal, missing},
    v4::{Project, lifecycle},
};
use async_graphql::{
    Context, ID, Object, OutputType, Result, SimpleObject,
    connection::{Connection, Edge, OpaqueCursor},
};
use chrono::{DateTime, SecondsFormat, Utc};
use sqlx::PgConnection;
use tokio::sync::OnceCell;
use uuid::Uuid;

#[derive(Clone, Copy)]
enum Target {
    Issue(i64),
    Review(Uuid),
}

impl Target {
    fn ids(self) -> (Option<i64>, Option<Uuid>) {
        match self {
            Self::Issue(id) => (Some(id), None),
            Self::Review(id) => (None, Some(id)),
        }
    }

    async fn stats(self, db: &mut PgConnection) -> WebResult<Stats> {
        let (issue, review) = self.ids();
        sqlx::query_as(
            "SELECT target.time_estimate, coalesce(sum(t.time_spent),0)::int AS total_time_spent,
                    count(t.id) AS count
             FROM (SELECT time_estimate FROM issues WHERE id=$1
                   UNION ALL SELECT time_estimate FROM reviews WHERE id=$2) target
             LEFT JOIN timelogs t ON (t.issue_id=$1 OR t.review_id=$2)
             GROUP BY target.time_estimate",
        )
        .bind(issue)
        .bind(review)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
    }
}

#[derive(Clone, sqlx::FromRow)]
pub(in crate::v4) struct Stats {
    pub(super) time_estimate: i32,
    pub(super) total_time_spent: i32,
    count: i64,
}

impl Stats {
    pub(super) fn human_time_estimate(&self) -> Option<String> {
        duration::display(self.time_estimate)
    }

    pub(super) fn human_total_time_spent(&self) -> Option<String> {
        duration::display(self.total_time_spent)
    }
}

#[derive(SimpleObject)]
struct TimelogPermissions {
    delete_timelog: bool,
    admin_timelog: bool,
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(super) struct Timelog {
    #[graphql(skip)]
    target: Target,
    id: ID,
    time_spent: i32,
    user: PipelineUser,
    spent_at: Option<Time>,
    note: Option<WorkItemNote>,
    summary: Option<String>,
    user_permissions: TimelogPermissions,
}

#[derive(SimpleObject)]
struct WorkItemTimelog {
    id: ID,
    time_spent: i32,
    user: PipelineUser,
    spent_at: Option<Time>,
    note: Option<WorkItemNote>,
    summary: Option<String>,
    user_permissions: TimelogPermissions,
}

impl From<Timelog> for WorkItemTimelog {
    fn from(log: Timelog) -> Self {
        Self {
            id: log.id,
            time_spent: log.time_spent,
            user: log.user,
            spent_at: log.spent_at,
            note: log.note,
            summary: log.summary,
            user_permissions: log.user_permissions,
        }
    }
}

#[derive(SimpleObject)]
pub(super) struct TimelogTotals {
    count: i32,
    total_spent_time: BigInt,
}

pub(super) type Logs<T> = Connection<OpaqueCursor<i64>, T, TimelogTotals>;

#[derive(SimpleObject)]
struct WorkItemWidgetTimeTrackingHumanReadableAttributes {
    time_estimate: Option<String>,
    total_time_spent: Option<String>,
}

#[derive(Clone)]
pub(super) struct Tracking {
    project: Uuid,
    maintainer: bool,
    target: Target,
    stats: OnceCell<Stats>,
}

impl Tracking {
    fn new(project: &Project, target: Target) -> Self {
        Self {
            project: project.id,
            maintainer: project
                .direct_level
                .max(project.group_level)
                .is_some_and(|level| level >= 40),
            target,
            stats: OnceCell::new(),
        }
    }

    pub(super) fn issue(project: &Project, id: i64) -> Self {
        Self::new(project, Target::Issue(id))
    }

    pub(super) fn review(project: &Project, id: Uuid) -> Self {
        Self::new(project, Target::Review(id))
    }

    pub(super) async fn stats(&self, ctx: &Context<'_>) -> Result<&Stats> {
        self.stats
            .get_or_try_init(|| async {
                let request = ctx.data::<ApiRequest>()?;
                let mut db = request
                    .app
                    .db
                    .acquire()
                    .await
                    .map_err(internal)
                    .map_err(graphql_error)?;
                self.target.stats(&mut db).await.map_err(graphql_error)
            })
            .await
    }

    pub(super) async fn logs<T: OutputType + From<Timelog>>(
        &self,
        ctx: &Context<'_>,
        mut paging: Pagination,
    ) -> Result<Logs<T>> {
        // The CE sidebar requests the default 100 entries without pagination arguments.
        if paging.first.is_none() && paging.last.is_none() {
            paging.first = Some(100);
        }
        let window = Window::new(paging)?;
        let stats = self.stats(ctx).await?;
        let (offset, size) = window.bounds(stats.count);
        let mut connection = Connection::with_additional_fields(
            offset > 0,
            offset + size < stats.count,
            TimelogTotals {
                count: i32::try_from(stats.count).unwrap_or(i32::MAX),
                total_spent_time: BigInt(stats.total_time_spent as u64),
            },
        );
        if size == 0 {
            return Ok(connection);
        }

        let request = ctx.data::<ApiRequest>()?;
        let mut db = request
            .app
            .db
            .acquire()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        let writable = !request.actor.is_empty()
            && lifecycle::is_writable(&mut db, self.project)
                .await
                .map_err(graphql_error)?;
        let (issue, review) = self.target.ids();
        let logs = sqlx::query_as::<_, (i64, i32, DateTime<Utc>, Option<String>, i64, String, String)>(
            "SELECT t.id,t.time_spent,t.spent_at,t.summary,a.api_id,a.username,coalesce(a.display_name,a.username)
             FROM timelogs t JOIN accounts a ON a.username=t.actor
             WHERE t.issue_id=$1 OR t.review_id=$2 ORDER BY t.id DESC LIMIT $3 OFFSET $4",
        )
        .bind(issue)
        .bind(review)
        .bind(size)
        .bind(offset)
        .fetch_all(&mut *db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        for (index, (id, time_spent, at, summary, user_id, username, name)) in
            logs.into_iter().enumerate()
        {
            let delete = writable && (self.maintainer || request.actor == username);
            let log = Timelog {
                target: self.target,
                id: ID(format!("gid://gitlab/Timelog/{id}")),
                time_spent,
                spent_at: Some(Time(at, SecondsFormat::Secs)),
                user: PipelineUser::account(&request.app, user_id, username, name),
                // REST entries have no quick-action note.
                note: None,
                summary,
                user_permissions: TimelogPermissions {
                    delete_timelog: delete,
                    admin_timelog: delete,
                },
            };
            connection
                .edges
                .push(Edge::new(OpaqueCursor(offset + index as i64), T::from(log)));
        }
        Ok(connection)
    }
}

#[Object(name = "WorkItemWidgetTimeTracking")]
impl Tracking {
    #[graphql(name = "type")]
    pub(super) async fn kind(&self) -> WidgetType {
        WidgetType::TimeTracking
    }

    async fn time_estimate(&self, ctx: &Context<'_>) -> Result<i32> {
        Ok(self.stats(ctx).await?.time_estimate)
    }

    async fn total_time_spent(&self, ctx: &Context<'_>) -> Result<i32> {
        Ok(self.stats(ctx).await?.total_time_spent)
    }

    async fn human_readable_attributes(
        &self,
        ctx: &Context<'_>,
    ) -> Result<WorkItemWidgetTimeTrackingHumanReadableAttributes> {
        let stats = self.stats(ctx).await?;
        Ok(WorkItemWidgetTimeTrackingHumanReadableAttributes {
            time_estimate: stats.human_time_estimate(),
            total_time_spent: stats.human_total_time_spent(),
        })
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn timelogs(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        last: Option<i32>,
        before: Option<String>,
    ) -> Result<Logs<WorkItemTimelog>> {
        self.logs(
            ctx,
            Pagination {
                first,
                after,
                last,
                before,
            },
        )
        .await
    }
}
