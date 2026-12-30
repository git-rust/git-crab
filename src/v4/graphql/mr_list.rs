use super::{
    ApiRequest, ProjectObject, Time, blob_merge_requests,
    boards::label_lists::cards::{AssigneeWildcard, MilestoneWildcard},
    graphql_error, internal,
};
use crate::{
    repository::Repo,
    v4::{Project, merge_request_access, merge_requests, open_repository},
};
use async_graphql::{
    Context, Enum, Error, InputObject, InputValueError, InputValueResult, Object, Result, Scalar,
    ScalarType, SimpleObject, Value,
    connection::{CursorType, OpaqueCursor, PageInfo},
};
use axum::http::StatusCode;
use std::sync::Arc;

pub(super) mod attributes;
pub(super) mod item;
pub(super) use item::MergeRequestObject;
pub(super) mod pipeline_tab;
pub(super) mod reviewers;
pub(super) mod todos;

const GLOBAL_PREFIX: &str = "gid://gitlab/MergeRequest/";

pub(super) struct MergeRequestId(pub(super) i64);

#[Scalar(name = "MergeRequestID")]
impl ScalarType for MergeRequestId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix(GLOBAL_PREFIX)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid merge request global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{GLOBAL_PREFIX}{}", self.0))
    }
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
#[graphql(name = "MergeRequestSort")]
pub(super) enum Sort {
    MergedAtAsc,
    MergedAtDesc,
    ClosedAtAsc,
    ClosedAtDesc,
    TitleAsc,
    TitleDesc,
    PopularityAsc,
    PopularityDesc,
    PriorityAsc,
    PriorityDesc,
    LabelPriorityAsc,
    LabelPriorityDesc,
    MilestoneDueAsc,
    MilestoneDueDesc,
    #[graphql(name = "updated_desc")]
    LegacyUpdatedDesc,
    #[graphql(name = "updated_asc")]
    LegacyUpdatedAsc,
    #[graphql(name = "created_desc")]
    LegacyCreatedDesc,
    #[graphql(name = "created_asc")]
    LegacyCreatedAsc,
    UpdatedDesc,
    UpdatedAsc,
    CreatedDesc,
    CreatedAsc,
}

impl Sort {
    fn sql(self) -> (&'static str, &'static str) {
        match self {
            Self::TitleAsc => ("title", "asc"),
            Self::TitleDesc => ("title", "desc"),
            Self::LegacyUpdatedAsc | Self::UpdatedAsc => ("updated_at", "asc"),
            Self::LegacyUpdatedDesc | Self::UpdatedDesc => ("updated_at", "desc"),
            Self::LegacyCreatedAsc | Self::CreatedAsc => ("created_at", "asc"),
            Self::LegacyCreatedDesc | Self::CreatedDesc => ("created_at", "desc"),
            Self::MergedAtAsc => ("merged_at", "asc"),
            Self::MergedAtDesc => ("merged_at", "desc"),
            Self::ClosedAtAsc => ("closed_at", "asc"),
            Self::ClosedAtDesc => ("closed_at", "desc"),
            Self::PopularityAsc => ("popularity", "asc"),
            Self::PopularityDesc => ("popularity", "desc"),
            Self::PriorityAsc => ("priority", "asc"),
            Self::PriorityDesc => ("priority", "desc"),
            Self::LabelPriorityAsc => ("label_priority", "asc"),
            Self::LabelPriorityDesc => ("label_priority", "desc"),
            Self::MilestoneDueAsc => ("milestone_due", "asc"),
            Self::MilestoneDueDesc => ("milestone_due", "desc"),
        }
    }
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
#[graphql(name = "ReviewerWildcardId")]
pub(super) enum ReviewerWildcard {
    Any,
    None,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(super) enum SubscriptionStatus {
    ExplicitlySubscribed,
    ExplicitlyUnsubscribed,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(super) enum IssuableSearchableField {
    Title,
    Description,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(super) enum MergeRequestReviewState {
    Unreviewed,
    Reviewed,
    RequestedChanges,
    Approved,
    Unapproved,
    ReviewStarted,
}

#[derive(InputObject)]
pub(super) struct MergeRequestsResolverNegatedParams {
    pub(super) approved_by: Option<Vec<String>>,
    pub(super) assignee_usernames: Option<Vec<String>>,
    pub(super) author_username: Option<String>,
    pub(super) label_name: Option<Vec<String>>,
    pub(super) labels: Option<Vec<String>>,
    pub(super) milestone_title: Option<String>,
    pub(super) my_reaction_emoji: Option<String>,
    pub(super) only_reviewer: Option<bool>,
    pub(super) release_tag: Option<String>,
    pub(super) review_states: Option<Vec<MergeRequestReviewState>>,
    pub(super) reviewer_username: Option<String>,
    pub(super) source_branches: Option<Vec<String>>,
    pub(super) target_branches: Option<Vec<String>>,
}

impl MergeRequestsResolverNegatedParams {
    fn has_filters(&self) -> bool {
        self.approved_by
            .as_ref()
            .is_some_and(|values| !values.is_empty())
            || self
                .assignee_usernames
                .as_ref()
                .is_some_and(|values| !values.is_empty())
            || self.author_username.is_some()
            || self
                .label_name
                .as_ref()
                .is_some_and(|values| !values.is_empty())
            || self
                .labels
                .as_ref()
                .is_some_and(|values| !values.is_empty())
            || self.milestone_title.is_some()
            || self.my_reaction_emoji.is_some()
            || self.only_reviewer.unwrap_or(false)
            || self.release_tag.is_some()
            || self
                .review_states
                .as_ref()
                .is_some_and(|values| !values.is_empty())
            || self.reviewer_username.is_some()
            || self
                .source_branches
                .as_ref()
                .is_some_and(|values| !values.is_empty())
            || self
                .target_branches
                .as_ref()
                .is_some_and(|values| !values.is_empty())
    }
}

#[derive(InputObject)]
pub(super) struct UnionedMergeRequestFilterInput {
    pub(super) reviewer_wildcard: Option<ReviewerWildcard>,
    pub(super) only_reviewer_username: Option<String>,
    pub(super) assignee_usernames: Option<Vec<String>>,
    pub(super) review_states: Option<Vec<MergeRequestReviewState>>,
}

impl UnionedMergeRequestFilterInput {
    fn has_filters(&self) -> bool {
        self.reviewer_wildcard.is_some()
            || self.only_reviewer_username.is_some()
            || self
                .assignee_usernames
                .as_ref()
                .is_some_and(|values| !values.is_empty())
            || self
                .review_states
                .as_ref()
                .is_some_and(|values| !values.is_empty())
    }
}

pub(super) struct Filters {
    pub(super) state: Option<blob_merge_requests::State>,
    pub(super) target_branches: Option<Vec<String>>,
    pub(super) blob_path: Option<String>,
    pub(super) created_after: Option<Time>,
    pub(super) sort: Option<Sort>,
    pub(super) search: Option<String>,
    pub(super) search_in: Option<Vec<IssuableSearchableField>>,
    pub(super) approved_by: Option<Vec<String>>,
    pub(super) assignee_username: Option<String>,
    pub(super) assignee_wildcard_id: Option<AssigneeWildcard>,
    pub(super) reviewer_username: Option<String>,
    pub(super) reviewer_wildcard_id: Option<ReviewerWildcard>,
    pub(super) author_username: Option<String>,
    pub(super) draft: Option<bool>,
    pub(super) label_name: Option<Vec<Option<String>>>,
    pub(super) release_tag: Option<String>,
    pub(super) merged_by: Option<String>,
    pub(super) milestone_title: Option<String>,
    pub(super) milestone_wildcard_id: Option<MilestoneWildcard>,
    pub(super) my_reaction_emoji: Option<String>,
    pub(super) source_branches: Option<Vec<String>>,
    pub(super) deployed_before: Option<Time>,
    pub(super) deployed_after: Option<Time>,
    pub(super) environment_name: Option<String>,
    pub(super) subscribed: Option<SubscriptionStatus>,
    pub(super) merged_before: Option<Time>,
    pub(super) merged_after: Option<Time>,
    pub(super) not: Option<MergeRequestsResolverNegatedParams>,
    pub(super) or: Option<UnionedMergeRequestFilterInput>,
}

impl Filters {
    fn list(self, actor: &str) -> Result<merge_requests::List> {
        if self.approved_by.is_some_and(|values| !values.is_empty())
            || self.release_tag.is_some()
            || self.merged_by.is_some()
            || self.deployed_before.is_some()
            || self.deployed_after.is_some()
            || self.environment_name.is_some()
            || self.subscribed.is_some()
            || self.merged_before.is_some()
            || self.merged_after.is_some()
            || self
                .not
                .as_ref()
                .is_some_and(MergeRequestsResolverNegatedParams::has_filters)
            || self
                .or
                .as_ref()
                .is_some_and(UnionedMergeRequestFilterInput::has_filters)
        {
            return Err(Error::new(
                "One or more merge request filters are unavailable",
            ));
        }
        let mut list = merge_requests::List::default();
        let (order, direction) = self.sort.unwrap_or(Sort::CreatedDesc).sql();
        list.order_by = Some(order.into());
        list.sort = Some(direction.into());
        list.state = self.state.map(|state| {
            match state {
                blob_merge_requests::State::Opened => "opened",
                blob_merge_requests::State::Merged => "merged",
                blob_merge_requests::State::Closed => "closed",
                blob_merge_requests::State::All => "all",
                blob_merge_requests::State::Locked => "locked",
            }
            .into()
        });
        list.search = self.search;
        list.author_username = self.author_username;
        list.reviewer_username = self.reviewer_username;
        list.draft = self.draft;
        list.graphql.source_branches = self.source_branches.filter(|branches| !branches.is_empty());
        list.graphql.target_branches = self.target_branches.filter(|branches| !branches.is_empty());
        list.graphql.labels = self
            .label_name
            .map(|labels| labels.into_iter().flatten().collect());
        list.graphql.created_after = self.created_after.map(|time| time.0);
        list.graphql.reaction = self.my_reaction_emoji;
        list.graphql.search_in = self
            .search_in
            .filter(|fields| !fields.is_empty())
            .map(|fields| {
                (
                    fields.contains(&IssuableSearchableField::Title),
                    fields.contains(&IssuableSearchableField::Description),
                )
            });
        list.metadata.assignee_username = self.assignee_username;
        if let Some(wildcard) = self.assignee_wildcard_id {
            match wildcard {
                AssigneeWildcard::Any => list.metadata.assignee_id = Some("any".into()),
                AssigneeWildcard::None => list.metadata.assignee_id = Some("none".into()),
                AssigneeWildcard::Me if list.metadata.assignee_username.is_none() => {
                    list.metadata.assignee_username = Some(actor.into());
                }
                AssigneeWildcard::Me => return Err(Error::new("Choose one assignee filter")),
            }
        }
        list.reviewer_id = self.reviewer_wildcard_id.map(|wildcard| match wildcard {
            ReviewerWildcard::Any => "any".into(),
            ReviewerWildcard::None => "none".into(),
        });
        list.milestone.milestone = self.milestone_title;
        if let Some(wildcard) = self.milestone_wildcard_id {
            if list.milestone.milestone.is_some() {
                return Err(Error::new("Choose one milestone filter"));
            }
            list.milestone.milestone = Some(match wildcard {
                MilestoneWildcard::Any => "any".into(),
                MilestoneWildcard::None => "none".into(),
                _ => {
                    return Err(Error::new(
                        "This merge request milestone filter is unavailable",
                    ));
                }
            });
        }
        Ok(list)
    }
}

pub(super) struct Pagination {
    pub(super) after: Option<String>,
    pub(super) before: Option<String>,
    pub(super) first: Option<i32>,
    pub(super) last: Option<i32>,
}

pub(super) struct Window {
    after: Option<i64>,
    before: Option<i64>,
    size: i64,
    backwards: bool,
}

impl Window {
    pub(super) fn new(paging: Pagination) -> Result<Self> {
        let decode = |cursor: Option<String>| -> Result<Option<i64>> {
            cursor
                .map(|cursor| {
                    let OpaqueCursor(index) = OpaqueCursor::<i64>::decode_cursor(&cursor)
                        .map_err(|_| Error::new("Invalid merge request cursor"))?;
                    if index < 0 || index == i64::MAX {
                        return Err(Error::new("Invalid merge request cursor"));
                    }
                    Ok(index)
                })
                .transpose()
        };
        if paging.first.is_some() && paging.last.is_some() {
            return Err(Error::new(
                "Choose first or last for merge request pagination",
            ));
        }
        let size = i64::from(paging.first.or(paging.last).unwrap_or(20));
        if !(0..=100).contains(&size) {
            return Err(Error::new(
                "Merge request page size must be between 0 and 100",
            ));
        }
        Ok(Self {
            after: decode(paging.after)?,
            before: decode(paging.before)?,
            size,
            backwards: paging.last.is_some(),
        })
    }

    pub(super) fn bounds(&self, total: i64) -> (i64, i64) {
        let end = self.before.unwrap_or(total).min(total);
        let start = self.after.map_or(0, |after| after + 1).min(end);
        let size = (end - start).min(self.size);
        (if self.backwards { end - size } else { start }, size)
    }
}

#[derive(SimpleObject)]
struct MergeRequestEdge<'a> {
    cursor: String,
    node: &'a MergeRequestObject,
}

pub(super) struct MergeRequestConnection {
    total: i64,
    offset: i64,
    nodes: Vec<MergeRequestObject>,
}

impl MergeRequestConnection {
    pub(super) fn from_nodes(nodes: Vec<MergeRequestObject>) -> Self {
        Self::page(nodes.len() as i64, 0, nodes)
    }

    pub(super) fn page(total: i64, offset: i64, nodes: Vec<MergeRequestObject>) -> Self {
        Self {
            total,
            offset,
            nodes,
        }
    }
}

#[Object]
impl MergeRequestConnection {
    async fn count(&self, limit: Option<i32>) -> Result<i32> {
        if limit.is_some_and(|limit| limit <= 0) {
            return Err(Error::new("Merge request count limit must be positive"));
        }
        let cap = limit.map_or(i64::from(i32::MAX), |limit| i64::from(limit) + 1);
        Ok(self.total.min(cap).min(i64::from(i32::MAX)) as i32)
    }

    async fn nodes(&self) -> &[MergeRequestObject] {
        &self.nodes
    }

    async fn edges(&self) -> Vec<MergeRequestEdge<'_>> {
        self.nodes
            .iter()
            .enumerate()
            .map(|(index, node)| MergeRequestEdge {
                cursor: OpaqueCursor(self.offset + index as i64).encode_cursor(),
                node,
            })
            .collect()
    }

    async fn page_info(&self) -> PageInfo {
        let end = self.offset + self.nodes.len() as i64;
        PageInfo {
            has_previous_page: self.offset > 0,
            has_next_page: end < self.total,
            start_cursor: self
                .nodes
                .first()
                .map(|_| OpaqueCursor(self.offset).encode_cursor()),
            end_cursor: self
                .nodes
                .last()
                .map(|_| OpaqueCursor(end - 1).encode_cursor()),
        }
    }
}

pub(super) async fn readable_repository(
    request: &ApiRequest,
    project: &ProjectObject,
) -> Result<Option<(Project, Repo)>> {
    if !project.0.code_visible() {
        return Ok(None);
    }
    let available = {
        let mut db = request
            .app
            .db
            .acquire()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        merge_request_access::existing_access(&mut db, project.0.id, &request.actor)
            .await
            .map_err(graphql_error)?
    };
    if !available {
        return Ok(None);
    }
    open_repository(&request.app, request.actor.clone(), project.0.clone())
        .map(Some)
        .map_err(graphql_error)
}

pub(super) async fn by_iid(
    ctx: &Context<'_>,
    project: &ProjectObject,
    iid: &str,
) -> Result<Option<MergeRequestObject>> {
    let Ok(iid) = iid.parse::<i64>() else {
        return Ok(None);
    };
    if iid <= 0 {
        return Ok(None);
    }
    let request = ctx.data::<ApiRequest>()?;
    let Some((project, repo)) = readable_repository(request, project).await? else {
        return Ok(None);
    };
    let row = match merge_requests::find_row(&request.app, project.id, iid).await {
        Ok(row) => row,
        Err(error) if error.0 == StatusCode::NOT_FOUND => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    };
    let status = row
        .status(&request.app, &repo)
        .await
        .map_err(graphql_error)?;
    let state = match status.state {
        "merged" => blob_merge_requests::State::Merged,
        "closed" => blob_merge_requests::State::Closed,
        _ => blob_merge_requests::State::Opened,
    };
    Ok(Some(MergeRequestObject::new(
        row,
        project,
        Arc::new(repo),
        state,
        Some(status),
    )))
}

#[derive(InputObject)]
pub(super) struct MergeRequestSetSubscriptionInput {
    project_path: async_graphql::ID,
    iid: String,
    subscribed_state: bool,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct MergeRequestSetSubscriptionPayload {
    merge_request: Option<MergeRequestObject>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn set_subscription(
    ctx: &Context<'_>,
    input: MergeRequestSetSubscriptionInput,
) -> Result<MergeRequestSetSubscriptionPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let iid = input
        .iid
        .parse::<i64>()
        .ok()
        .filter(|v| *v > 0)
        .ok_or_else(|| Error::new(super::DENIED))?;
    let id = crate::v4::notifications::set_review_subscription(
        &request.app,
        &request.headers,
        input.project_path.as_str(),
        iid,
        input.subscribed_state,
        crate::v4::notifications::ReviewSubscription::Sidebar,
    )
    .await
    .map_err(graphql_error)?;
    Ok(MergeRequestSetSubscriptionPayload {
        merge_request: by_id(ctx, MergeRequestId(id)).await?,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn by_id(
    ctx: &Context<'_>,
    id: MergeRequestId,
) -> Result<Option<MergeRequestObject>> {
    let request = ctx.data::<ApiRequest>()?;
    let found: Option<(i64, i64)> = sqlx::query_as(
        "SELECT p.api_id,r.iid FROM forge_readable_projects($1) p
         JOIN reviews r ON r.project_id=p.id WHERE r.api_id=$2",
    )
    .bind(&request.actor)
    .bind(id.0)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let Some((project_id, iid)) = found else {
        return Ok(None);
    };
    let project = match super::super::find_from(
        &request.app,
        &request.actor,
        &project_id.to_string(),
        super::super::READABLE_PROJECTS,
    )
    .await
    {
        Ok(project) => ProjectObject::new(project),
        Err(error) if error.0 == StatusCode::NOT_FOUND => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    };
    by_iid(ctx, &project, &iid.to_string()).await
}

pub(super) async fn list(
    ctx: &Context<'_>,
    project: &ProjectObject,
    mut filters: Filters,
    paging: Pagination,
) -> Result<Option<MergeRequestConnection>> {
    let request = ctx.data::<ApiRequest>()?;
    let Some((project, repo)) = readable_repository(request, project).await? else {
        return Ok(None);
    };
    // Apply the path match before paging so count, nodes and cursors describe
    // the same reviews, including when a second filter narrows the result.
    let matching = if let Some(path) = filters.blob_path.take() {
        match blob_merge_requests::matching_ids(
            request,
            &repo,
            filters.state,
            filters.target_branches.as_deref(),
            path,
            filters.created_after,
        )
        .await
        {
            Ok(ids) => Some(ids),
            Err(error) => {
                ctx.add_error(ctx.set_error_path(error.into_server_error(ctx.item.pos)));
                return Ok(None);
            }
        }
    } else {
        None
    };
    let mut filters = filters.list(&request.actor)?;
    filters.graphql.matching_reviews = matching;
    let window = Window::new(paging)?;
    if filters.state.as_deref() == Some("locked") {
        return Ok(Some(MergeRequestConnection {
            total: 0,
            offset: 0,
            nodes: vec![],
        }));
    }
    crate::push_events::drain(&request.app, repo.id)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    let lookahead = ctx.look_ahead();
    let has_nodes = lookahead.field("nodes").exists()
        || lookahead.field("edges").exists()
        || lookahead.field("pageInfo").exists();
    let repos = [(project, repo)];
    let result = merge_requests::load_list(&request.app, &repos, filters, None, |total| {
        let (offset, size) = window.bounds(total);
        (offset, if has_nodes { size } else { 0 })
    })
    .await
    .map_err(graphql_error)?;
    let [(project, repo)] = repos;
    let repo = Arc::new(repo);
    Ok(Some(MergeRequestConnection {
        offset: window.bounds(result.total).0,
        total: result.total,
        nodes: result
            .rows
            .into_iter()
            .map(|row| {
                let state = match result.states.get(&row.id).copied() {
                    Some("closed") => blob_merge_requests::State::Closed,
                    Some("merged") => blob_merge_requests::State::Merged,
                    _ => blob_merge_requests::State::Opened,
                };
                MergeRequestObject::new(row, project.clone(), Arc::clone(&repo), state, None)
            })
            .collect(),
    }))
}
