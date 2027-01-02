use super::group_overview::{
    GroupPermissions, GroupSort, SharedGroups, SharedProjects, empty_page,
};
use super::web_connection::{Rows, Window};
use super::{ApiRequest, Context, Result, Time, graphql_error, internal, planning};
use crate::v4::packages::web as package_registry;
use crate::v4::registry_repositories::web as registry;
use crate::v4::{boards as storage, group_planning::Scope, groups};
use async_graphql::{
    ComplexObject, ID, InputObject, InputValueError, InputValueResult, Object, Scalar, ScalarType,
    SimpleObject, Value,
    connection::{self, Connection, Edge, OpaqueCursor},
};

pub(super) mod actions;
pub(super) mod label_lists;
pub(super) use label_lists::cards::{MoveInput, MovePayload, move_card};

const GLOBAL_PREFIX: &str = "gid://gitlab/Board/";
const PAGE_LIMIT: usize = 2000;

pub(super) struct BoardId(pub(super) i64);

#[Scalar(name = "BoardID")]
impl ScalarType for BoardId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix(GLOBAL_PREFIX)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid Board global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{GLOBAL_PREFIX}{}", self.0))
    }
}

#[derive(SimpleObject)]
#[graphql(name = "Board", complex)]
pub(super) struct BoardObject {
    #[graphql(skip)]
    board_id: i64,
    id: ID,
    name: Option<String>,
    hide_backlog_list: Option<bool>,
    hide_closed_list: Option<bool>,
}

impl BoardObject {
    fn new(row: storage::Board) -> Self {
        Self {
            board_id: row.id,
            id: ID(format!("{GLOBAL_PREFIX}{}", row.id)),
            name: Some(row.name),
            hide_backlog_list: Some(row.hide_backlog_list),
            hide_closed_list: Some(row.hide_closed_list),
        }
    }
}

#[ComplexObject]
impl BoardObject {
    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "10 + child_complexity")]
    async fn lists(
        &self,
        ctx: &Context<'_>,
        id: Option<label_lists::ListId>,
        issue_filters: Option<label_lists::cards::CardFilters>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<Connection<OpaqueCursor<i64>, label_lists::ListObject>>> {
        let page = label_lists::ListPage {
            after,
            before,
            first,
            last,
        };
        label_lists::read(ctx, self, id, issue_filters, page)
            .await
            .map(Some)
    }
}

pub(in crate::v4) fn window(
    total: i64,
    after: Option<OpaqueCursor<i64>>,
    before: Option<OpaqueCursor<i64>>,
    first: Option<usize>,
    last: Option<usize>,
) -> (i64, i64) {
    let start = after.map_or(0, |cursor| cursor.0.clamp(0, total));
    let end = before.map_or(total, |cursor| {
        cursor.0.saturating_sub(1).clamp(start, total)
    });
    let size = first.or(last).unwrap_or(PAGE_LIMIT).min(PAGE_LIMIT) as i64;
    if last.is_some() {
        (start.max(end - size), end)
    } else {
        (start, end.min(start + size))
    }
}

pub(super) async fn detail(
    ctx: &Context<'_>,
    scope: Scope,
    id: BoardId,
) -> Result<Option<BoardObject>> {
    let request = ctx.data::<ApiRequest>()?;
    let mut conn = request
        .app
        .db
        .acquire()
        .await
        .map_err(|error| graphql_error(internal(error)))?;
    let row = storage::find(&mut conn, scope, id.0)
        .await
        .map_err(graphql_error)?;
    Ok(row.map(BoardObject::new))
}

pub(super) async fn list(
    ctx: &Context<'_>,
    scope: Scope,
    id: Option<BoardId>,
    after: Option<String>,
    before: Option<String>,
    first: Option<i32>,
    last: Option<i32>,
) -> Result<Connection<OpaqueCursor<i64>, BoardObject>> {
    let request = ctx.data::<ApiRequest>()?;
    let id = id.map(|id| id.0);
    connection::query(
        after,before,first,last,
        |after: Option<OpaqueCursor<i64>>, before: Option<OpaqueCursor<i64>>, first, last| async move {
            let mut tx = crate::v4::issues::snapshot(&request.app.db).await.map_err(graphql_error)?;
            const FILTER: &str = "FROM project_boards WHERE (project_id=$1 OR group_id=$2)
                AND ($3::bigint IS NULL OR id=$3)";
            let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FILTER}"))
                .bind(scope.project()).bind(scope.group()).bind(id)
                .fetch_one(&mut *tx).await.map_err(|error| graphql_error(internal(error)))?;
            let (start,end) = window(total,after,before,first,last);
            let rows: Vec<storage::Board> = sqlx::query_as(&format!(
                "SELECT id,name,hide_backlog_list,hide_closed_list {FILTER} ORDER BY lower(name),id LIMIT $4 OFFSET $5"
            )).bind(scope.project()).bind(scope.group()).bind(id).bind(end-start).bind(start)
               .fetch_all(&mut *tx).await.map_err(|error| graphql_error(internal(error)))?;
            tx.commit().await.map_err(|error| graphql_error(internal(error)))?;
            let mut page = Connection::new(start>0,end<total);
            page.edges.extend(rows.into_iter().enumerate().map(|(index,row)| {
                Edge::new(OpaqueCursor(start+index as i64+1), BoardObject::new(row))
            }));
            Ok::<_,async_graphql::Error>(page)
        }
    ).await
}

pub(super) async fn recent(
    ctx: &Context<'_>,
    scope: Scope,
) -> Result<Connection<OpaqueCursor<i64>, BoardObject>> {
    let request = ctx.data::<ApiRequest>()?;
    let boards:Vec<storage::Board>=sqlx::query_as(
        "SELECT b.id,b.name,b.hide_backlog_list,b.hide_closed_list FROM project_boards b
         JOIN board_visits v ON v.board_id=b.id
         WHERE v.username=$1 AND (b.project_id=$2 OR b.group_id=$3) ORDER BY v.visited_at DESC LIMIT 10"
    ).bind(&request.actor).bind(scope.project()).bind(scope.group())
        .fetch_all(&request.app.db).await.map_err(internal).map_err(graphql_error)?;
    let mut page = Connection::new(false, false);
    page.edges.extend(
        boards
            .into_iter()
            .enumerate()
            .map(|(index, row)| Edge::new(OpaqueCursor(index as i64 + 1), BoardObject::new(row))),
    );
    Ok(page)
}

pub(super) struct GroupObject(pub(super) groups::Namespace);

#[derive(SimpleObject)]
struct CustomEmoji {
    id: ID,
    name: String,
    url: String,
    external: bool,
    created_at: super::Time,
}

pub(super) async fn group(ctx: &Context<'_>, full_path: ID) -> Result<Option<GroupObject>> {
    let request = ctx.data::<ApiRequest>()?;
    match groups::web_group(&request.app.db, &request.actor, &full_path).await {
        // A direct project membership grants the parent path for navigation,
        // but does not confer access to private group planning or member data.
        Ok(group)
            if group.visibility == "private"
                && group.access_level == 0
                && !ctx.field().selection_set().all(|field| {
                    matches!(
                        field.name(),
                        "__typename" | "id" | "name" | "path" | "fullPath"
                    )
                }) =>
        {
            Ok(None)
        }
        Ok(group) => Ok(Some(GroupObject(group))),
        Err(error) if error.0 == axum::http::StatusCode::NOT_FOUND => Ok(None),
        Err(error) => Err(graphql_error(error)),
    }
}

#[allow(
    clippy::too_many_arguments,
    reason = "CE group query arguments are part of the GraphQL schema"
)]
#[Object(name = "Group")]
impl GroupObject {
    async fn container_repositories_count(&self, ctx: &Context<'_>) -> Result<i64> {
        registry::Scope::Group(self.0.id).count(ctx, "").await
    }
    #[allow(clippy::too_many_arguments)]
    async fn container_repositories(
        &self,
        ctx: &Context<'_>,
        name: Option<String>,
        sort: Option<registry::ContainerRepositorySort>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
    ) -> Result<Rows<registry::ContainerRepository>> {
        let window = Window::new(first, last, after, before)?;
        registry::Scope::Group(self.0.id)
            .list(ctx, name, sort, window)
            .await
    }

    #[allow(clippy::too_many_arguments)]
    async fn packages(
        &self,
        ctx: &Context<'_>,
        sort: Option<package_registry::PackageGroupSort>,
        package_name: Option<String>,
        package_type: Option<package_registry::PackageTypeEnum>,
        package_version: Option<String>,
        status: Option<package_registry::PackageStatus>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
    ) -> Result<package_registry::Packages> {
        use async_graphql::InputType;
        let filter = package_registry::Filter {
            name: package_name,
            version: package_version,
            kind: package_type,
            status,
            sort: sort.map(|s| s.to_value().to_string()),
        };
        let window = Window::new(first, last, after, before)?;
        package_registry::list(ctx, &self.0.full_path, true, filter, window).await
    }

    #[graphql(complexity = "50 + child_complexity")]
    #[allow(clippy::too_many_arguments)]
    async fn merge_requests(
        &self,
        ctx: &Context<'_>,
        state: Option<super::blob_merge_requests::State>,
        target_branches: Option<Vec<String>>,
        include_subgroups: Option<bool>,
        sort: Option<super::mr_list::Sort>,
        search: Option<String>,
        #[graphql(name = "in")] search_in: Option<Vec<super::mr_list::IssuableSearchableField>>,
        approved_by: Option<Vec<String>>,
        assignee_username: Option<String>,
        assignee_wildcard_id: Option<label_lists::cards::AssigneeWildcard>,
        reviewer_username: Option<String>,
        reviewer_wildcard_id: Option<super::mr_list::ReviewerWildcard>,
        author_username: Option<String>,
        draft: Option<bool>,
        label_name: Option<Vec<String>>,
        release_tag: Option<String>,
        merged_by: Option<String>,
        milestone_title: Option<String>,
        milestone_wildcard_id: Option<label_lists::cards::MilestoneWildcard>,
        my_reaction_emoji: Option<String>,
        source_branches: Option<Vec<String>>,
        deployed_before: Option<super::Time>,
        deployed_after: Option<super::Time>,
        environment_name: Option<String>,
        subscribed: Option<super::mr_list::SubscriptionStatus>,
        merged_before: Option<super::Time>,
        merged_after: Option<super::Time>,
        not: Option<super::mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<super::mr_list::UnionedMergeRequestFilterInput>,
        before: Option<String>,
        after: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<super::mr_list::MergeRequestConnection> {
        use super::dashboard_merge_requests::{Filters, Scope as ReviewScope};
        if release_tag.is_some()
            || deployed_before.is_some()
            || deployed_after.is_some()
            || environment_name.is_some()
        {
            return Err(async_graphql::Error::new(
                "Release and deployment filters are unavailable",
            ));
        }
        Filters {
            state,
            target_branches,
            sort,
            search,
            search_in,
            approved_by,
            assignee_usernames: assignee_username.map(|name| vec![name]),
            assignee_wildcard_id,
            reviewer_username,
            reviewer_wildcard_id,
            author_username,
            draft,
            label_name,
            merged_by,
            milestone_title,
            milestone_wildcard_id,
            my_reaction_emoji,
            source_branches,
            subscribed,
            merged_before,
            merged_after,
            not,
            or,
            ..Default::default()
        }
        .list(
            ctx,
            None,
            ReviewScope::Group {
                id: self.0.id,
                include_subgroups: include_subgroups.unwrap_or_default(),
            },
            super::mr_list::Pagination {
                before,
                after,
                first,
                last,
            },
        )
        .await
    }

    async fn visibility(&self) -> &str {
        &self.0.visibility
    }

    async fn can_push_initial_commit(&self) -> bool {
        self.0.can_push_initial_commit()
    }

    async fn package_settings(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<super::package_settings::Settings>> {
        let scope = super::package_settings::SettingsScope::Namespace(self.0.id);
        super::package_settings::read(ctx, scope).await
    }

    pub(super) async fn id(&self) -> ID {
        ID(format!("gid://gitlab/Group/{}", self.0.id))
    }

    async fn autocomplete_users(
        &self,
        ctx: &Context<'_>,
        search: Option<String>,
    ) -> Result<Option<Vec<super::autocomplete::AutocompletedUser>>> {
        super::autocomplete::users(ctx, Scope::Group(self.0.id), search).await
    }

    pub(super) async fn full_path(&self) -> &str {
        &self.0.full_path
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "10 + child_complexity")]
    async fn labels(
        &self,
        ctx: &Context<'_>,
        title: Option<String>,
        search_term: Option<String>,
        #[graphql(default_with = "planning::search_fields()")] search_in: Vec<
            planning::LabelSearchFieldList,
        >,
        #[graphql(name = "fuzzySearch", default_with = "Some(false)")] _fuzzy_search: Option<bool>,
        #[graphql(default_with = "Some(false)")] archived: Option<bool>,
        #[graphql(default_with = "Some(false)")] include_ancestor_groups: Option<bool>,
        #[graphql(default_with = "Some(false)")] include_descendant_groups: Option<bool>,
        #[graphql(default_with = "Some(false)")] only_group_labels: Option<bool>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<planning::LabelConnection>> {
        let filter = planning::Labels {
            title,
            search_term,
            search_in,
            archived,
            include_ancestor_groups,
            include_descendant_groups,
            only_group_labels,
        };
        filter
            .read(
                ctx,
                Scope::Group(self.0.id),
                planning::Page {
                    after,
                    before,
                    first,
                    last,
                },
            )
            .await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "10 + child_complexity")]
    async fn milestones(
        &self,
        ctx: &Context<'_>,
        ids: Option<Vec<ID>>,
        title: Option<String>,
        search_title: Option<String>,
        state: Option<planning::MilestoneStateEnum>,
        #[graphql(default_with = "Some(planning::MilestoneSort::DueDateAsc)")] sort: Option<
            planning::MilestoneSort,
        >,
        include_ancestors: Option<bool>,
        include_descendants: Option<bool>,
        timeframe: Option<planning::Timeframe>,
        containing_date: Option<Time>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<planning::MilestoneConnection>> {
        let filter = planning::Milestones {
            ids,
            title,
            search_title,
            state,
            sort,
            include_ancestors,
            include_descendants,
            timeframe,
            containing_date,
        };
        filter
            .read(
                ctx,
                Scope::Group(self.0.id),
                planning::Page {
                    after,
                    before,
                    first,
                    last,
                },
            )
            .await
    }

    pub(super) async fn name(&self) -> &str {
        &self.0.name
    }
    pub(super) async fn full_name(&self) -> &str {
        &self.0.full_name
    }
    pub(super) async fn avatar_url(&self) -> Option<&str> {
        None
    }

    pub(super) async fn web_url(&self, ctx: &Context<'_>) -> Result<String> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(groups::web_url(&request.app, "group", &self.0.full_path))
    }

    pub(super) async fn user_permissions(&self) -> GroupPermissions {
        let owner = self.0.access_level == 50;
        GroupPermissions {
            archive_group: owner,
            can_leave: false,
            change_group: owner,
            remove_group: owner,
            view_edit_page: owner,
        }
    }
    async fn path(&self) -> &str {
        &self.0.path
    }
    async fn edit_path(&self) -> String {
        format!("/groups/{}/-/edit", self.0.full_path)
    }
    async fn parent(&self, ctx: &Context<'_>) -> Result<Option<GroupObject>> {
        let Some((parent, _)) = self.0.full_path.rsplit_once('/') else {
            return Ok(None);
        };
        group(ctx, ID(parent.into())).await
    }
    async fn description_html(&self) -> Option<String> {
        self.0
            .description
            .as_deref()
            .map(crate::v4::web_repository::markdown::render)
    }
    async fn group_members_count(&self, ctx: &Context<'_>) -> Result<i64> {
        let req = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar("SELECT count(*) FROM namespace_membership WHERE namespace_id=$1")
            .bind(self.0.id)
            .fetch_one(&req.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)
    }
    async fn created_at(&self) -> Option<String> {
        self.0.created_at.map(|t| t.to_rfc3339())
    }
    async fn updated_at(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        let req = ctx.data::<ApiRequest>()?;
        let time: Option<chrono::DateTime<chrono::Utc>> =
            sqlx::query_scalar("SELECT updated_at FROM namespaces WHERE id=$1")
                .bind(self.0.id)
                .fetch_one(&req.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
        Ok(time.map(|t| t.to_rfc3339()))
    }
    async fn max_access_level(&self) -> super::project_overview::AccessLevel {
        super::project_overview::AccessLevel {
            integer_value: Some(self.0.access_level),
        }
    }
    async fn is_linked_to_subscription(&self) -> bool {
        false
    }
    async fn archived(&self) -> bool {
        self.0.archived
    }
    async fn is_self_archived(&self, ctx: &Context<'_>) -> Result<bool> {
        let req = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar("SELECT archived FROM namespace_settings WHERE namespace_id=$1")
            .bind(self.0.id)
            .fetch_one(&req.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)
    }
    async fn marked_for_deletion(&self) -> bool {
        self.0.pending_deletion
    }
    async fn is_self_deletion_in_progress(&self) -> bool {
        false
    }
    async fn is_self_deletion_scheduled(&self) -> bool {
        self.0.deletion_marked_at.is_some()
    }
    async fn permanent_deletion_date(&self) -> Option<String> {
        self.0.permanent_deletion_date.map(|d| d.to_string())
    }

    async fn shared_groups(
        &self,
        #[graphql(name = "first")] _first: Option<i32>,
        #[graphql(name = "last")] _last: Option<i32>,
        #[graphql(name = "before")] _before: Option<String>,
        #[graphql(name = "after")] _after: Option<String>,
        #[graphql(name = "sort")] _sort: Option<GroupSort>,
        #[graphql(name = "search")] _search: Option<String>,
    ) -> SharedGroups {
        SharedGroups {
            nodes: vec![],
            count: 0,
            page_info: empty_page(),
        }
    }
    async fn shared_projects(
        &self,
        #[graphql(name = "first")] _first: Option<i32>,
        #[graphql(name = "last")] _last: Option<i32>,
        #[graphql(name = "before")] _before: Option<String>,
        #[graphql(name = "after")] _after: Option<String>,
        #[graphql(name = "sort")] _sort: Option<String>,
        #[graphql(name = "search")] _search: Option<String>,
    ) -> SharedProjects {
        SharedProjects {
            nodes: vec![],
            count: 0,
            page_info: empty_page(),
        }
    }

    async fn projects_count(&self, ctx: &Context<'_>) -> Result<i64> {
        let request = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar("SELECT count(*) FROM forge_visible_projects($1) WHERE namespace_id=$2")
            .bind(&request.actor)
            .bind(self.0.id)
            .fetch_one(&request.app.db)
            .await
            .map_err(|error| graphql_error(internal(error)))
    }

    async fn descendant_groups_count(&self, ctx: &Context<'_>) -> Result<i64> {
        let request = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar(
            "SELECT count(*) FROM namespaces n WHERE n.kind='group'
         AND n.id<>$2 AND $2=ANY(n.traversal_ids) AND (n.visibility='public' OR EXISTS(
           SELECT FROM namespace_membership m WHERE m.namespace_id=n.id AND m.actor=$1))",
        )
        .bind(&request.actor)
        .bind(self.0.id)
        .fetch_one(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))
    }

    async fn custom_emoji(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
        #[graphql(default)] include_ancestor_groups: bool,
    ) -> Result<Option<Connection<OpaqueCursor<i64>, CustomEmoji>>> {
        let request = ctx.data::<ApiRequest>()?;
        // Resolve shadowed names before pagination. A visible child alone does
        // not authorize the caller to see a private parent's catalog.
        let catalog = format!(
            "FROM custom_emoji e JOIN (
               SELECT n.id,cardinality(n.traversal_ids) depth {}
               AND n.kind='group' AND (n.id=$2 OR ($3 AND n.id IN (
                   SELECT unnest(traversal_ids) FROM namespaces WHERE id=$2)))
             ) visible ON visible.id=e.namespace_id",
            groups::VISIBLE_GROUPS
        );
        connection::query(
            // The CE reaction picker starts with an empty cursor.
            after.filter(|cursor| !cursor.is_empty()),
            before,
            first,
            last,
            |after, before, first, last| async move {
                let mut tx = crate::v4::issues::snapshot(&request.app.db)
                    .await
                    .map_err(graphql_error)?;
                let total = sqlx::query_scalar(&format!("SELECT count(DISTINCT e.name) {catalog}"))
                    .bind(&request.actor)
                    .bind(self.0.id)
                    .bind(include_ancestor_groups)
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(|error| graphql_error(internal(error)))?;
                let (start, end) = window(total, after, before, first, last);
                let rows: Vec<(i64, String, String, chrono::DateTime<chrono::Utc>)> =
                    sqlx::query_as(&format!(
                        "SELECT DISTINCT ON (e.name) e.id,e.name,e.file,e.created_at {catalog}
                          ORDER BY e.name,visible.depth DESC LIMIT $4 OFFSET $5"
                    ))
                    .bind(&request.actor)
                    .bind(self.0.id)
                    .bind(include_ancestor_groups)
                    .bind(end - start)
                    .bind(start)
                    .fetch_all(&mut *tx)
                    .await
                    .map_err(|error| graphql_error(internal(error)))?;
                tx.commit()
                    .await
                    .map_err(|error| graphql_error(internal(error)))?;
                let mut page = Connection::new(start > 0, end < total);
                for (index, (id, name, url, created)) in rows.into_iter().enumerate() {
                    let emoji = CustomEmoji {
                        id: ID(format!("gid://gitlab/CustomEmoji/{id}")),
                        name,
                        url,
                        external: true,
                        created_at: super::Time::millis(created),
                    };
                    page.edges
                        .push(Edge::new(OpaqueCursor(start + index as i64 + 1), emoji));
                }
                Ok::<_, async_graphql::Error>(page)
            },
        )
        .await
        .map(Some)
    }

    async fn recent_issue_boards(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Connection<OpaqueCursor<i64>, BoardObject>> {
        recent(ctx, Scope::Group(self.0.id)).await
    }

    async fn projects(
        &self,
        ctx: &Context<'_>,
        search: Option<String>,
        after: Option<String>,
        first: Option<i32>,
        include_subgroups: Option<bool>,
        with_issues_enabled: Option<bool>,
    ) -> Result<super::projects::ProjectConnection> {
        let mut query = super::projects::Query {
            search,
            with_issues_enabled,
            ..Default::default()
        };
        if include_subgroups.unwrap_or_default() {
            query.scope = Some(super::projects::UserScope::Group(self.0.id));
        } else {
            query.namespace_path = Some(ID(self.0.full_path.clone()));
        }
        query.load(ctx, after, None, first, None).await
    }

    async fn board(&self, ctx: &Context<'_>, id: BoardId) -> Result<Option<BoardObject>> {
        detail(ctx, Scope::Group(self.0.id), id).await
    }

    async fn boards(
        &self,
        ctx: &Context<'_>,
        id: Option<BoardId>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<Connection<OpaqueCursor<i64>, BoardObject>>> {
        list(ctx, Scope::Group(self.0.id), id, after, before, first, last)
            .await
            .map(Some)
    }
}

#[derive(InputObject)]
pub(super) struct CreateBoardInput {
    group_path: Option<ID>,
    project_path: Option<ID>,
    name: String,
    hide_backlog_list: Option<bool>,
    hide_closed_list: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct CreateBoardPayload {
    board: Option<BoardObject>,
    errors: Vec<&'static str>,
    client_mutation_id: Option<String>,
}

pub(super) async fn create(
    ctx: &Context<'_>,
    input: CreateBoardInput,
) -> Result<CreateBoardPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (parent, path) = match (&input.project_path, &input.group_path) {
        (Some(path), None) => (storage::Parent::Project, path),
        (None, Some(path)) => (storage::Parent::Group, path),
        _ => {
            return Err(async_graphql::Error::new(
                "Provide a group path or a project path",
            ));
        }
    };
    let (scope, _, mut tx) = storage::writer(&request.app, &request.headers, path, parent)
        .await
        .map_err(graphql_error)?;
    let mut payload = CreateBoardPayload {
        board: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    };
    if let Some(reason) = storage::invalid_name(&input.name) {
        payload.errors.push(reason);
        return Ok(payload);
    }
    if let Some(group) = scope.group() {
        let exists: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_boards WHERE group_id=$1)")
                .bind(group)
                .fetch_one(&mut *tx)
                .await
                .map_err(|error| graphql_error(internal(error)))?;
        if exists {
            payload
                .errors
                .push("You don't have the permission to create a board for this resource.");
            return Ok(payload);
        }
    }
    let mut row = storage::insert(&mut tx, scope, input.name)
        .await
        .map_err(graphql_error)?;
    row.hide_backlog_list = input.hide_backlog_list.unwrap_or_default();
    row.hide_closed_list = input.hide_closed_list.unwrap_or_default();
    if row.hide_backlog_list || row.hide_closed_list {
        sqlx::query(
            "UPDATE project_boards SET hide_backlog_list=$2,hide_closed_list=$3 WHERE id=$1",
        )
        .bind(row.id)
        .bind(row.hide_backlog_list)
        .bind(row.hide_closed_list)
        .execute(&mut *tx)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
    }
    tx.commit()
        .await
        .map_err(|error| graphql_error(internal(error)))?;
    payload.board = Some(BoardObject::new(row));
    Ok(payload)
}
