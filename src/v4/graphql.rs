use self::web_connection::{Rows, Window};
use super::{
    Project, READABLE_PROJECTS, VISIBLE_PROJECTS, environments, pages::graphql as pages,
    pipeline_schedules, snippets::graphql as snippet_content,
};
use crate::v4::packages::web as package_registry;
use crate::v4::registry_repositories::web as registry;
use crate::{
    App,
    access::{Permission, WebError, internal},
};
use async_graphql::{
    BatchRequest, BatchResponse, ComplexObject, Context, CustomDirective, Directive, Enum, Error,
    ID, InputObject, InputValueError, InputValueResult, Object, Result, Scalar, ScalarType, Schema,
    SimpleObject, Value,
    connection::{self, Connection, CursorType, Edge, OpaqueCursor},
    parser::types::{OperationType, Selection},
};
use axum::{
    Extension, Json, Router,
    extract::{DefaultBodyLimit, State},
    http::{HeaderMap, StatusCode, header},
    response::IntoResponse,
    routing::post,
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use std::sync::Arc;

mod autocomplete;
mod blob_merge_requests;
pub(super) mod boards;
mod branch_rules;
mod cable;
mod ci_settings;
mod commit_references;
mod dashboard_merge_requests;
mod environment_changes;
mod environment_history;
mod fork_targets;
mod home;
mod job_actions;
mod label_update;
mod mr_list;
mod multipart;
pub(super) mod web_connection;
mod wiki;
pub(super) use mr_list::item::TaskCompletionStatus;
use mr_list::todos;
mod group_overview;
mod package_settings;
mod personal_access_tokens;
mod pipeline_editor;
mod pipeline_header;
mod pipeline_inputs;
mod pipeline_launch;
mod pipeline_list;
mod pipeline_needs;
mod planning;
pub(super) mod project_id;
mod project_overview;
mod project_topics;
mod projects;
mod release_create;
mod release_update;
mod releases;
mod repository;
mod tags;
pub(super) use repository::blob_language;
mod schedule_table;
mod sidebar;
pub(super) mod time_tracking;
mod todo_dashboard;
mod work_items;
use schedule_table::{
    PageRequest, PipelineScheduleSort, PipelineScheduleStatus, ProjectPlanLimits,
    ScheduleConnection,
};

const DENIED: &str = "The resource that you are attempting to access does not exist or you don't have permission to perform this action";
const SCHEDULE_ID_PREFIX: &str = "gid://gitlab/Ci::PipelineSchedule/";
const SCHEDULE_VARIABLE_ID_PREFIX: &str = "gid://gitlab/Ci::PipelineScheduleVariable/";
const MAX_BATCH_OPERATIONS: usize = 16;

type ApiSchema = Schema<Query, Mutation, cable::Subscriptions>;

pub(crate) fn routes() -> Router<App> {
    let schema = Schema::build(Query, Mutation, cable::Subscriptions)
        .limit_depth(12)
        .limit_complexity(250)
        .register_output_type::<repository::sidebar::Entry>()
        .register_output_type::<project_overview::ProjectInterface>()
        .register_output_type::<group_overview::GroupInterface>()
        .register_output_type::<autocomplete::User>()
        .register_output_type::<pipeline_needs::CiVariable>()
        .directive(gl_introduced)
        .finish();
    Router::new()
        .route(
            "/api/graphql",
            post(execute).layer(axum::middleware::from_fn(super::query_token::extract)),
        )
        .route(
            "/cable",
            axum::routing::get(cable::upgrade).layer(Extension(cable::Updates::default())),
        )
        .layer(DefaultBodyLimit::max(multipart::BODY_LIMIT))
        .layer(Extension(schema))
}

struct Introduced;
impl CustomDirective for Introduced {}

// The pinned CE client annotates fields introduced during a release. The
// registered GitCrab schema still decides which fields are available.
#[Directive(name = "gl_introduced", location = "Field")]
fn gl_introduced(#[graphql(name = "version")] _version: String) -> impl CustomDirective {
    Introduced
}

#[cfg(test)]
#[test]
fn registers_graphql_schema() {
    let _router = routes();
}

#[derive(Clone)]
pub(super) struct ApiRequest {
    pub(super) app: App,
    pub(super) actor: String,
    pub(super) headers: HeaderMap,
}

async fn execute(
    State(app): State<App>,
    Extension(schema): Extension<ApiSchema>,
    headers: HeaderMap,
    multipart::Payload(mut request): multipart::Payload,
) -> crate::access::WebResult<impl IntoResponse> {
    if matches!(&request, BatchRequest::Batch(batch) if batch.len() > MAX_BATCH_OPERATIONS) {
        return Err(super::bad_request(
            "Too many GraphQL operations in a single request",
        ));
    }
    // Authorize read-only tokens only if every operation in the batch is a query.
    let mut metadata_only = true;
    let mut read_only = true;
    for item in request.iter_mut() {
        let selected = item.operation_name.clone();
        let Ok(document) = item.parsed_query() else {
            read_only = false;
            continue;
        };
        let mut defaults = Vec::new();
        for (name, operation) in document.operations.iter() {
            let operation = &operation.node;
            read_only &= operation.ty == OperationType::Query;
            metadata_only &= operation.selection_set.node.items.iter().all(|selection| {
                matches!(&selection.node, Selection::Field(field) if field.node.name.node == "metadata")
            });
            if selected
                .as_ref()
                .is_some_and(|id| name.map(|n| n.as_str()) != Some(id.as_str()))
            {
                continue;
            }
            // async-graphql resolves @skip and @include from the supplied variables
            // before applying the operation defaults used by ordinary arguments.
            for variable in &operation.variable_definitions {
                if let Some(Value::Boolean(value)) = variable.node.default_value() {
                    defaults.push((variable.node.name.node.clone(), Value::Boolean(*value)));
                }
            }
        }
        for (name, value) in defaults {
            item.variables.entry(name).or_insert(value);
        }
    }
    let response = execute_request(app, schema, headers, request);
    let response = if read_only {
        let reader = crate::access::READ_API_REQUEST.scope((), response);
        if metadata_only {
            crate::access::granular::metadata_query(reader).await?
        } else {
            reader.await?
        }
    } else {
        response.await?
    };
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(response)))
}

async fn execute_request(
    app: App,
    schema: ApiSchema,
    headers: HeaderMap,
    request: BatchRequest,
) -> crate::access::WebResult<BatchResponse> {
    let actor = super::viewer(&app, &headers).await?;
    let data = ApiRequest {
        app,
        actor,
        headers,
    };
    let response = match request {
        BatchRequest::Single(request) => {
            BatchResponse::Single(schema.execute(request.data(data)).await)
        }
        BatchRequest::Batch(requests) => {
            // Execute in wire order so writes and following reads share the same session semantics.
            let mut responses = Vec::new();
            for request in requests {
                responses.push(schema.execute(request.data(data.clone())).await);
            }
            BatchResponse::Batch(responses)
        }
    };
    Ok(response)
}

pub(super) fn graphql_error(error: WebError) -> Error {
    match error.0 {
        StatusCode::NOT_FOUND | StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED => {
            Error::new(DENIED)
        }
        StatusCode::INTERNAL_SERVER_ERROR => Error::new("Internal server error"),
        _ => Error::new(error.1),
    }
}

#[derive(Clone, Copy)]
struct IssueId(i64);

#[Scalar(name = "IssueID")]
impl ScalarType for IssueId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix("gid://gitlab/Issue/")
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid issue ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/Issue/{}", self.0))
    }
}

#[derive(SimpleObject)]
struct GroupConnection {
    count: i64,
}

#[derive(SimpleObject)]
struct UserCoreConnection {
    nodes: Vec<ScheduleOwner>,
}

pub(super) fn page_size(first: Option<i32>, default: i32) -> Result<i32> {
    let n = first.unwrap_or(default);
    if n < 0 {
        return Err(Error::new("first must be non-negative"));
    }
    Ok(n.min(100))
}

// CE Issuables::RootArguments inspects top-level filters, including false.
// Connection pagination and archive visibility do not count as filters.
fn has_issuable_filter(ctx: &Context<'_>) -> Result<bool> {
    let field = ctx.field();
    let arguments = field
        .arguments()
        .map_err(|error| Error::new(error.message))?;
    let found = arguments.iter().any(|(name, value)| {
        let key = name.as_str();
        if matches!(
            key,
            "sort" | "includeArchived" | "before" | "after" | "first" | "last"
        ) {
            return false;
        }
        match value {
            Value::Null => false,
            Value::String(text) => {
                // A scalar supplied for a list argument is a one-element list.
                !text.trim().is_empty()
                    || matches!(key, "approvedBy" | "assigneeUsernames" | "labelName")
                    || (key == "milestoneTitle" && field.name() == "issues")
            }
            Value::List(items) => !items.is_empty(),
            Value::Object(input) => !input.is_empty(),
            _ => true,
        }
    });
    if !found {
        let error = Error::new("You must provide at least one filter argument for this query");
        ctx.add_error(ctx.set_error_path(error.into_server_error(ctx.item.pos)));
    }
    Ok(found)
}

struct Query;

#[Object]
impl Query {
    async fn runners(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<pipeline_editor::CiRunnerConnection>> {
        pipeline_editor::runners(ctx).await
    }

    async fn design_management(&self) -> work_items::detail::designs::DesignManagement {
        work_items::detail::designs::DesignManagement
    }

    async fn container_repository(
        &self,
        ctx: &Context<'_>,
        id: registry::ContainerId,
    ) -> Result<Option<registry::ContainerRepository>> {
        registry::detail(ctx, id).await
    }

    async fn package(
        &self,
        ctx: &Context<'_>,
        id: package_registry::PackageId,
    ) -> Result<package_registry::Node> {
        package_registry::detail(ctx, id).await
    }

    async fn ci_application_settings(
        &self,
        ctx: &Context<'_>,
    ) -> Result<ci_settings::CiApplicationSettings> {
        ci_settings::application(ctx).await
    }

    async fn wiki_page(
        &self,
        ctx: &Context<'_>,
        slug: Option<String>,
        project_id: Option<project_id::ProjectId>,
        namespace_id: Option<wiki::NamespaceId>,
    ) -> Result<Option<wiki::WikiPageMeta>> {
        if namespace_id.is_some() {
            if project_id.is_some() {
                let error = Error::new("Only one of `namespace_id` or `project_id` are allowed.");
                ctx.add_error(ctx.set_error_path(error.into_server_error(ctx.item.pos)));
            }
            return Ok(None);
        }
        wiki::read(ctx, project_id, slug).await
    }

    #[graphql(complexity = "25 + child_complexity")]
    async fn topics(
        &self,
        ctx: &Context<'_>,
        search: Option<String>,
        first: Option<i32>,
        #[graphql(name = "organizationId")] _organization_id: Option<
            project_topics::OrganizationId,
        >,
    ) -> Result<project_topics::Topics> {
        project_topics::search(ctx.data::<ApiRequest>()?, search, page_size(first, 20)?).await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "50 + child_complexity")]
    async fn merge_requests(
        &self,
        ctx: &Context<'_>,
        sort: Option<mr_list::Sort>,
        state: Option<blob_merge_requests::State>,
        approved_by: Option<Vec<String>>,
        assignee_usernames: Option<Vec<String>>,
        assignee_wildcard_id: Option<boards::label_lists::cards::AssigneeWildcard>,
        reviewer_username: Option<String>,
        reviewer_wildcard_id: Option<mr_list::ReviewerWildcard>,
        #[graphql(default_with = "Some(false)")] include_archived: Option<bool>,
        author_username: Option<String>,
        draft: Option<bool>,
        label_name: Option<Vec<String>>,
        merged_by: Option<String>,
        milestone_title: Option<String>,
        milestone_wildcard_id: Option<boards::label_lists::cards::MilestoneWildcard>,
        my_reaction_emoji: Option<String>,
        subscribed: Option<mr_list::SubscriptionStatus>,
        merged_before: Option<Time>,
        merged_after: Option<Time>,
        not: Option<mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<mr_list::UnionedMergeRequestFilterInput>,
        before: Option<String>,
        after: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<mr_list::MergeRequestConnection>> {
        if !has_issuable_filter(ctx)? {
            return Ok(None);
        }
        dashboard_merge_requests::Filters {
            sort,
            state,
            approved_by,
            assignee_usernames,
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
            dashboard_merge_requests::Scope::Search {
                include_archived: include_archived.unwrap_or(false),
            },
            mr_list::Pagination {
                before,
                after,
                first,
                last,
            },
        )
        .await
        .map(Some)
    }

    async fn board_list(
        &self,
        ctx: &Context<'_>,
        id: boards::label_lists::ListId,
        issue_filters: Option<boards::label_lists::cards::CardFilters>,
    ) -> Result<Option<boards::label_lists::ListObject>> {
        boards::actions::detail(ctx, id, issue_filters).await
    }

    async fn organization(
        &self,
        ctx: &Context<'_>,
        // The scalar accepts only the current organization. Null and omission select it too.
        #[graphql(name = "id")] _id: Option<project_topics::OrganizationId>,
    ) -> Result<Option<work_items::Organization>> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(
            (!request.actor.is_empty()).then(|| work_items::Organization {
                id: ID("gid://gitlab/Organizations::Organization/1".into()),
                work_item_types: work_items::WorkItemTypeConnection::project(false),
            }),
        )
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "20 + child_complexity")]
    async fn issues(
        &self,
        ctx: &Context<'_>,
        search: Option<String>,
        sort: Option<boards::label_lists::cards::IssueSort>,
        state: Option<work_items::IssuableState>,
        assignee_id: Option<String>,
        assignee_usernames: Option<Vec<String>>,
        assignee_wildcard_id: Option<boards::label_lists::cards::AssigneeWildcard>,
        #[graphql(default_with = "Some(false)")] include_archived: Option<bool>,
        author_username: Option<String>,
        closed_after: Option<Time>,
        closed_before: Option<Time>,
        confidential: Option<bool>,
        created_after: Option<Time>,
        created_before: Option<Time>,
        label_name: Option<Vec<Option<String>>>,
        milestone_title: Option<Vec<Option<String>>>,
        milestone_wildcard_id: Option<boards::label_lists::cards::MilestoneWildcard>,
        my_reaction_emoji: Option<String>,
        subscribed: Option<mr_list::SubscriptionStatus>,
        work_item_type_ids: Option<Vec<work_items::WorkItemsTypeId>>,
        #[graphql(name = "in")] search_in: Option<Vec<mr_list::IssuableSearchableField>>,
        not: Option<work_items::NegatedIssueFilterInput>,
        or: Option<boards::label_lists::cards::Unioned>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<boards::label_lists::cards::IssueConnection>> {
        use boards::label_lists::cards::{self, IssuePage};
        if !has_issuable_filter(ctx)? {
            return Ok(None);
        }
        let mut filters = work_items::CountInput {
            search,
            state,
            assignee_usernames,
            assignee_wildcard_id,
            author_username,
            closed_after,
            closed_before,
            confidential,
            created_after,
            created_before,
            label_name: label_name.map(|v| v.into_iter().flatten().collect()),
            milestone_title: milestone_title.map(|v| v.into_iter().flatten().collect()),
            milestone_wildcard_id,
            my_reaction_emoji,
            subscribed,
            work_item_type_ids,
            search_in,
            not: not.map(Into::into),
            or: or.map(Into::into),
            ..Default::default()
        }
        .filters()?;
        if let Some(id) = assignee_id {
            let request = ctx.data::<ApiRequest>()?;
            let id = id
                .parse::<i64>()
                .map_err(|_| Error::new("Invalid assignee ID"))?;
            let name: Option<String> =
                sqlx::query_scalar("SELECT username FROM accounts WHERE api_id=$1")
                    .bind(id)
                    .fetch_optional(&request.app.db)
                    .await
                    .map_err(internal)
                    .map_err(graphql_error)?;
            filters.assignees.push(name.unwrap_or_default());
        }
        if state == Some(work_items::IssuableState::Locked) {
            return Ok(Some(cards::empty_issues()));
        }
        cards::issues(
            ctx,
            filters,
            IssuePage {
                project: None,
                include_archived: include_archived.unwrap_or(false),
                after,
                before,
                first,
                last,
                sort,
            },
        )
        .await
        .map(Some)
    }

    async fn work_item_description_template_content(
        &self,
        ctx: &Context<'_>,
        template_content_input: work_items::create::TemplateContentInput,
    ) -> Result<Option<work_items::create::DescriptionTemplateContent>> {
        work_items::create::template_content(ctx, template_content_input).await
    }

    async fn metadata(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<super::instance_metadata::Metadata>> {
        let request = ctx.data::<ApiRequest>()?;
        Ok((!request.actor.is_empty()).then(super::instance_metadata::metadata))
    }

    async fn access_token_permissions(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Vec<personal_access_tokens::granular::AccessTokenPermission>> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(if request.actor.is_empty() {
            vec![]
        } else {
            personal_access_tokens::granular::permissions()
        })
    }

    #[allow(clippy::too_many_arguments)]
    async fn projects(
        &self,
        ctx: &Context<'_>,
        membership: Option<bool>,
        #[graphql(
            name = "trending",
            deprecation = "Trending projects were removed in GitLab 19.0"
        )]
        _trending: Option<bool>,
        search: Option<String>,
        search_namespaces: Option<bool>,
        topics: Option<Vec<String>>,
        personal: Option<bool>,
        sort: Option<String>,
        namespace_path: Option<ID>,
        ids: Option<Vec<ID>>,
        full_paths: Option<Vec<String>>,
        with_issues_enabled: Option<bool>,
        with_merge_requests_enabled: Option<bool>,
        archived: Option<projects::ProjectArchived>,
        min_access_level: Option<projects::AccessLevelEnum>,
        programming_language_name: Option<String>,
        aimed_for_deletion: Option<bool>,
        not_aimed_for_deletion: Option<bool>,
        marked_for_deletion_on: Option<personal_access_tokens::Date>,
        active: Option<bool>,
        visibility_level: Option<snippet_content::VisibilityLevelsEnum>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<projects::ProjectConnection>> {
        projects::Query {
            scope: None,
            membership,
            search,
            search_namespaces,
            topics,
            personal,
            sort,
            namespace_path,
            ids,
            full_paths,
            with_merge_requests_enabled,
            with_issues_enabled,
            archived,
            min_access_level,
            programming_language_name,
            aimed_for_deletion,
            not_aimed_for_deletion,
            marked_for_deletion_on,
            active,
            visibility_level,
        }
        .load(ctx, after, before, first, last)
        .await
        .map(Some)
    }

    async fn snippets(
        &self,
        ctx: &Context<'_>,
        ids: Option<Vec<snippet_content::SnippetId>>,
        project_id: Option<project_id::ProjectId>,
        first: Option<i32>,
    ) -> Result<snippet_content::SnippetConnection> {
        snippet_content::content(ctx, ids, project_id, page_size(first, 20)?).await
    }

    async fn gitpod_enabled(&self) -> Option<bool> {
        Some(false)
    }

    async fn users(
        &self,
        ctx: &Context<'_>,
        usernames: Option<Vec<String>>,
        first: Option<i32>,
    ) -> Result<UserCoreConnection> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() {
            return Err(Error::new(DENIED));
        }
        let limit = page_size(first, 100)?;
        let usernames = usernames.unwrap_or_default();
        if usernames.len() > 100 {
            return Err(Error::new("Too many users"));
        }
        let nodes = ctx.look_ahead().field("nodes");
        if nodes.field("groupCount").exists() || nodes.field("projectCount").exists() {
            let counts = super::admin_accounts::browser::membership_counts(
                &request.app,
                &request.headers,
                usernames,
                limit,
            )
            .await
            .map_err(graphql_error)?;
            return Ok(UserCoreConnection {
                nodes: counts
                    .into_iter()
                    .map(|(id, username, name, groups, projects)| {
                        let mut user = ScheduleOwner::account(&request.app, id, username, name);
                        user.group_count = Some(groups);
                        user.project_count = Some(projects);
                        user
                    })
                    .collect(),
            });
        }
        let rows: Vec<(i64, String, String)> = sqlx::query_as(
            "SELECT api_id, username, coalesce(display_name,username) FROM accounts
             WHERE username=ANY($1) AND NOT resource_bot ORDER BY api_id LIMIT $2",
        )
        .bind(usernames)
        .bind(limit)
        .fetch_all(&request.app.db)
        .await
        .map_err(|e| graphql_error(internal(e)))?;
        Ok(UserCoreConnection {
            nodes: rows
                .into_iter()
                .map(|(id, username, name)| {
                    ScheduleOwner::account(&request.app, id, username, name)
                })
                .collect(),
        })
    }

    async fn current_user(&self, ctx: &Context<'_>) -> Result<Option<autocomplete::CurrentUser>> {
        let request = ctx.data::<ApiRequest>()?;
        let account: Option<(i64, String, bool)> = sqlx::query_as(
            "SELECT api_id,coalesce(display_name,username),
                    EXISTS(SELECT FROM account_avatars WHERE username=$1)
             FROM accounts WHERE username=$1",
        )
        .bind(&request.actor)
        .fetch_optional(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(
            account.map(|(id, name, has_avatar)| autocomplete::CurrentUser {
                user: ScheduleOwner::account(&request.app, id, request.actor.clone(), name)
                    .with_uploaded_avatar(has_avatar),
            }),
        )
    }

    async fn user(
        &self,
        ctx: &Context<'_>,
        id: Option<personal_access_tokens::UserId>,
        username: Option<String>,
    ) -> Result<Option<ScheduleOwner>> {
        personal_access_tokens::user(ctx, id, username).await
    }

    async fn groups(
        &self,
        ctx: &Context<'_>,
        all_available: Option<bool>,
        active: Option<bool>,
        search: Option<String>,
        // This connection exposes only count, which is independent of ordering.
        #[graphql(name = "sort")] _sort: Option<String>,
    ) -> Result<GroupConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let count = sqlx::query_scalar(
            "SELECT count(*) FROM namespaces n
             WHERE n.kind='group' AND (
                EXISTS(SELECT FROM namespace_membership m WHERE m.namespace_id=n.id AND m.actor=$1)
                OR ($2 AND (n.visibility='public' OR (n.visibility='internal' AND forge_can_read_internal($1)))))
             AND ($3::boolean IS NULL OR (NOT forge_group_archived(n.id) AND NOT forge_group_pending_deletion(n.id))=$3)
             AND ($4='' OR strpos(lower(n.name),lower($4))>0 OR strpos(lower(n.full_path),lower($4))>0)"
        ).bind(&request.actor).bind(all_available.unwrap_or(false)).bind(active).bind(search.unwrap_or_default())
        .fetch_one(&request.app.db).await.map_err(|error|graphql_error(internal(error)))?;
        Ok(GroupConnection { count })
    }

    async fn group(&self, ctx: &Context<'_>, full_path: ID) -> Result<Option<boards::GroupObject>> {
        boards::group(ctx, full_path).await
    }

    async fn namespace(
        &self,
        ctx: &Context<'_>,
        full_path: ID,
    ) -> Result<Option<sidebar::Namespace>> {
        sidebar::project(ctx, &full_path).await
    }

    async fn issue(
        &self,
        ctx: &Context<'_>,
        id: IssueId,
    ) -> Result<Option<boards::label_lists::cards::Card>> {
        boards::label_lists::cards::by_id(ctx, id.0).await
    }

    async fn work_item(
        &self,
        ctx: &Context<'_>,
        id: work_items::WorkItemId,
    ) -> Result<Option<work_items::detail::WorkItem>> {
        let item = work_items::detail::read_global(ctx, id.0).await?;
        if item.is_none() {
            ctx.add_error(ctx.set_error_path(Error::new(DENIED).into_server_error(ctx.item.pos)));
        }
        Ok(item)
    }

    async fn merge_request(
        &self,
        ctx: &Context<'_>,
        id: mr_list::MergeRequestId,
    ) -> Result<Option<mr_list::MergeRequestObject>> {
        mr_list::by_id(ctx, id).await
    }

    async fn frecent_groups(&self, ctx: &Context<'_>) -> Result<Vec<boards::GroupObject>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() {
            return Ok(Vec::new());
        }
        let groups = super::groups::frecent_groups(&request.app.db, &request.actor)
            .await
            .map_err(graphql_error)?;
        Ok(groups.into_iter().map(boards::GroupObject).collect())
    }

    async fn frecent_projects(&self, ctx: &Context<'_>) -> Result<Vec<ProjectObject>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() {
            return Ok(Vec::new());
        }
        let rows: Vec<Project> = sqlx::query_as(&format!(
            "WITH weekly AS (
                SELECT project_id,count(*) AS visits,
                       dense_rank() OVER(ORDER BY date_trunc('week',visited_at)) AS recency
                FROM navigation_namespace_visits
                WHERE project_id IS NOT NULL AND username=$1 AND visited_at > now() - interval '3 months'
                GROUP BY project_id,date_trunc('week',visited_at)
            ), scores AS (
                SELECT project_id,sum(visits * recency) AS score FROM weekly GROUP BY project_id
            )
            SELECT {} FROM scores s JOIN forge_visible_projects($1) p ON p.id=s.project_id
            JOIN namespaces n ON n.id=p.namespace_id ORDER BY s.score DESC,p.api_id LIMIT 5",
            super::PROJECT_FIELDS
        ))
        .bind(&request.actor)
        .fetch_all(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(rows.into_iter().map(ProjectObject::new).collect())
    }

    async fn project(&self, ctx: &Context<'_>, full_path: ID) -> Result<Option<ProjectObject>> {
        if !full_path.as_str().contains('/') {
            return Ok(None);
        }
        let request = ctx.data::<ApiRequest>()?;
        let project =
            match super::find_from(&request.app, &request.actor, &full_path, READABLE_PROJECTS)
                .await
            {
                Err(error) if error.0 == StatusCode::NOT_FOUND => {
                    // Keep the existing code-readable role for public and internal projects.
                    super::find_from(&request.app, &request.actor, &full_path, VISIBLE_PROJECTS)
                        .await
                }
                result => result,
            };
        match project {
            Ok(project) => Ok(Some(ProjectObject::new(project))),
            Err(error) if error.0 == StatusCode::NOT_FOUND => Ok(None),
            Err(error) => Err(graphql_error(error)),
        }
    }
}

pub(super) struct ProjectObject(
    pub(super) Project,
    Option<Arc<crate::repository::Repo>>,
    tokio::sync::OnceCell<project_overview::Metadata>,
);

impl ProjectObject {
    pub(super) fn new(project: Project) -> Self {
        Self(project, None, Default::default())
    }

    pub(super) fn with_repo(project: Project, repo: Arc<crate::repository::Repo>) -> Self {
        Self(project, Some(repo), Default::default())
    }

    // CE Project#mr_can_target_upstream? requires an enabled parent with
    // visibility no broader than this fork. Never return an inaccessible parent.
    async fn fork_project(&self, ctx: &Context<'_>, default_target: bool) -> Result<Option<Self>> {
        if !self.0.code_visible() {
            return Ok(None);
        }
        let request = ctx.data::<ApiRequest>()?;
        let upstream: Option<i64> = sqlx::query_scalar(
            "SELECT p.api_id FROM project_forks f JOIN forge_projects p ON p.id=f.parent_id
             WHERE f.project_id=$1 AND (NOT $2 OR
               (p.merge_requests_access_level<>'disabled' AND
                array_position(ARRAY['private','internal','public'],p.visibility)
                <=array_position(ARRAY['private','internal','public'],$3)))",
        )
        .bind(self.0.id)
        .bind(default_target)
        .bind(&self.0.visibility)
        .fetch_optional(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        let Some(id) = upstream else {
            return Ok(default_target.then(|| Self::new(self.0.clone())));
        };
        match super::find_from(
            &request.app,
            &request.actor,
            &id.to_string(),
            READABLE_PROJECTS,
        )
        .await
        {
            Ok(project) => Ok(Some(Self::new(project))),
            Err(error) if error.0 == StatusCode::NOT_FOUND => Ok(None),
            Err(error) => Err(graphql_error(error)),
        }
    }

    async fn overview(&self, request: &ApiRequest) -> Result<&project_overview::Metadata> {
        self.2
            .get_or_try_init(|| project_overview::Metadata::load(request, &self.0))
            .await
    }
}

#[derive(SimpleObject)]
struct ProjectPermissions {
    read_project: bool,
    admin_project: bool,
    create_snippet: bool,
    create_issue: bool,
    push_code: bool,
    download_code: bool,
    create_merge_request_in: bool,
    create_merge_request_from: bool,
    fork_project: bool,
    archive_project: bool,
    remove_project: bool,
    view_edit_page: bool,
    can_leave: bool,
    change_namespace: bool,
    create_design: bool,
    update_design: bool,
    move_design: bool,
    generate_description: bool,
}

// Boxing large field futures keeps the generated Project resolver small when projects nest.
#[Object(name = "Project")]
impl ProjectObject {
    async fn wiki_pages(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
    ) -> Result<Option<wiki::WikiPageConnection>> {
        wiki::list(ctx, &self.0, first, after).await
    }

    async fn container_repositories_count(&self, ctx: &Context<'_>) -> Result<i64> {
        registry::Scope::Project(self.0.id).count(ctx, "").await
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
        registry::Scope::Project(self.0.id)
            .list(ctx, name, sort, window)
            .await
    }

    async fn container_tags_expiration_policy(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<registry::ContainerTagsExpirationPolicy>> {
        registry::expiration(ctx, &self.0).await
    }

    #[allow(clippy::too_many_arguments)]
    async fn packages(
        &self,
        ctx: &Context<'_>,
        sort: Option<package_registry::PackageSort>,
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
        package_registry::list(ctx, &self.0.api_id.to_string(), false, filter, window).await
    }

    async fn ci_cd_settings(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<ci_settings::ProjectCiCdSettings>> {
        ci_settings::settings(ctx, &self.0).await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "50 + child_complexity")]
    async fn ci_variables(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
        sort: Option<ci_settings::CiVariableSort>,
    ) -> Result<ci_settings::CiProjectVariableConnection> {
        ci_settings::variables(
            ctx,
            &self.0,
            ci_settings::Window {
                after,
                before,
                first,
                last,
                sort,
            },
        )
        .await
    }

    async fn web_path(&self) -> String {
        format!("/{}/{}", self.0.owner, self.0.name)
    }

    async fn available_deploy_keys(
        &self,
        ctx: &Context<'_>,
        title_query: Option<String>,
    ) -> Result<Connection<usize, branch_rules::BranchDeployKey>> {
        branch_rules::available(ctx, &self.0, title_query).await
    }

    async fn protectable_branches(&self, ctx: &Context<'_>) -> Result<Vec<String>> {
        branch_rules::protectable(ctx, &self.0).await
    }

    async fn branch_rules(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
    ) -> Result<Connection<OpaqueCursor<i64>, branch_rules::BranchRule>> {
        branch_rules::list(ctx, &self.0, first, after).await
    }

    async fn group(&self, ctx: &Context<'_>) -> Result<Option<boards::GroupObject>> {
        if self.0.namespace_kind != "group" {
            return Ok(None);
        }
        boards::group(ctx, ID(self.0.owner.clone())).await
    }

    async fn namespace(&self) -> home::ProjectNamespace {
        home::ProjectNamespace::from(&self.0)
    }

    async fn fork_targets(
        &self,
        ctx: &Context<'_>,
        search: Option<String>,
    ) -> Result<fork_targets::NamespaceConnection> {
        fork_targets::resolve(ctx, &self.0, search).await
    }

    async fn description(&self) -> &str {
        &self.0.description
    }

    async fn release(
        &self,
        ctx: &Context<'_>,
        tag_name: String,
    ) -> Result<Option<releases::Release>> {
        let page = self
            .release_page(
                ctx,
                Some(tag_name),
                releases::ReleaseSort::default(),
                |_| (0, 1),
            )
            .await?;
        Ok(page.edges.into_iter().next().map(|edge| edge.node))
    }

    #[graphql(complexity = "20 + child_complexity")]
    async fn releases(
        &self,
        ctx: &Context<'_>,
        sort: Option<releases::ReleaseSort>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<releases::ReleaseConnection> {
        releases::list(self, ctx, sort, after, before, first, last).await
    }

    async fn id(&self) -> ID {
        ID(format!("gid://gitlab/Project/{}", self.0.api_id))
    }

    async fn autocomplete_users(
        &self,
        ctx: &Context<'_>,
        search: Option<String>,
    ) -> Result<Option<Vec<autocomplete::AutocompletedUser>>> {
        autocomplete::users(
            ctx,
            super::group_planning::Scope::Project(self.0.id),
            search,
        )
        .await
    }

    async fn name(&self) -> &str {
        &self.0.display_name
    }

    async fn forked_from(&self, ctx: &Context<'_>) -> Result<Option<ProjectObject>> {
        self.fork_project(ctx, false).await
    }

    async fn default_merge_request_target(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<ProjectObject>> {
        self.fork_project(ctx, true).await
    }

    #[graphql(complexity = "50 + child_complexity")]
    async fn sourced_merge_requests(
        &self,
        ctx: &Context<'_>,
        state: Option<blob_merge_requests::State>,
        #[graphql(validator(max_items = 100))] source_branches: Vec<String>,
        first: Option<i32>,
    ) -> Result<Option<mr_list::MergeRequestConnection>> {
        if !self.0.code_visible() {
            return Ok(None);
        }
        if source_branches.is_empty() {
            return Ok(Some(mr_list::MergeRequestConnection::from_nodes(vec![])));
        }
        dashboard_merge_requests::Filters {
            source_branches: Some(source_branches),
            state: Some(state.unwrap_or(blob_merge_requests::State::All)),
            ..Default::default()
        }
        .list(
            ctx,
            None,
            dashboard_merge_requests::Scope::Source(self.0.id),
            mr_list::Pagination {
                first,
                last: None,
                after: None,
                before: None,
            },
        )
        .await
        .map(Some)
    }

    async fn is_forked(&self, ctx: &Context<'_>) -> Result<bool> {
        let request = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_forks WHERE project_id=$1)")
            .bind(self.0.id)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)
    }

    async fn full_path(&self) -> ID {
        ID(format!("{}/{}", self.0.owner, self.0.name))
    }

    async fn visibility(&self) -> Option<&str> {
        Some(&self.0.visibility)
    }

    async fn web_url(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(Some(format!(
            "{}{}/{}",
            request.app.origin, self.0.owner, self.0.name
        )))
    }

    async fn name_with_namespace(&self) -> String {
        format!("{} / {}", self.0.namespace_full_name, self.0.display_name)
    }

    async fn path(&self) -> &str {
        &self.0.name
    }

    async fn avatar_url(&self) -> Option<String> {
        self.0.avatar_path()
    }

    async fn edit_path(&self) -> String {
        format!("/{}/{}/edit", self.0.owner, self.0.name)
    }

    async fn description_html(&self) -> Option<String> {
        Some(super::web_repository::markdown::render(&self.0.description))
    }

    async fn topics(&self, ctx: &Context<'_>) -> Result<Option<&[String]>> {
        Ok(Some(
            &self.overview(ctx.data::<ApiRequest>()?).await?.topics,
        ))
    }

    async fn star_count(&self, ctx: &Context<'_>) -> Result<i32> {
        Ok(self.overview(ctx.data::<ApiRequest>()?).await?.star_count)
    }

    async fn forks_count(&self, ctx: &Context<'_>) -> Result<i32> {
        Ok(self.overview(ctx.data::<ApiRequest>()?).await?.forks_count)
    }

    async fn archived(&self, ctx: &Context<'_>) -> Result<Option<bool>> {
        Ok(Some(
            self.overview(ctx.data::<ApiRequest>()?).await?.archived,
        ))
    }

    async fn only_allow_merge_if_pipeline_succeeds(&self) -> Option<bool> {
        Some(false)
    }

    async fn merge_requests_ff_only_enabled(&self) -> Option<bool> {
        Some(self.0.merge_method == Some(crate::merge_method::Method::Ff))
    }

    async fn is_self_archived(&self, ctx: &Context<'_>) -> Result<Option<bool>> {
        Ok(Some(
            self.overview(ctx.data::<ApiRequest>()?).await?.archived,
        ))
    }

    async fn created_at(&self, ctx: &Context<'_>) -> Result<Option<Time>> {
        Ok(Some(Time::millis(
            self.overview(ctx.data::<ApiRequest>()?).await?.created_at,
        )))
    }

    async fn updated_at(&self, ctx: &Context<'_>) -> Result<Option<Time>> {
        Ok(Some(Time::millis(
            self.overview(ctx.data::<ApiRequest>()?).await?.updated_at,
        )))
    }

    async fn last_activity_at(&self, ctx: &Context<'_>) -> Result<Option<Time>> {
        Ok(Some(Time::millis(
            self.overview(ctx.data::<ApiRequest>()?)
                .await?
                .last_activity_at,
        )))
    }

    async fn merge_requests_access_level(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<project_overview::ProjectFeatureAccess>> {
        Ok(Some(
            self.overview(ctx.data::<ApiRequest>()?)
                .await?
                .merge_requests_access(),
        ))
    }

    async fn issues_access_level(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<project_overview::ProjectFeatureAccess>> {
        let project = self.overview(ctx.data::<ApiRequest>()?).await?;
        Ok(Some(project_overview::ProjectFeatureAccess::from_level(
            &project.issues_access_level,
        )))
    }

    async fn issue(
        &self,
        ctx: &Context<'_>,
        iid: Option<String>,
    ) -> Result<Option<boards::label_lists::cards::Card>> {
        // CE's single issue resolver picks the first visible result when unfiltered.
        let Ok(iid) = iid.as_deref().map(str::parse).transpose() else {
            return Ok(None);
        };
        let mut page =
            boards::label_lists::cards::project_issues(ctx, self.0.id, iid, None, Some(1)).await?;
        Ok(page.edges.pop().map(|edge| edge.node))
    }

    async fn issues(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        first: Option<i32>,
        search: Option<String>,
        sort: Option<boards::label_lists::cards::IssueSort>,
    ) -> Result<boards::label_lists::cards::IssueConnection> {
        use boards::label_lists::cards::{self, IssuePage};
        let filters = super::work_items::Filters {
            search,
            ..Default::default()
        };
        cards::issues(
            ctx,
            filters,
            IssuePage {
                project: Some(self.0.id),
                after,
                first,
                sort,
                ..Default::default()
            },
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    async fn work_items(
        &self,
        iid: Option<String>,
        first: Option<i32>,
        state: Option<work_items::IssuableState>,
        search: Option<String>,
        #[graphql(name = "in")] search_in: Option<Vec<mr_list::IssuableSearchableField>>,
        work_item_type_ids: Option<Vec<work_items::WorkItemsTypeId>>,
    ) -> Result<work_items::WorkItemConnection> {
        work_items::WorkItemConnection::new(
            self.0.clone(),
            first,
            work_items::CountInput {
                iid,
                state,
                search,
                search_in,
                work_item_type_ids,
                ..Default::default()
            },
        )
    }

    async fn forking_access_level(&self) -> Option<project_overview::ProjectFeatureAccess> {
        Some(project_overview::ProjectFeatureAccess::enabled())
    }

    async fn max_access_level(&self) -> project_overview::AccessLevel {
        project_overview::AccessLevel {
            integer_value: Some(
                self.0
                    .direct_level
                    .max(self.0.group_level)
                    .unwrap_or_default(),
            ),
        }
    }

    async fn open_issues_count(&self, ctx: &Context<'_>) -> Result<Option<i32>> {
        let request = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar("SELECT forge_project_open_issues_count($1,$2)::int")
            .bind(self.0.id)
            .bind(&request.actor)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)
    }

    async fn open_merge_requests_count(&self, ctx: &Context<'_>) -> Result<Option<i32>> {
        let request = ctx.data::<ApiRequest>()?;
        sidebar::open_merge_requests(request, &self.0)
            .await
            .map_err(graphql_error)
    }

    async fn is_catalog_resource(&self, ctx: &Context<'_>) -> Result<Option<bool>> {
        Ok(Some(
            self.overview(ctx.data::<ApiRequest>()?)
                .await?
                .is_catalog_resource,
        ))
    }

    async fn is_published(&self, ctx: &Context<'_>) -> Result<Option<bool>> {
        let project = self.overview(ctx.data::<ApiRequest>()?).await?;
        Ok(project.is_catalog_resource.then_some(project.is_published))
    }

    async fn explore_catalog_path(&self) -> Option<String> {
        None
    }

    async fn marked_for_deletion(&self, ctx: &Context<'_>) -> Result<Option<bool>> {
        Ok(Some(
            self.overview(ctx.data::<ApiRequest>()?)
                .await?
                .marked_for_deletion,
        ))
    }

    async fn is_self_deletion_in_progress(&self) -> bool {
        false
    }

    async fn is_self_deletion_scheduled(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(self
            .overview(ctx.data::<ApiRequest>()?)
            .await?
            .marked_for_deletion)
    }

    async fn permanent_deletion_date(&self, ctx: &Context<'_>) -> Result<Option<&str>> {
        Ok(Some(
            &self
                .overview(ctx.data::<ApiRequest>()?)
                .await?
                .permanent_deletion_date,
        ))
    }

    async fn recent_issue_boards(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<Connection<OpaqueCursor<i64>, boards::BoardObject>>> {
        if !self
            .overview(ctx.data::<ApiRequest>()?)
            .await?
            .issues_available
        {
            return Ok(None);
        }
        boards::recent(ctx, super::group_planning::Scope::Project(self.0.id))
            .await
            .map(Some)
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
            include_descendant_groups: None,
            only_group_labels: None,
        };
        filter
            .read(
                ctx,
                super::group_planning::Scope::Project(self.0.id),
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
            include_descendants: None,
            timeframe,
            containing_date,
        };
        filter
            .read(
                ctx,
                super::group_planning::Scope::Project(self.0.id),
                planning::Page {
                    after,
                    before,
                    first,
                    last,
                },
            )
            .await
    }

    async fn boards(
        &self,
        ctx: &Context<'_>,
        id: Option<boards::BoardId>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<Connection<OpaqueCursor<i64>, boards::BoardObject>>> {
        if !self
            .overview(ctx.data::<ApiRequest>()?)
            .await?
            .issues_available
        {
            return Ok(None);
        }
        boards::list(
            ctx,
            super::group_planning::Scope::Project(self.0.id),
            id,
            after,
            before,
            first,
            last,
        )
        .await
        .map(Some)
    }

    async fn board(
        &self,
        ctx: &Context<'_>,
        id: boards::BoardId,
    ) -> Result<Option<boards::BoardObject>> {
        if !self
            .overview(ctx.data::<ApiRequest>()?)
            .await?
            .issues_available
        {
            return Ok(None);
        }
        boards::detail(ctx, super::group_planning::Scope::Project(self.0.id), id).await
    }

    async fn user_permissions(&self, ctx: &Context<'_>) -> Result<ProjectPermissions> {
        let request = ctx.data::<ApiRequest>()?;
        let level = self.0.direct_level.max(self.0.group_level);
        let owner = level == Some(i32::from(Permission::Manage.level()));
        let download_code = self.0.code_visible();
        let contributes = crate::project_contribution::allowed(&request.actor, download_code);
        let (writable, create_merge_request_in) = if contributes {
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            let writable = super::lifecycle::is_writable(&mut db, self.0.id)
                .await
                .map_err(graphql_error)?;
            let create_merge_request_in = writable
                && super::merge_request_access::existing_access(&mut db, self.0.id, &request.actor)
                    .await
                    .map_err(graphql_error)?;
            (writable, create_merge_request_in)
        } else {
            (false, false)
        };
        // Public repository access omits Guest and Planner grants. Design
        // permissions use actual project membership even for public projects.
        let fields = ctx.look_ahead();
        let design = if !request.actor.is_empty()
            && ["createDesign", "updateDesign", "moveDesign"]
                .iter()
                .any(|field| fields.field(field).exists())
        {
            sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM project_membership m JOIN forge_projects p ON p.id=m.id
                 WHERE m.id=$1 AND m.actor=$2 AND greatest(m.direct_level,m.group_level)>=$3
                 AND NOT p.archived AND p.deletion_marked_at IS NULL
                 AND NOT forge_group_archived(p.namespace_id) AND NOT forge_group_pending_deletion(p.namespace_id))",
            )
            .bind(self.0.id)
            .bind(&request.actor)
            .bind(i32::from(Permission::Plan.level()))
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?
        } else {
            false
        };
        let create_issue = if !request.actor.is_empty() && fields.field("createIssue").exists() {
            let metadata = self.overview(request).await?;
            metadata.issues_available && !metadata.archived && !metadata.marked_for_deletion
        } else {
            false
        };
        let create_snippet = if fields.field("createSnippet").exists() && level >= Some(20) {
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            super::snippets::can_create(&mut db, self.0.id)
                .await
                .map_err(graphql_error)?
        } else {
            false
        };
        Ok(ProjectPermissions {
            read_project: true,
            admin_project: writable
                && level.is_some_and(|level| level >= i32::from(Permission::Maintain.level())),
            create_snippet,
            create_issue,
            push_code: writable
                && level.is_some_and(|level| level >= i32::from(Permission::Write.level())),
            download_code,
            create_merge_request_in,
            create_merge_request_from: create_merge_request_in
                && level.is_some_and(|level| level >= i32::from(Permission::Write.level())),
            fork_project: contributes,
            archive_project: owner,
            remove_project: owner,
            view_edit_page: level
                .is_some_and(|level| level >= i32::from(Permission::Maintain.level())),
            can_leave: self.0.direct_level.is_some() && !owner,
            change_namespace: owner && writable,
            create_design: design,
            update_design: design,
            move_design: design,
            generate_description: false,
        })
    }

    #[graphql(complexity = "50 + child_complexity")]
    async fn commit_references(
        &self,
        ctx: &Context<'_>,
        commit_sha: String,
    ) -> Result<Option<commit_references::CommitReferences>> {
        if !self.0.code_visible() {
            return Ok(None);
        }
        let request = ctx.data::<ApiRequest>()?;
        let (_, repo) = super::open_repository(&request.app, request.actor.clone(), self.0.clone())
            .map_err(graphql_error)?;
        commit_references::CommitReferences::load(&repo, &commit_sha)
            .await
            .map(Some)
    }

    async fn repository(&self, ctx: &Context<'_>) -> Result<Option<repository::RepositoryObject>> {
        if !self.0.code_visible() {
            return Ok(None);
        }
        let repo = if let Some(repo) = &self.1 {
            Arc::clone(repo)
        } else {
            let request = ctx.data::<ApiRequest>()?;
            let (_, repo) =
                super::open_repository(&request.app, request.actor.clone(), self.0.clone())
                    .map_err(graphql_error)?;
            Arc::new(repo)
        };
        Ok(Some(repository::RepositoryObject::new(
            self.0.default_branch.clone(),
            repo,
        )))
    }

    #[graphql(complexity = "50 + child_complexity")]
    #[allow(clippy::too_many_arguments)]
    async fn merge_requests(
        &self,
        ctx: &Context<'_>,
        state: Option<blob_merge_requests::State>,
        target_branches: Option<Vec<String>>,
        blob_path: Option<String>,
        created_after: Option<Time>,
        sort: Option<mr_list::Sort>,
        search: Option<String>,
        #[graphql(name = "in")] search_in: Option<Vec<mr_list::IssuableSearchableField>>,
        approved_by: Option<Vec<String>>,
        assignee_username: Option<String>,
        assignee_wildcard_id: Option<boards::label_lists::cards::AssigneeWildcard>,
        reviewer_username: Option<String>,
        reviewer_wildcard_id: Option<mr_list::ReviewerWildcard>,
        author_username: Option<String>,
        draft: Option<bool>,
        label_name: Option<Vec<Option<String>>>,
        release_tag: Option<String>,
        merged_by: Option<String>,
        milestone_title: Option<String>,
        milestone_wildcard_id: Option<boards::label_lists::cards::MilestoneWildcard>,
        my_reaction_emoji: Option<String>,
        source_branches: Option<Vec<String>>,
        deployed_before: Option<Time>,
        deployed_after: Option<Time>,
        environment_name: Option<String>,
        subscribed: Option<mr_list::SubscriptionStatus>,
        merged_before: Option<Time>,
        merged_after: Option<Time>,
        not: Option<mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<mr_list::UnionedMergeRequestFilterInput>,
        before: Option<String>,
        after: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<mr_list::MergeRequestConnection>> {
        Box::pin(mr_list::list(
            ctx,
            self,
            mr_list::Filters {
                state,
                target_branches,
                blob_path,
                created_after,
                sort,
                search,
                search_in,
                approved_by,
                assignee_username,
                assignee_wildcard_id,
                reviewer_username,
                reviewer_wildcard_id,
                author_username,
                draft,
                label_name,
                release_tag,
                merged_by,
                milestone_title,
                milestone_wildcard_id,
                my_reaction_emoji,
                source_branches,
                deployed_before,
                deployed_after,
                environment_name,
                subscribed,
                merged_before,
                merged_after,
                not,
                or,
            },
            mr_list::Pagination {
                before,
                after,
                first,
                last,
            },
        ))
        .await
    }

    async fn merge_request(
        &self,
        ctx: &Context<'_>,
        iid: String,
    ) -> Result<Option<mr_list::MergeRequestObject>> {
        mr_list::by_iid(ctx, self, &iid).await
    }

    #[allow(clippy::too_many_arguments)]
    async fn pipelines(
        &self,
        ctx: &Context<'_>,
        scope: Option<super::pipeline_index::Scope>,
        source: Option<String>,
        #[graphql(name = "ref")] reference: Option<String>,
        status: Option<pipeline_header::Status>,
        username: Option<String>,
        ids: Option<Vec<ID>>,
        first: Option<i32>,
        last: Option<i32>,
        before: Option<String>,
        after: Option<String>,
    ) -> Result<Option<PipelineConnection>> {
        pipeline_list::Query {
            scope: scope.unwrap_or_default(),
            source,
            reference,
            status,
            username,
            ids,
            paging: mr_list::Pagination {
                first,
                last,
                before,
                after,
            },
        }
        .load(ctx, &self.0)
        .await
    }

    async fn ci_template(
        &self,
        ctx: &Context<'_>,
        name: String,
    ) -> Result<Option<pipeline_editor::CiTemplate>> {
        pipeline_editor::template(ctx, &self.0, &name).await
    }

    async fn pipeline(
        &self,
        ctx: &Context<'_>,
        iid: Option<ID>,
        sha: Option<String>,
    ) -> Result<Option<Pipeline>> {
        if let Some(sha) = sha {
            if iid.is_some() {
                return Err(Error::new("Specify either iid or sha"));
            }
            return pipeline_editor::by_sha(ctx, &self.0, &sha).await;
        }
        let Some(iid) = iid else {
            return project_overview::latest_pipeline(ctx, &self.0).await;
        };
        if !self.0.code_visible() {
            return pipeline_needs::guest_summary(ctx, &self.0, iid).await;
        }
        Box::pin(pipeline_needs::pipeline(ctx, &self.0, iid)).await
    }

    async fn job(
        &self,
        ctx: &Context<'_>,
        id: pipeline_needs::JobId,
    ) -> Result<Option<pipeline_needs::CiJob>> {
        pipeline_needs::project_job(ctx, &self.0, id).await
    }

    #[allow(clippy::too_many_arguments)]
    async fn jobs(
        &self,
        ctx: &Context<'_>,
        with_artifacts: Option<bool>,
        statuses: Option<Vec<pipeline_needs::CiJobStatus>>,
        sources: Option<Vec<pipeline_needs::CiJobSource>>,
        name: Option<String>,
        kind: Option<pipeline_needs::CiJobKind>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
    ) -> Result<Option<pipeline_needs::CiJobConnection>> {
        Box::pin(pipeline_needs::artifact_management::jobs(
            ctx,
            &self.0,
            pipeline_needs::artifact_management::Filter {
                with_artifacts,
                statuses,
                sources,
                name,
                kind,
            },
            mr_list::Pagination {
                first,
                last,
                after,
                before,
            },
        ))
        .await
    }

    async fn ci_pipeline_creation_inputs(
        &self,
        ctx: &Context<'_>,
        #[graphql(name = "ref")] reference: String,
        #[graphql(name = "failOnCacheMiss", default)] _fail_on_cache_miss: bool,
    ) -> Result<Option<Vec<pipeline_inputs::CiInputsSpec>>> {
        pipeline_inputs::preview(ctx.data::<ApiRequest>()?, &self.0, &reference).await
    }

    async fn ci_config_variables(
        &self,
        ctx: &Context<'_>,
        #[graphql(name = "ref")] reference: String,
        #[graphql(name = "failOnCacheMiss", default)] _fail_on_cache_miss: bool,
    ) -> Result<Option<Vec<crate::ci::ConfigVariable>>> {
        pipeline_launch::config_variables(ctx.data::<ApiRequest>()?, &self.0, &reference).await
    }

    async fn ci_pipeline_creation_request(
        &self,
        ctx: &Context<'_>,
        request_id: String,
    ) -> Result<Option<mr_list::pipeline_tab::PipelineCreationRequest>> {
        Box::pin(mr_list::pipeline_tab::project_creation_request(
            ctx,
            &self.0,
            &request_id,
        ))
        .await
    }

    async fn project_plan_limits(&self, ctx: &Context<'_>) -> Result<Option<ProjectPlanLimits>> {
        let role = Permission::from_role(&self.0.role).map_err(graphql_error)?;
        let writable = if role >= Permission::Write {
            let request = ctx.data::<ApiRequest>()?;
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            super::lifecycle::is_writable(&mut db, self.0.id)
                .await
                .map_err(graphql_error)?
        } else {
            false
        };
        Ok(Some(ProjectPlanLimits {
            ci_pipeline_schedules: writable.then_some(pipeline_schedules::PROJECT_LIMIT as i32),
        }))
    }

    #[allow(clippy::too_many_arguments)]
    async fn pipeline_schedules(
        &self,
        ctx: &Context<'_>,
        status: Option<PipelineScheduleStatus>,
        ids: Option<Vec<ID>>,
        sort: Option<PipelineScheduleSort>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<ScheduleConnection>> {
        if !self.0.code_visible() {
            return Ok(None);
        }
        PageRequest {
            status,
            ids,
            sort,
            after,
            before,
            first,
            last,
        }
        .load(ctx, self.0.api_id)
        .await
    }

    async fn pages_force_https(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(pages::flags(ctx, &self.0).await?.1)
    }
    async fn pages_use_unique_domain(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(pages::flags(ctx, &self.0).await?.0)
    }
    #[allow(clippy::too_many_arguments)]
    async fn pages_deployments(
        &self,
        ctx: &Context<'_>,
        active: Option<bool>,
        versioned: Option<bool>,
        sort: Option<pages::Sort>,
        first: Option<i32>,
        after: Option<String>,
        last: Option<i32>,
        before: Option<String>,
    ) -> Result<Option<pages::Deployments>> {
        pages::Query {
            active,
            versioned,
            sort,
            first,
            after,
            last,
            before,
        }
        .load(ctx, &self.0)
        .await
    }

    async fn environment(
        &self,
        ctx: &Context<'_>,
        name: Option<String>,
    ) -> Result<Option<EnvironmentObject>> {
        let request = ctx.data::<ApiRequest>()?;
        if let Err(error) = environments::permission(&self.0, Permission::Read) {
            return if error.0 == StatusCode::FORBIDDEN {
                Ok(None)
            } else {
                Err(graphql_error(error))
            };
        }
        let row = sqlx::query_as::<_, environments::Environment>(
            "SELECT * FROM ci_environments WHERE project_id=$1 AND ($2::text IS NULL OR name=$2) ORDER BY id LIMIT 1",
        )
        .bind(self.0.id)
        .bind(name.filter(|value| !value.trim().is_empty()))
        .fetch_optional(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(row.map(|row| EnvironmentObject::new(&self.0, row)))
    }

    async fn deployment(
        &self,
        ctx: &Context<'_>,
        iid: ID,
    ) -> Result<Option<environment_history::Deployment>> {
        environment_history::deployment(ctx, &self.0, iid).await
    }

    async fn cluster_agents(
        &self,
    ) -> Option<Connection<EnvironmentCursor, environment_history::ClusterAgent>> {
        Some(Connection::new(false, false))
    }

    async fn user_access_authorized_agents(
        &self,
        ctx: &Context<'_>,
    ) -> Result<
        Option<
            Connection<EnvironmentCursor, environment_history::ClusterAgentAuthorizationUserAccess>,
        >,
    > {
        let request = ctx.data::<ApiRequest>()?;
        let can_read = !request.actor.is_empty()
            && environments::permission(&self.0, Permission::Write).is_ok();
        Ok(can_read.then(|| Connection::new(false, false)))
    }

    #[allow(clippy::too_many_arguments)]
    async fn environments(
        &self,
        ctx: &Context<'_>,
        name: Option<String>,
        search: Option<String>,
        states: Option<Vec<String>>,
        #[graphql(name = "type")] folder: Option<String>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<Connection<EnvironmentCursor, EnvironmentObject>>> {
        let request = ctx.data::<ApiRequest>()?;
        if let Err(error) = environments::permission(&self.0, Permission::Read) {
            return if error.0 == StatusCode::FORBIDDEN {
                Ok(None)
            } else {
                Err(graphql_error(error))
            };
        }
        let states = states.filter(|states| !states.is_empty());
        if states.as_ref().is_some_and(|states| {
            states
                .iter()
                .any(|state| !matches!(state.as_str(), "available" | "stopping" | "stopped"))
        }) {
            return Err(Error::new("Requested states are invalid"));
        }
        let project = &self.0;
        let present = |value: Option<String>| value.filter(|value| !value.trim().is_empty());
        let name = present(name);
        let search = present(search);
        let folder = present(folder);
        connection::query(after, before, first, last, |after: Option<EnvironmentCursor>, before: Option<EnvironmentCursor>, first, last| async move {
            let limit = first.or(last).unwrap_or(100).min(100);
            let backwards = last.is_some();
            let order = if backwards { "ASC" } else { "DESC" };
            let mut rows: Vec<environments::Environment> = sqlx::query_as(&format!(
                "SELECT * FROM ci_environments
                 WHERE project_id=$1 AND ($2::text IS NULL OR name=$2)
                   AND ($3::text IS NULL OR starts_with(lower(name),lower($3)) OR
                       (strpos(name,'/')>0 AND starts_with(lower(ltrim(ltrim(name,split_part(name,'/',1)),'/')),lower($3))))
                   AND ($4::text[] IS NULL OR state=ANY($4))
                   AND ($5::text IS NULL OR (strpos(name,'/')>0 AND split_part(name,'/',1)=$5))
                   AND ($6::bigint IS NULL OR id<$6) AND ($7::bigint IS NULL OR id>$7)
                 ORDER BY id {order} LIMIT $8"
            ))
            .bind(project.id)
            .bind(name)
            .bind(search)
            .bind(states)
            .bind(folder)
            .bind(after.as_ref().map(|cursor| cursor.0))
            .bind(before.as_ref().map(|cursor| cursor.0))
            .bind((limit + 1) as i64)
            .fetch_all(&request.app.db)
            .await
            .map_err(|error| graphql_error(internal(error)))?;
            let extra = rows.len() > limit;
            rows.truncate(limit);
            if backwards {
                rows.reverse();
            }
            let mut page = Connection::new(after.is_some() || (backwards && extra), before.is_some() || (!backwards && extra));
            page.edges.extend(rows.into_iter().map(|row| {
                Edge::new(EnvironmentCursor(row.id), EnvironmentObject::new(project, row))
            }));
            Ok::<_, Error>(page)
        }).await.map(Some)
    }
}

struct EnvironmentCursor(i64);

#[derive(Serialize, Deserialize)]
struct EnvironmentCursorKey {
    id: String,
}

impl CursorType for EnvironmentCursor {
    type Error = &'static str;

    fn decode_cursor(cursor: &str) -> std::result::Result<Self, Self::Error> {
        OpaqueCursor::<EnvironmentCursorKey>::decode_cursor(cursor)
            .ok()
            .and_then(|cursor| cursor.id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or("Please provide a valid cursor")
    }

    fn encode_cursor(&self) -> String {
        OpaqueCursor(EnvironmentCursorKey {
            id: self.0.to_string(),
        })
        .encode_cursor()
    }
}

#[derive(Enum, Clone, Copy, Eq, PartialEq)]
enum DeploymentTier {
    Production,
    Staging,
    Testing,
    Development,
    Other,
}

#[derive(Enum, Clone, Copy, Eq, PartialEq)]
enum AutoStopSetting {
    Always,
    WithAction,
}

#[derive(Clone, Copy)]
struct Time(DateTime<Utc>, SecondsFormat);

impl Time {
    fn millis(time: DateTime<Utc>) -> Self {
        Self(time, SecondsFormat::Millis)
    }
}

#[Scalar(name = "Time")]
impl ScalarType for Time {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        super::parse_timestamp(&value)
            .or_else(|_| {
                DateTime::parse_from_str(&value, "%Y-%m-%d %H:%M:%S%.f %z")
                    .map(|date| date.to_utc())
            })
            .or_else(|_| {
                // The original blob badge formats its UTC cutoff with dateformat's Z token.
                chrono::NaiveDateTime::parse_from_str(&value, "%Y-%m-%d %H:%M:%S UTC")
                    .map(|date| date.and_utc())
            })
            .map(Self::millis)
            .map_err(InputValueError::custom)
    }

    fn to_value(&self) -> Value {
        Value::String(self.0.to_rfc3339_opts(self.1, true))
    }
}

#[derive(SimpleObject)]
#[graphql(name = "Environment", complex)]
struct EnvironmentObject {
    #[graphql(skip)]
    project: Project,
    #[graphql(skip)]
    number: i64,
    id: ID,
    name: String,
    path: String,
    slug: Option<String>,
    state: String,
    tier: Option<DeploymentTier>,
    external_url: Option<String>,
    description: Option<String>,
    kubernetes_namespace: Option<String>,
    flux_resource_path: Option<String>,
    cluster_agent: Option<environment_history::ClusterAgent>,
    created_at: Option<Time>,
    updated_at: Option<Time>,
    auto_stop_at: Option<Time>,
    auto_stop_setting: Option<AutoStopSetting>,
}

impl EnvironmentObject {
    fn new(project: &Project, row: environments::Environment) -> Self {
        Self {
            project: project.clone(),
            number: row.id,
            id: ID(format!("gid://gitlab/Environment/{}", row.id)),
            path: format!(
                "/{}/{}/-/environments/{}",
                project.owner, project.name, row.id
            ),
            name: row.name,
            slug: Some(row.slug),
            state: row.state,
            tier: Some(match row.tier.as_str() {
                "production" => DeploymentTier::Production,
                "staging" => DeploymentTier::Staging,
                "testing" => DeploymentTier::Testing,
                "development" => DeploymentTier::Development,
                _ => DeploymentTier::Other,
            }),
            external_url: row.external_url,
            description: row.description,
            kubernetes_namespace: None,
            flux_resource_path: None,
            cluster_agent: None,
            created_at: Some(Time::millis(row.created_at)),
            updated_at: Some(Time::millis(row.updated_at)),
            auto_stop_at: row.auto_stop_at.map(Time::millis),
            auto_stop_setting: Some(if row.auto_stop_setting == "with_action" {
                AutoStopSetting::WithAction
            } else {
                AutoStopSetting::Always
            }),
        }
    }
}

struct EnvironmentId(i64);

#[Scalar(name = "EnvironmentID")]
impl ScalarType for EnvironmentId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix("gid://gitlab/Environment/")
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid Environment global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/Environment/{}", self.0))
    }
}

#[derive(InputObject)]
struct EnvironmentStopInput {
    id: EnvironmentId,
    force: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct EnvironmentStopPayload {
    environment: Option<EnvironmentObject>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

struct ScheduleId(i64);

#[Scalar(name = "CiPipelineScheduleID")]
impl ScalarType for ScheduleId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix(SCHEDULE_ID_PREFIX)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid pipeline schedule global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{SCHEDULE_ID_PREFIX}{}", self.0))
    }
}

#[derive(InputObject)]
struct PipelineSchedulePlayInput {
    id: ScheduleId,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
#[graphql(complex)]
struct PipelineSchedule {
    id: ID,
    #[graphql(skip)]
    number: i64,
    #[graphql(skip)]
    table: Option<pipeline_schedules::table::Detail>,
    owner: Option<ScheduleOwner>,
    description: Option<String>,
    active: bool,
    #[graphql(name = "ref")]
    reference: Option<String>,
    for_tag: bool,
    cron: String,
    cron_timezone: String,
}

#[derive(SimpleObject)]
struct PipelineScheduleVariableConnection {
    nodes: Vec<PipelineScheduleVariable>,
}

#[derive(SimpleObject)]
struct PipelineScheduleVariable {
    id: ID,
    key: String,
    value: String,
    variable_type: CiVariableType,
}

#[derive(SimpleObject)]
struct CiInputsConnection {
    nodes: Vec<CiScheduleInput>,
}

#[derive(SimpleObject)]
struct CiScheduleInput {
    name: String,
    value: CiInputsValue,
}

#[derive(SimpleObject)]
struct PipelineSchedulePermissions {
    play_pipeline_schedule: bool,
    update_pipeline_schedule: bool,
    admin_pipeline_schedule: bool,
}

#[derive(SimpleObject)]
#[graphql(complex)]
struct Pipeline {
    id: ID,
    #[graphql(skip)]
    number: i64,
    iid: Option<String>,
    name: Option<String>,
    path: Option<String>,
    sha: Option<String>,
    uses_needs: Option<bool>,
    cancelable: Option<bool>,
    retryable: Option<bool>,
    active: bool,
    #[graphql(skip)]
    source_job: Option<Arc<pipeline_needs::CiJob>>,
    project: Option<Box<ProjectObject>>,
    detailed_status: DetailedStatus,
    stages: Option<pipeline_needs::CiStageConnection>,
    error_messages: Option<PipelineMessageConnection>,
    warning_messages: Option<PipelineMessageConnection>,
    #[graphql(flatten)]
    header: Box<pipeline_header::Fields>,
}

impl Pipeline {
    fn new(id: i64, group: &str, project_path: &str) -> Self {
        let path = format!("{project_path}/-/pipelines/{id}");
        let mut pipeline = Self::summary(id, group);
        pipeline.detailed_status.details_path = Some(path.clone());
        pipeline.path = Some(path);
        pipeline
    }

    fn summary(id: i64, group: &str) -> Self {
        let mut detailed_status = DetailedStatus::new(group, format!("{id}-{id}"));
        match group {
            "scheduled" => {
                detailed_status.text = "Delayed";
                detailed_status.label = "waiting for delayed job";
            }
            "manual" => {
                detailed_status.text = "Blocked";
                detailed_status.label = "waiting for manual action";
            }
            _ => {}
        }
        Self {
            id: ID(format!("gid://gitlab/Ci::Pipeline/{id}")),
            number: id,
            iid: None,
            name: None,
            detailed_status,
            path: None,
            sha: None,
            uses_needs: None,
            cancelable: None,
            retryable: None,
            active: matches!(
                group,
                "waiting_for_resource"
                    | "preparing"
                    | "waiting_for_callback"
                    | "pending"
                    | "running"
            ),
            source_job: None,
            project: None,
            stages: None,
            error_messages: None,
            warning_messages: None,
            header: Default::default(),
        }
    }
}

#[ComplexObject]
impl Pipeline {
    async fn jobs(
        &self,
        ctx: &Context<'_>,
        security_report_types: Option<Vec<pipeline_needs::SecurityReportType>>,
        when_executed: Option<Vec<String>>,
        retried: Option<bool>,
    ) -> Result<Option<pipeline_needs::CiJobConnection>> {
        pipeline_needs::pipeline_jobs(
            ctx,
            self.number,
            security_report_types.as_deref(),
            when_executed.filter(|values| !values.is_empty()),
            retried.unwrap_or(false),
        )
        .await
    }

    async fn pipeline_schedule(&self, ctx: &Context<'_>) -> Result<Option<PipelineSchedule>> {
        pipeline_list::schedule(ctx, self.number).await
    }

    async fn downstream(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
    ) -> Result<PipelineConnection> {
        pipeline_needs::downstream_pipelines(
            ctx.data::<ApiRequest>()?,
            self.number,
            first.unwrap_or(20).clamp(0, 100),
        )
        .await
    }

    async fn upstream(&self, ctx: &Context<'_>) -> Result<Option<Pipeline>> {
        pipeline_needs::upstream_pipeline(ctx.data::<ApiRequest>()?, self.number).await
    }

    async fn source_job(&self, ctx: &Context<'_>) -> Result<Option<Arc<pipeline_needs::CiJob>>> {
        if let Some(job) = &self.source_job {
            return Ok(Some(job.clone()));
        }
        let job = pipeline_needs::source_job(ctx.data::<ApiRequest>()?, self.number).await?;
        Ok(job.map(Arc::new))
    }
}

#[derive(SimpleObject)]
#[graphql(complex)]
struct PipelineConnection {
    nodes: Vec<Pipeline>,
    #[graphql(skip)]
    count: i32,
    page_info: connection::PageInfo,
}

impl PipelineConnection {
    fn complete(nodes: Vec<Pipeline>) -> Self {
        Self {
            count: nodes.len() as i32,
            nodes,
            page_info: connection::PageInfo {
                has_previous_page: false,
                has_next_page: false,
                start_cursor: None,
                end_cursor: None,
            },
        }
    }
}

#[ComplexObject]
impl PipelineConnection {
    async fn count(&self, limit: Option<i32>) -> i32 {
        limit.map_or(self.count, |n| self.count.min(n.max(0).saturating_add(1)))
    }
    async fn edges(&self) -> Vec<PipelineEdge<'_>> {
        self.nodes
            .iter()
            .map(|node| PipelineEdge { node })
            .collect()
    }
}

#[derive(SimpleObject)]
struct PipelineEdge<'a> {
    node: &'a Pipeline,
}

#[derive(Default, SimpleObject)]
struct PipelineMessageConnection {
    nodes: Vec<PipelineMessage>,
}

#[derive(SimpleObject)]
struct PipelineMessage {
    id: ID,
    content: String,
}

#[derive(SimpleObject)]
struct DetailedStatus {
    id: ID,
    name: String,
    group: String,
    icon: String,
    label: &'static str,
    text: &'static str,
    tooltip: Option<String>,
    has_details: bool,
    details_path: Option<String>,
    deployment_details_path: Option<String>,
    action: Option<StatusAction>,
    favicon: Option<String>,
}

impl DetailedStatus {
    fn new(group: &str, subject_and_parent: String) -> Self {
        let (text, label) = match group {
            "success" => ("Passed", "passed"),
            "success-with-warnings" => ("Warning", "passed with warnings"),
            "failed" => ("Failed", "failed"),
            "failed-with-warnings" => ("Failed", "failed (allowed to fail)"),
            "running" => ("Running", "running"),
            "pending" => ("Pending", "pending"),
            "canceling" => ("Canceling", "canceling"),
            "canceled" => ("Canceled", "canceled"),
            "manual" => ("Manual", "manual action"),
            "skipped" => ("Skipped", "skipped"),
            "scheduled" => ("Scheduled", "scheduled"),
            "waiting_for_resource" => ("Waiting for resource", "waiting for resource"),
            _ => ("Created", "created"),
        };
        let icon = if group.ends_with("-with-warnings") {
            "status_warning".into()
        } else {
            format!("status_{group}")
        };
        Self {
            id: ID(format!("{group}-{subject_and_parent}")),
            name: group.replace('-', "_").to_ascii_uppercase(),
            group: group.to_owned(),
            icon,
            label,
            text,
            tooltip: None,
            has_details: false,
            details_path: None,
            deployment_details_path: None,
            action: None,
            favicon: None,
        }
    }
}

#[derive(SimpleObject)]
struct StatusAction {
    method: &'static str,
    id: String,
    icon: &'static str,
    path: String,
    title: &'static str,
    button_title: &'static str,
    confirmation_message: Option<String>,
}

#[ComplexObject]
impl PipelineSchedule {
    async fn ref_for_display(&self) -> Option<&str> {
        self.reference.as_deref()
    }

    async fn edit_path(&self) -> Option<String> {
        self.table.as_ref().filter(|table| table.edit).map(|table| {
            format!(
                "{}/-/pipeline_schedules/{}/edit",
                table.project_path, self.number
            )
        })
    }

    async fn ref_path(&self) -> Option<String> {
        const REF_PATH: &percent_encoding::AsciiSet = &percent_encoding::CONTROLS
            .add(b'%')
            .add(b'#')
            .add(b'?')
            .add(b' ');
        let table = self.table.as_ref()?;
        let reference = self.reference.as_deref()?;
        let reference = percent_encoding::utf8_percent_encode(reference, REF_PATH);
        Some(format!("{}/-/commits/{reference}", table.project_path))
    }

    async fn next_run_at(&self) -> Option<String> {
        self.table
            .as_ref()
            .map(|table| table.next_run_at.to_rfc3339_opts(SecondsFormat::Secs, true))
    }

    async fn real_next_run(&self) -> Option<String> {
        self.table
            .as_ref()
            .map(|table| table.next_run_at.to_rfc3339_opts(SecondsFormat::Secs, true))
    }

    async fn user_permissions(&self) -> Option<PipelineSchedulePermissions> {
        self.table
            .as_ref()
            .map(|table| PipelineSchedulePermissions {
                play_pipeline_schedule: table.play,
                update_pipeline_schedule: table.edit,
                admin_pipeline_schedule: table.admin,
            })
    }

    async fn last_pipeline(&self) -> Option<Pipeline> {
        let table = self.table.as_ref()?;
        let row = table.pipeline.as_ref()?;
        let id = row.get("id")?.as_i64()?;
        let group = row.get("status")?.as_str()?;
        Some(Pipeline::new(id, group, &table.project_path))
    }

    async fn inputs(&self) -> Option<CiInputsConnection> {
        let entries = self.table.as_ref()?.inputs.as_ref()?;
        Some(CiInputsConnection {
            nodes: entries
                .iter()
                .map(|row| CiScheduleInput {
                    name: row.name.clone(),
                    value: CiInputsValue(row.value.clone()),
                })
                .collect(),
        })
    }

    async fn variables(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<PipelineScheduleVariableConnection>> {
        if let Some(table) = &self.table {
            return Ok(table.variables.as_deref().map(schedule_variable_nodes));
        }
        let request = ctx.data::<ApiRequest>()?;
        let project = project_for_schedule(request, &ScheduleId(self.number)).await?;
        let variables = pipeline_schedules::variables_for_viewer(
            &request.app,
            &request.headers,
            &project,
            self.number,
        )
        .await
        .map_err(graphql_error)?;
        Ok(variables.as_deref().map(schedule_variable_nodes))
    }
}

fn schedule_variable_nodes(
    variables: &[pipeline_schedules::StoredVariable],
) -> PipelineScheduleVariableConnection {
    PipelineScheduleVariableConnection {
        nodes: variables
            .iter()
            .map(|variable| PipelineScheduleVariable {
                id: ID(format!("{SCHEDULE_VARIABLE_ID_PREFIX}{}", variable.id)),
                key: variable.key.clone(),
                value: variable.value.clone(),
                variable_type: if variable.variable_type == "file" {
                    CiVariableType::File
                } else {
                    CiVariableType::EnvVar
                },
            })
            .collect(),
    }
}

#[derive(SimpleObject)]
#[graphql(name = "UserCore", complex)]
pub(super) struct ScheduleOwner {
    id: ID,
    username: String,
    name: String,
    avatar_url: Option<String>,
    web_path: String,
    email: Option<String>,
    composite_identity_enforced: bool,
    #[graphql(name = "type")]
    user_type: pipeline_header::UserType,
    merge_request_interaction: Option<mr_list::item::UserMergeRequestInteraction>,
    #[graphql(skip)]
    status_cache: Option<pipeline_header::UserStatus>,
    group_count: Option<i32>,
    project_count: Option<i32>,
}

#[derive(SimpleObject)]
struct UserCalloutConnection {
    nodes: Vec<UserCallout>,
}

#[derive(SimpleObject)]
struct UserCallout {
    feature_name: Option<UserCalloutFeatureNameEnum>,
    dismissed_at: Option<Time>,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
enum UserCalloutFeatureNameEnum {
    InlineBlamePopover,
    FileTreeBrowserPopover,
    UseGitlabLocallyHomepageWidget,
    MergeRequestDashboardDisplayPreferencesPopover,
    MergeRequestDashboardShowDrafts,
}

impl UserCalloutFeatureNameEnum {
    fn from_feature(name: &str) -> Option<Self> {
        match name {
            "inline_blame_popover" => Some(Self::InlineBlamePopover),
            "file_tree_browser_popover" => Some(Self::FileTreeBrowserPopover),
            "use_gitlab_locally_homepage_widget" => Some(Self::UseGitlabLocallyHomepageWidget),
            "merge_request_dashboard_display_preferences_popover" => {
                Some(Self::MergeRequestDashboardDisplayPreferencesPopover)
            }
            "merge_request_dashboard_show_drafts" => Some(Self::MergeRequestDashboardShowDrafts),
            _ => None,
        }
    }
}

#[derive(InputObject)]
struct UserCalloutCreateInput {
    feature_name: String,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct UserCalloutDeleteInput {
    feature_name: String,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct UserCalloutDeletePayload {
    user_callout: Option<UserCallout>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct UserCalloutCreatePayload {
    user_callout: UserCallout,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

impl ScheduleOwner {
    pub(super) async fn load_account(app: &App, id: i64, username: String) -> Result<Option<Self>> {
        let name: Option<String> = sqlx::query_scalar(
            "SELECT coalesce(display_name,username) FROM accounts WHERE username=$1",
        )
        .bind(&username)
        .fetch_optional(&app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(name.map(|name| Self::account(app, id, username, name)))
    }

    fn new(id: i64, username: String) -> Self {
        Self {
            id: ID(format!("gid://gitlab/User/{id}")),
            web_path: format!("/{username}"),
            name: username.clone(),
            username,
            avatar_url: Some(format!("/api/v4/users/{id}/avatar")),
            status_cache: None,
            group_count: None,
            project_count: None,
            email: None,
            composite_identity_enforced: false,
            user_type: pipeline_header::UserType::Human,
            merge_request_interaction: None,
        }
    }
}

impl From<pipeline_schedules::Schedule> for PipelineSchedule {
    fn from(row: pipeline_schedules::Schedule) -> Self {
        let for_tag = row.reference.starts_with("refs/tags/");
        let reference = row
            .reference
            .strip_prefix(if for_tag { "refs/tags/" } else { "refs/heads/" })
            .unwrap_or(&row.reference)
            .to_owned();
        Self {
            id: ID(format!("{SCHEDULE_ID_PREFIX}{}", row.id)),
            number: row.id,
            table: None,
            owner: Some(ScheduleOwner::new(row.owner_id, row.owner)),
            description: Some(row.description),
            active: row.active,
            reference: Some(reference),
            for_tag,
            cron: row.cron,
            cron_timezone: row.cron_timezone,
        }
    }
}

#[derive(SimpleObject)]
struct PipelineSchedulePlayPayload {
    pipeline_schedule: Option<PipelineSchedule>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct PipelineScheduleCreateInput {
    project_path: ID,
    description: String,
    #[graphql(name = "ref")]
    reference: String,
    cron: String,
    cron_timezone: Option<String>,
    active: Option<bool>,
    variables: Option<Vec<PipelineScheduleVariableInput>>,
    inputs: Option<Vec<CiInputsInput>>,
    client_mutation_id: Option<String>,
}

#[derive(Enum, Copy, Clone, Eq, PartialEq)]
enum CiVariableType {
    EnvVar,
    File,
}

struct ScheduleVariableId(i64);

#[Scalar(name = "CiPipelineScheduleVariableID")]
impl ScalarType for ScheduleVariableId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix(SCHEDULE_VARIABLE_ID_PREFIX)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid pipeline schedule variable global ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{SCHEDULE_VARIABLE_ID_PREFIX}{}", self.0))
    }
}

#[derive(InputObject)]
struct PipelineScheduleVariableInput {
    id: Option<ScheduleVariableId>,
    key: String,
    value: String,
    variable_type: CiVariableType,
    destroy: Option<bool>,
}

impl From<PipelineScheduleVariableInput> for pipeline_schedules::VariableChange {
    fn from(input: PipelineScheduleVariableInput) -> Self {
        Self {
            id: input.id.map(|id| id.0),
            fields: pipeline_schedules::NewVariable {
                key: input.key,
                value: input.value,
                variable_type: Some(match input.variable_type {
                    CiVariableType::EnvVar => "env_var".to_owned(),
                    CiVariableType::File => "file".to_owned(),
                }),
            },
            destroy: input.destroy.unwrap_or(false),
        }
    }
}

#[derive(InputObject)]
struct CiInputsInput {
    name: String,
    value: CiInputsValue,
    destroy: Option<bool>,
}

impl From<CiInputsInput> for pipeline_schedules::InputChange {
    fn from(input: CiInputsInput) -> Self {
        Self {
            name: input.name,
            value: Some(input.value.0),
            destroy: input.destroy.unwrap_or(false),
        }
    }
}

struct CiInputsValue(serde_json::Value);

#[Scalar]
impl ScalarType for CiInputsValue {
    fn parse(value: Value) -> InputValueResult<Self> {
        if matches!(
            value,
            Value::String(_) | Value::List(_) | Value::Number(_) | Value::Boolean(_)
        ) {
            value.into_json().map(Self).map_err(InputValueError::custom)
        } else {
            Err(InputValueError::custom("Invalid CI input value"))
        }
    }

    fn to_value(&self) -> Value {
        Value::from_json(self.0.clone()).expect("CI input is JSON")
    }
}

#[derive(SimpleObject)]
struct PipelineScheduleCreatePayload {
    pipeline_schedule: Option<PipelineSchedule>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct PipelineScheduleUpdateInput {
    id: ScheduleId,
    description: Option<String>,
    #[graphql(name = "ref")]
    reference: Option<String>,
    cron: Option<String>,
    cron_timezone: Option<String>,
    active: Option<bool>,
    variables: Option<Vec<PipelineScheduleVariableInput>>,
    inputs: Option<Vec<CiInputsInput>>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct PipelineScheduleUpdatePayload {
    pipeline_schedule: Option<PipelineSchedule>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct PipelineScheduleDeleteInput {
    id: ScheduleId,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct PipelineScheduleDeletePayload {
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct PipelineScheduleTakeOwnershipInput {
    id: ScheduleId,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct PipelineScheduleTakeOwnershipPayload {
    pipeline_schedule: Option<PipelineSchedule>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
struct RunnerCacheClearInput {
    project_id: project_id::ProjectId,
    #[graphql(name = "clientMutationId")]
    _client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct RunnerCacheClearPayload {
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

// A failed nullable mutation leaves its own field null and preserves sibling results.
fn mutation_payload<T>(ctx: &Context<'_>, result: Result<T>) -> Option<T> {
    match result {
        Ok(payload) => Some(payload),
        Err(error) => {
            ctx.add_error(ctx.set_error_path(error.into_server_error(ctx.item.pos)));
            None
        }
    }
}

#[derive(InputObject)]
struct CreateIssueInput {
    move_after_id: Option<ID>,
    label_ids: Option<Vec<ID>>,
    assignee_ids: Option<Vec<personal_access_tokens::UserId>>,
    milestone_id: Option<ID>,
    project_path: ID,
    title: String,
    description: Option<String>,
    confidential: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct CreateIssuePayload {
    issue: Option<boards::label_lists::cards::Card>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

async fn create_issue(ctx: &Context<'_>, input: CreateIssueInput) -> Result<CreateIssuePayload> {
    use super::{input::WriteError, issues};
    if !input.project_path.as_str().contains('/') {
        return Err(Error::new(DENIED));
    }
    let request = ctx.data::<ApiRequest>()?;
    let mut item = issues::NewIssue::report(
        input.title,
        input.description,
        input.confidential.unwrap_or_default(),
    );
    item.move_after_id = input
        .move_after_id
        .map(|id| work_items::create::global_id(&id, &["Issue"]))
        .transpose()?;
    let assignees = input.assignee_ids.unwrap_or_default();
    if assignees.len() > 1 {
        return Err(Error::new("Only one assignee is supported"));
    }
    item.assignment = super::members::Assignment::single(assignees.first().map(|user| user.0));
    item.label_ids = input
        .label_ids
        .unwrap_or_default()
        .iter()
        .map(|id| work_items::create::global_id(id, &["ProjectLabel", "GroupLabel"]))
        .collect::<Result<_>>()?;
    item.milestone_id = input
        .milestone_id
        .map(|id| work_items::create::global_id(&id, &["Milestone"]))
        .transpose()?;
    let mut payload = CreateIssuePayload {
        issue: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    };
    match issues::create_report(&request.app, &request.headers, &input.project_path, item).await {
        Ok((project, issue)) => {
            let mut page = boards::label_lists::cards::project_issues(
                ctx,
                project.project.id,
                Some(issue.iid),
                None,
                Some(1),
            )
            .await?;
            payload.issue = page.edges.pop().map(|edge| edge.node);
        }
        Err(WriteError::Access(error)) => return Err(graphql_error(error)),
        Err(WriteError::Validation(_, Json(body))) => {
            payload.errors.push(
                body["message"]
                    .as_str()
                    .or_else(|| body["error"].as_str())
                    .unwrap_or("Invalid issue")
                    .to_owned(),
            );
        }
    }
    Ok(payload)
}

struct Mutation;

#[Object]
impl Mutation {
    async fn tag_create(
        &self,
        ctx: &Context<'_>,
        input: tags::TagCreateInput,
    ) -> Result<tags::TagCreatePayload> {
        tags::create(ctx, input).await
    }

    async fn tag_delete(
        &self,
        ctx: &Context<'_>,
        input: tags::TagDeleteInput,
    ) -> Result<tags::TagDeletePayload> {
        tags::delete(ctx, input).await
    }

    async fn destroy_packages(
        &self,
        ctx: &Context<'_>,
        input: package_registry::DeletePackages,
    ) -> Result<package_registry::Deleted> {
        package_registry::delete_packages(ctx, input).await
    }
    async fn destroy_package_files(
        &self,
        ctx: &Context<'_>,
        input: package_registry::DeleteFiles,
    ) -> Result<package_registry::Deleted> {
        package_registry::delete_files(ctx, input).await
    }

    async fn project_ci_cd_settings_update(
        &self,
        ctx: &Context<'_>,
        input: ci_settings::ProjectCiCdSettingsUpdateInput,
    ) -> Result<ci_settings::ProjectCiCdSettingsUpdatePayload> {
        ci_settings::update(ctx, input).await
    }

    async fn wiki_page_subscribe(
        &self,
        ctx: &Context<'_>,
        input: wiki::WikiPageSubscribeInput,
    ) -> Result<wiki::WikiPageSubscribePayload> {
        wiki::subscribe(ctx, input).await
    }

    async fn branch_rule_create(
        &self,
        ctx: &Context<'_>,
        input: branch_rules::BranchRuleCreateInput,
    ) -> Result<branch_rules::BranchRulePayload> {
        branch_rules::create(ctx, input).await
    }
    async fn branch_rule_delete(
        &self,
        ctx: &Context<'_>,
        input: branch_rules::BranchRuleDeleteInput,
    ) -> Result<branch_rules::BranchRulePayload> {
        branch_rules::delete(ctx, input).await
    }
    async fn branch_rule_update(
        &self,
        ctx: &Context<'_>,
        input: branch_rules::BranchRuleUpdateInput,
    ) -> Result<branch_rules::BranchRulePayload> {
        branch_rules::update(ctx, input).await
    }

    async fn todo_create(
        &self,
        ctx: &Context<'_>,
        input: todos::TodoCreateInput,
    ) -> Result<todos::TodoPayload> {
        todos::create(ctx, input).await
    }

    async fn todo_mark_done(
        &self,
        ctx: &Context<'_>,
        input: todos::TodoMarkDoneInput,
    ) -> Result<todos::TodoPayload> {
        todos::mark_done(ctx, input).await
    }

    async fn todo_restore(
        &self,
        ctx: &Context<'_>,
        input: todos::TodoMarkDoneInput,
    ) -> Result<todos::TodoPayload> {
        todos::change_one(ctx, input, todos::Change::Restore).await
    }

    async fn todo_snooze(
        &self,
        ctx: &Context<'_>,
        input: todos::TodoSnoozeInput,
    ) -> Result<todos::TodoPayload> {
        todos::snooze(ctx, input).await
    }

    async fn todo_un_snooze(
        &self,
        ctx: &Context<'_>,
        input: todos::TodoMarkDoneInput,
    ) -> Result<todos::TodoPayload> {
        todos::change_one(ctx, input, todos::Change::Unsnooze).await
    }

    async fn todo_resolve_many(
        &self,
        ctx: &Context<'_>,
        input: todos::TodosInput,
    ) -> Result<todos::TodosPayload> {
        todos::change_many(ctx, input, todos::Change::Resolve).await
    }

    async fn todo_restore_many(
        &self,
        ctx: &Context<'_>,
        input: todos::TodosInput,
    ) -> Result<todos::TodosPayload> {
        todos::change_many(ctx, input, todos::Change::Restore).await
    }

    async fn todo_snooze_many(
        &self,
        ctx: &Context<'_>,
        input: todos::TodosInput,
    ) -> Result<todos::TodosPayload> {
        todos::change_many(ctx, input, todos::Change::Snooze).await
    }

    async fn todo_unsnooze_many(
        &self,
        ctx: &Context<'_>,
        input: todos::TodosInput,
    ) -> Result<todos::TodosPayload> {
        todos::change_many(ctx, input, todos::Change::Unsnooze).await
    }

    async fn ci_lint(
        &self,
        ctx: &Context<'_>,
        input: pipeline_editor::CiLintInput,
    ) -> Result<pipeline_editor::CiLintPayload> {
        pipeline_editor::lint(ctx, input).await
    }

    async fn commit_create(
        &self,
        ctx: &Context<'_>,
        input: super::pages::wizard::CommitCreateInput,
    ) -> Result<super::pages::wizard::CommitCreatePayload> {
        super::pages::wizard::commit(ctx, input).await
    }

    async fn pages_mark_onboarding_complete(
        &self,
        ctx: &Context<'_>,
        input: super::pages::wizard::PagesMarkOnboardingCompleteInput,
    ) -> Result<super::pages::wizard::PagesMarkOnboardingCompletePayload> {
        super::pages::wizard::onboarding(ctx, input).await
    }

    async fn delete_pages_deployment(
        &self,
        ctx: &Context<'_>,
        input: pages::DeletePagesDeploymentInput,
    ) -> Result<Option<pages::DeploymentPayload>> {
        pages::transition(ctx, input.id, false, input.client_mutation_id).await
    }
    async fn restore_pages_deployment(
        &self,
        ctx: &Context<'_>,
        input: pages::RestorePagesDeploymentInput,
    ) -> Result<Option<pages::DeploymentPayload>> {
        pages::transition(ctx, input.id, true, input.client_mutation_id).await
    }
    async fn set_pages_force_https(
        &self,
        ctx: &Context<'_>,
        input: pages::SetPagesForceHttpsInput,
    ) -> Result<Option<pages::PagesSettingsPayload>> {
        pages::set(
            ctx,
            input.project_path,
            None,
            Some(input.value),
            input.client_mutation_id,
        )
        .await
    }
    async fn set_pages_use_unique_domain(
        &self,
        ctx: &Context<'_>,
        input: pages::SetPagesUseUniqueDomainInput,
    ) -> Result<Option<pages::PagesSettingsPayload>> {
        pages::set(
            ctx,
            input.project_path,
            Some(input.value),
            None,
            input.client_mutation_id,
        )
        .await
    }
    async fn work_item_create(
        &self,
        ctx: &Context<'_>,
        input: work_items::create::WorkItemCreateInput,
    ) -> Result<work_items::create::WorkItemCreatePayload> {
        work_items::create::create(ctx, input).await
    }

    async fn work_item_update(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::hierarchy::WorkItemUpdateInput,
    ) -> Result<work_items::detail::hierarchy::WorkItemUpdatePayload> {
        work_items::detail::hierarchy::update(ctx, input).await
    }

    async fn update_namespace_package_settings(
        &self,
        ctx: &Context<'_>,
        input: package_settings::SettingsInput,
    ) -> Result<package_settings::SettingsPayload> {
        package_settings::update(ctx, input).await
    }

    async fn bulk_destroy_job_artifacts(
        &self,
        ctx: &Context<'_>,
        input: pipeline_needs::artifact_management::BulkDestroyJobArtifactsInput,
    ) -> Result<pipeline_needs::artifact_management::BulkDestroyJobArtifactsPayload> {
        pipeline_needs::artifact_management::bulk(ctx, input).await
    }

    async fn artifact_destroy(
        &self,
        ctx: &Context<'_>,
        input: pipeline_needs::artifact_management::ArtifactDestroyInput,
    ) -> Result<pipeline_needs::artifact_management::ArtifactDestroyPayload> {
        pipeline_needs::artifact_management::single(ctx, input).await
    }

    async fn job_artifacts_destroy(
        &self,
        ctx: &Context<'_>,
        input: pipeline_needs::artifact_management::JobArtifactsDestroyInput,
    ) -> Result<pipeline_needs::artifact_management::JobArtifactsDestroyPayload> {
        pipeline_needs::artifact_management::job_artifacts(ctx, input).await
    }

    async fn runner_cache_clear(
        &self,
        ctx: &Context<'_>,
        input: RunnerCacheClearInput,
    ) -> Result<Option<RunnerCacheClearPayload>> {
        let request = ctx.data::<ApiRequest>()?;
        super::pipeline_index::clear_runner_cache(
            &request.app,
            &request.headers,
            &input.project_id.number().to_string(),
        )
        .await
        .map_err(graphql_error)?;
        Ok(Some(RunnerCacheClearPayload {
            errors: Vec::new(),
            client_mutation_id: None,
        }))
    }

    async fn pipeline_cancel(
        &self,
        ctx: &Context<'_>,
        input: pipeline_list::PipelineCancelInput,
    ) -> Result<pipeline_list::PipelineActionPayload> {
        pipeline_list::cancel(ctx, input).await
    }

    async fn pipeline_retry(
        &self,
        ctx: &Context<'_>,
        input: pipeline_list::PipelineRetryInput,
    ) -> Result<pipeline_list::PipelineActionPayload> {
        pipeline_list::retry(ctx, input).await
    }

    async fn job_cancel(
        &self,
        ctx: &Context<'_>,
        input: job_actions::JobCancelInput,
    ) -> Result<job_actions::JobCancelPayload> {
        job_actions::cancel(ctx, input).await
    }

    async fn job_unschedule(
        &self,
        ctx: &Context<'_>,
        input: job_actions::JobUnscheduleInput,
    ) -> Result<job_actions::JobUnschedulePayload> {
        job_actions::unschedule(ctx, input).await
    }

    async fn job_play(
        &self,
        ctx: &Context<'_>,
        input: job_actions::JobPlayInput,
    ) -> Option<job_actions::JobPlayPayload> {
        mutation_payload(ctx, job_actions::play(ctx, input).await)
    }

    async fn job_retry(
        &self,
        ctx: &Context<'_>,
        input: job_actions::JobRetryInput,
    ) -> Option<job_actions::JobRetryPayload> {
        mutation_payload(ctx, job_actions::retry(ctx, input).await)
    }

    async fn personal_access_token_create(
        &self,
        ctx: &Context<'_>,
        input: personal_access_tokens::granular::PersonalAccessTokenCreateInput,
    ) -> Result<personal_access_tokens::granular::PersonalAccessTokenCreatePayload> {
        personal_access_tokens::granular::create(ctx, input).await
    }

    async fn personal_access_token_revoke(
        &self,
        ctx: &Context<'_>,
        input: personal_access_tokens::PersonalAccessTokenRevokeInput,
    ) -> Result<personal_access_tokens::PersonalAccessTokenRevokePayload> {
        personal_access_tokens::revoke(ctx, input).await
    }

    async fn personal_access_token_rotate(
        &self,
        ctx: &Context<'_>,
        input: personal_access_tokens::PersonalAccessTokenRotateInput,
    ) -> Result<personal_access_tokens::PersonalAccessTokenRotatePayload> {
        personal_access_tokens::rotate(ctx, input).await
    }

    async fn create_image_diff_note(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::notes::design::CreateImageDiffNoteInput,
    ) -> Option<work_items::detail::notes::design::CreateImageDiffNotePayload> {
        mutation_payload(
            ctx,
            work_items::detail::notes::design::create(ctx, input).await,
        )
    }

    async fn reposition_image_diff_note(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::notes::design::RepositionImageDiffNoteInput,
    ) -> Option<work_items::detail::notes::design::RepositionImageDiffNotePayload> {
        mutation_payload(
            ctx,
            work_items::detail::notes::design::reposition(ctx, input).await,
        )
    }

    async fn design_management_upload(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::designs::upload::DesignManagementUploadInput,
    ) -> Option<work_items::detail::designs::upload::DesignManagementUploadPayload> {
        mutation_payload(
            ctx,
            work_items::detail::designs::upload::save(ctx, input).await,
        )
    }

    async fn update_note(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::notes::UpdateNoteInput,
    ) -> Option<work_items::detail::notes::UpdateNotePayload> {
        mutation_payload(ctx, work_items::detail::notes::update(ctx, input).await)
    }

    async fn destroy_note(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::notes::DestroyNoteInput,
    ) -> Option<work_items::detail::notes::DestroyNotePayload> {
        mutation_payload(ctx, work_items::detail::notes::destroy(ctx, input).await)
    }

    async fn merge_request_set_subscription(
        &self,
        ctx: &Context<'_>,
        input: mr_list::MergeRequestSetSubscriptionInput,
    ) -> Option<mr_list::MergeRequestSetSubscriptionPayload> {
        mutation_payload(ctx, mr_list::set_subscription(ctx, input).await)
    }

    async fn merge_request_create_work_item_relations(
        &self,
        ctx: &Context<'_>,
        input: mr_list::item::relations::MergeRequestCreateWorkItemRelationsInput,
    ) -> Result<mr_list::item::relations::CreatePayload> {
        Box::pin(mr_list::item::relations::create(ctx, input)).await
    }

    async fn merge_request_destroy_work_item_relations(
        &self,
        ctx: &Context<'_>,
        input: mr_list::item::relations::MergeRequestDestroyWorkItemRelationsInput,
    ) -> Result<mr_list::item::relations::DestroyPayload> {
        Box::pin(mr_list::item::relations::destroy(ctx, input)).await
    }

    async fn merge_request_update(
        &self,
        ctx: &Context<'_>,
        input: time_tracking::mutations::MergeRequestUpdateInput,
    ) -> Result<time_tracking::mutations::MergeRequestUpdatePayload> {
        Box::pin(time_tracking::mutations::estimate(ctx, input)).await
    }

    async fn timelog_create(
        &self,
        ctx: &Context<'_>,
        input: time_tracking::mutations::TimelogCreateInput,
    ) -> Result<time_tracking::mutations::TimelogPayload> {
        Box::pin(time_tracking::mutations::create(ctx, input)).await
    }

    async fn timelog_delete(
        &self,
        ctx: &Context<'_>,
        input: time_tracking::mutations::TimelogDeleteInput,
    ) -> Result<time_tracking::mutations::TimelogPayload> {
        Box::pin(time_tracking::mutations::delete(ctx, input)).await
    }

    async fn merge_request_set_assignees(
        &self,
        ctx: &Context<'_>,
        input: mr_list::attributes::MergeRequestSetAssigneesInput,
    ) -> Result<mr_list::attributes::MergeRequestPayload> {
        Box::pin(mr_list::attributes::assignees(ctx, input)).await
    }

    async fn merge_request_set_labels(
        &self,
        ctx: &Context<'_>,
        input: mr_list::attributes::MergeRequestSetLabelsInput,
    ) -> Result<mr_list::attributes::MergeRequestPayload> {
        Box::pin(mr_list::attributes::labels(ctx, input)).await
    }

    async fn merge_request_set_milestone(
        &self,
        ctx: &Context<'_>,
        input: mr_list::attributes::MergeRequestSetMilestoneInput,
    ) -> Result<mr_list::attributes::MergeRequestPayload> {
        Box::pin(mr_list::attributes::milestone(ctx, input)).await
    }

    async fn merge_request_set_reviewers(
        &self,
        ctx: &Context<'_>,
        input: mr_list::reviewers::MergeRequestSetReviewersInput,
    ) -> Result<mr_list::reviewers::MergeRequestSetReviewersPayload> {
        mr_list::reviewers::set(ctx, input).await
    }

    async fn award_emoji_toggle(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::awards::AwardEmojiToggleInput,
    ) -> Option<work_items::detail::awards::AwardEmojiTogglePayload> {
        mutation_payload(ctx, work_items::detail::awards::toggle(ctx, input).await)
    }

    async fn discussion_toggle_resolve(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::notes::DiscussionToggleResolveInput,
    ) -> Result<work_items::detail::notes::DiscussionToggleResolvePayload> {
        work_items::detail::notes::resolve(ctx, input).await
    }

    async fn create_note(
        &self,
        ctx: &Context<'_>,
        input: work_items::detail::notes::CreateNoteInput,
    ) -> Option<work_items::detail::notes::CreateNotePayload> {
        mutation_payload(ctx, work_items::detail::notes::create(ctx, input).await)
    }

    async fn star_project(
        &self,
        ctx: &Context<'_>,
        input: project_overview::StarProjectInput,
    ) -> Option<project_overview::StarProjectPayload> {
        mutation_payload(ctx, project_overview::star(ctx, input).await)
    }

    async fn work_item_saved_view_create(
        &self,
        ctx: &Context<'_>,
        input: work_items::saved_views::WorkItemSavedViewCreateInput,
    ) -> Option<work_items::saved_views::WorkItemSavedViewPayload> {
        mutation_payload(ctx, work_items::saved_views::create(ctx, input).await)
    }

    async fn work_item_saved_view_update(
        &self,
        ctx: &Context<'_>,
        input: work_items::saved_views::WorkItemSavedViewUpdateInput,
    ) -> Option<work_items::saved_views::WorkItemSavedViewPayload> {
        mutation_payload(ctx, work_items::saved_views::update(ctx, input).await)
    }

    async fn work_item_saved_view_delete(
        &self,
        ctx: &Context<'_>,
        input: work_items::saved_views::WorkItemSavedViewDeleteInput,
    ) -> Option<work_items::saved_views::WorkItemSavedViewPayload> {
        mutation_payload(ctx, work_items::saved_views::delete(ctx, input).await)
    }

    async fn work_item_saved_view_subscribe(
        &self,
        ctx: &Context<'_>,
        input: work_items::saved_views::WorkItemSavedViewSubscribeInput,
    ) -> Option<work_items::saved_views::WorkItemSavedViewPayload> {
        mutation_payload(ctx, work_items::saved_views::subscribe(ctx, input).await)
    }

    async fn work_item_saved_view_unsubscribe(
        &self,
        ctx: &Context<'_>,
        input: work_items::saved_views::WorkItemSavedViewUnsubscribeInput,
    ) -> Option<work_items::saved_views::WorkItemSavedViewPayload> {
        mutation_payload(ctx, work_items::saved_views::unsubscribe(ctx, input).await)
    }

    async fn work_item_user_preference_update(
        &self,
        ctx: &Context<'_>,
        input: work_items::preferences::WorkItemUserPreferenceUpdateInput,
    ) -> Result<work_items::preferences::WorkItemUserPreferenceUpdatePayload> {
        work_items::preferences::update_project(ctx, input).await
    }

    async fn user_preferences_update(
        &self,
        ctx: &Context<'_>,
        input: work_items::preferences::UserPreferencesUpdateInput,
    ) -> Result<work_items::preferences::UserPreferencesUpdatePayload> {
        work_items::preferences::update_user(ctx, input).await
    }

    async fn user_callout_delete(
        &self,
        ctx: &Context<'_>,
        input: UserCalloutDeleteInput,
    ) -> Result<UserCalloutDeletePayload> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() {
            return Err(Error::new(DENIED));
        }
        let feature = UserCalloutFeatureNameEnum::from_feature(&input.feature_name)
            .ok_or_else(|| Error::new("Invalid callout feature name"))?;
        let dismissed_at = sqlx::query_scalar(
            "DELETE FROM user_callout_dismissals WHERE username=$1 AND feature_name=$2 RETURNING dismissed_at",
        )
        .bind(&request.actor)
        .bind(input.feature_name)
        .fetch_optional(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(UserCalloutDeletePayload {
            user_callout: dismissed_at.map(|timestamp| UserCallout {
                feature_name: Some(feature),
                dismissed_at: Some(Time::millis(timestamp)),
            }),
            errors: Vec::new(),
            client_mutation_id: input.client_mutation_id,
        })
    }

    async fn user_callout_create(
        &self,
        ctx: &Context<'_>,
        input: UserCalloutCreateInput,
    ) -> Result<UserCalloutCreatePayload> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() {
            return Err(Error::new(DENIED));
        }
        let feature_name = UserCalloutFeatureNameEnum::from_feature(&input.feature_name)
            .ok_or_else(|| Error::new("Invalid callout feature name"))?;
        let dismissed_at = sqlx::query_scalar(
            "INSERT INTO user_callout_dismissals(username,feature_name) VALUES($1,$2)
             ON CONFLICT(username,feature_name) DO UPDATE SET dismissed_at=user_callout_dismissals.dismissed_at
             RETURNING dismissed_at",
        )
        .bind(&request.actor)
        .bind(&input.feature_name)
        .fetch_one(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(UserCalloutCreatePayload {
            user_callout: UserCallout {
                feature_name: Some(feature_name),
                dismissed_at: Some(Time::millis(dismissed_at)),
            },
            errors: Vec::new(),
            client_mutation_id: input.client_mutation_id,
        })
    }

    async fn create_snippet(
        &self,
        ctx: &Context<'_>,
        input: snippet_content::mutations::CreateSnippetInput,
    ) -> Result<snippet_content::mutations::CreateSnippetPayload> {
        snippet_content::mutations::create(ctx, input).await
    }

    async fn update_snippet(
        &self,
        ctx: &Context<'_>,
        input: snippet_content::mutations::UpdateSnippetInput,
    ) -> Result<snippet_content::mutations::UpdateSnippetPayload> {
        snippet_content::mutations::update(ctx, input).await
    }

    async fn destroy_snippet(
        &self,
        ctx: &Context<'_>,
        input: snippet_content::mutations::DestroySnippetInput,
    ) -> Result<snippet_content::mutations::DestroySnippetPayload> {
        snippet_content::mutations::destroy(ctx, input).await
    }

    async fn label_update(
        &self,
        ctx: &Context<'_>,
        input: label_update::LabelUpdateInput,
    ) -> Option<label_update::LabelUpdatePayload> {
        mutation_payload(ctx, label_update::update(ctx, input).await)
    }

    async fn release_create(
        &self,
        ctx: &Context<'_>,
        input: release_create::ReleaseCreateInput,
    ) -> Option<release_create::ReleaseCreatePayload> {
        mutation_payload(ctx, release_create::create(ctx, input).await)
    }

    async fn release_asset_link_create(
        &self,
        ctx: &Context<'_>,
        input: release_create::ReleaseAssetLinkCreateInput,
    ) -> Option<release_create::ReleaseAssetLinkCreatePayload> {
        mutation_payload(ctx, release_create::create_link(ctx, input).await)
    }

    async fn release_asset_link_update(
        &self,
        ctx: &Context<'_>,
        input: release_create::ReleaseAssetLinkUpdateInput,
    ) -> Option<release_create::ReleaseAssetLinkUpdatePayload> {
        mutation_payload(ctx, release_create::update_link(ctx, input).await)
    }

    async fn release_asset_link_delete(
        &self,
        ctx: &Context<'_>,
        input: release_create::ReleaseAssetLinkDeleteInput,
    ) -> Option<release_create::ReleaseAssetLinkDeletePayload> {
        mutation_payload(ctx, release_create::delete_link(ctx, input).await)
    }

    async fn release_delete(
        &self,
        ctx: &Context<'_>,
        input: release_update::ReleaseDeleteInput,
    ) -> Option<release_update::ReleaseDeletePayload> {
        mutation_payload(ctx, release_update::delete(ctx, input).await)
    }

    async fn release_update(
        &self,
        ctx: &Context<'_>,
        input: release_update::ReleaseUpdateInput,
    ) -> Option<release_update::ReleaseUpdatePayload> {
        mutation_payload(ctx, release_update::update(ctx, input).await)
    }

    async fn create_issue(
        &self,
        ctx: &Context<'_>,
        input: CreateIssueInput,
    ) -> Option<CreateIssuePayload> {
        mutation_payload(ctx, create_issue(ctx, input).await)
    }

    async fn board_list_create(
        &self,
        ctx: &Context<'_>,
        input: boards::actions::BoardListCreateInput,
    ) -> Result<boards::actions::BoardListPayload> {
        boards::actions::create_list(ctx, input).await
    }

    async fn update_board_list(
        &self,
        ctx: &Context<'_>,
        input: boards::actions::UpdateBoardListInput,
    ) -> Result<boards::actions::BoardListPayload> {
        boards::actions::update_list(ctx, input).await
    }

    async fn destroy_board_list(
        &self,
        ctx: &Context<'_>,
        input: boards::actions::DestroyBoardListInput,
    ) -> Result<boards::actions::BoardListPayload> {
        boards::actions::destroy_list(ctx, input).await
    }

    async fn update_board(
        &self,
        ctx: &Context<'_>,
        input: boards::actions::UpdateBoardInput,
    ) -> Result<boards::actions::BoardPayload> {
        boards::actions::update_board(ctx, input).await
    }

    async fn destroy_board(
        &self,
        ctx: &Context<'_>,
        input: boards::actions::DestroyBoardInput,
    ) -> Result<boards::actions::BoardPayload> {
        boards::actions::destroy_board(ctx, input).await
    }

    async fn create_board(
        &self,
        ctx: &Context<'_>,
        input: boards::CreateBoardInput,
    ) -> Result<boards::CreateBoardPayload> {
        boards::create(ctx, input).await
    }

    async fn issue_move_list(
        &self,
        ctx: &Context<'_>,
        input: boards::MoveInput,
    ) -> Result<boards::MovePayload> {
        boards::move_card(ctx, input).await
    }

    async fn pipeline_create(
        &self,
        ctx: &Context<'_>,
        input: pipeline_launch::PipelineCreateInput,
    ) -> Option<pipeline_launch::PipelineCreatePayload> {
        mutation_payload(ctx, pipeline_launch::create(ctx, input).await)
    }

    async fn environment_create(
        &self,
        ctx: &Context<'_>,
        input: environment_changes::EnvironmentCreateInput,
    ) -> Result<environment_changes::EnvironmentCreatePayload> {
        environment_changes::create(ctx, input).await
    }

    async fn environment_update(
        &self,
        ctx: &Context<'_>,
        input: environment_changes::EnvironmentUpdateInput,
    ) -> Result<environment_changes::EnvironmentUpdatePayload> {
        environment_changes::update(ctx, input).await
    }

    async fn environment_stop(
        &self,
        ctx: &Context<'_>,
        input: EnvironmentStopInput,
    ) -> Option<EnvironmentStopPayload> {
        mutation_payload(ctx, stop_environment(ctx, input).await)
    }

    async fn pipeline_schedule_play(
        &self,
        ctx: &Context<'_>,
        input: PipelineSchedulePlayInput,
    ) -> Option<PipelineSchedulePlayPayload> {
        mutation_payload(ctx, play_schedule(ctx, input).await)
    }

    async fn pipeline_schedule_create(
        &self,
        ctx: &Context<'_>,
        input: PipelineScheduleCreateInput,
    ) -> Option<PipelineScheduleCreatePayload> {
        mutation_payload(ctx, create_schedule(ctx, input).await)
    }

    async fn pipeline_schedule_delete(
        &self,
        ctx: &Context<'_>,
        input: PipelineScheduleDeleteInput,
    ) -> Option<PipelineScheduleDeletePayload> {
        mutation_payload(ctx, delete_schedule(ctx, input).await)
    }

    async fn pipeline_schedule_update(
        &self,
        ctx: &Context<'_>,
        input: PipelineScheduleUpdateInput,
    ) -> Option<PipelineScheduleUpdatePayload> {
        mutation_payload(ctx, update_schedule(ctx, input).await)
    }

    async fn pipeline_schedule_take_ownership(
        &self,
        ctx: &Context<'_>,
        input: PipelineScheduleTakeOwnershipInput,
    ) -> Option<PipelineScheduleTakeOwnershipPayload> {
        mutation_payload(ctx, take_schedule_ownership(ctx, input).await)
    }
}

async fn create_schedule(
    ctx: &Context<'_>,
    input: PipelineScheduleCreateInput,
) -> Result<PipelineScheduleCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let path = input.project_path.as_str();
    if request.actor.is_empty() || !path.contains('/') {
        return Err(Error::new(DENIED));
    }
    let project = super::find_from(&request.app, &request.actor, path, READABLE_PROJECTS)
        .await
        .map_err(graphql_error)?;
    if Permission::from_role(&project.role).map_err(graphql_error)? < Permission::Write {
        return Err(Error::new(DENIED));
    }

    let mut payload = PipelineScheduleCreatePayload {
        pipeline_schedule: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    };
    let mut variables = Vec::new();
    for variable in input
        .variables
        .unwrap_or_default()
        .into_iter()
        .map(pipeline_schedules::VariableChange::from)
    {
        if variable.id.is_some() {
            payload
                .errors
                .push("Variable does not belong to the schedule".to_owned());
            return Ok(payload);
        }
        if !variable.destroy {
            variables.push(variable.fields);
        }
    }
    let changes = pipeline_schedules::Changes {
        description: Some(input.description),
        reference: Some(input.reference),
        cron: Some(input.cron),
        cron_timezone: input.cron_timezone,
        active: input.active,
        inputs: input
            .inputs
            .map(|inputs| inputs.into_iter().map(Into::into).collect()),
    };
    match pipeline_schedules::create_for_project(
        &request.app,
        &request.headers,
        path,
        changes,
        variables,
    )
    .await
    {
        Ok((row, _)) => payload.pipeline_schedule = Some(row.into()),
        Err(error) => payload.errors.push(schedule_save_error(
            error,
            "The current user is not authorized to create the pipeline schedule",
        )?),
    }
    Ok(payload)
}

fn schedule_save_error(error: pipeline_schedules::SaveError, ref_denied: &str) -> Result<String> {
    use pipeline_schedules::SaveError;

    match error {
        SaveError::DuplicateVariable(key) => Ok(format!("Variables have duplicate values ({key})")),
        SaveError::ExistingVariableKey => Ok("Variables key has already been taken".to_owned()),
        SaveError::RefPermission => Ok(ref_denied.to_owned()),
        SaveError::Request(error) => match (error.0, error.1) {
            (StatusCode::FORBIDDEN, pipeline_schedules::VARIABLE_CREATION_DENIED) => {
                Ok(error.1.to_owned())
            }
            (StatusCode::BAD_REQUEST, "Cron must have five fields" | "Invalid cron schedule") => {
                Ok("Cron syntax is invalid".to_owned())
            }
            (StatusCode::BAD_REQUEST, _) => Ok(error.1.to_owned()),
            _ => Err(graphql_error(error)),
        },
    }
}

async fn update_schedule(
    ctx: &Context<'_>,
    input: PipelineScheduleUpdateInput,
) -> Result<PipelineScheduleUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let project = project_for_schedule(request, &input.id).await?;
    let changes = pipeline_schedules::Changes {
        description: input.description,
        reference: input.reference,
        cron: input.cron,
        cron_timezone: input.cron_timezone,
        active: input.active,
        inputs: input
            .inputs
            .map(|inputs| inputs.into_iter().map(Into::into).collect()),
    };
    let variables = input
        .variables
        .unwrap_or_default()
        .into_iter()
        .map(Into::into)
        .collect();
    let mut payload = PipelineScheduleUpdatePayload {
        pipeline_schedule: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    };
    match pipeline_schedules::update_for_project(
        &request.app,
        &request.headers,
        &project,
        input.id.0,
        changes,
        Some(variables),
    )
    .await
    {
        Ok((row, _)) => payload.pipeline_schedule = Some(row.into()),
        Err(error) => payload.errors.push(schedule_save_error(
            error,
            "The current user is not authorized to update the pipeline schedule",
        )?),
    }
    Ok(payload)
}

async fn play_schedule(
    ctx: &Context<'_>,
    input: PipelineSchedulePlayInput,
) -> Result<PipelineSchedulePlayPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let project = project_for_schedule(request, &input.id).await?;
    let result =
        pipeline_schedules::play_for_project(&request.app, &request.headers, &project, input.id.0)
            .await;
    let (pipeline_schedule, errors) = match result {
        Ok(row) => (Some(row.into()), Vec::new()),
        Err(error) if error.0 == StatusCode::TOO_MANY_REQUESTS => (
            None,
            vec![
                "You cannot play this scheduled pipeline at the moment. Please wait a minute."
                    .into(),
            ],
        ),
        Err(error)
            if matches!(
                error.0,
                StatusCode::BAD_REQUEST | StatusCode::UNPROCESSABLE_ENTITY | StatusCode::CONFLICT
            ) =>
        {
            (
                None,
                vec!["Unable to schedule a pipeline to run immediately.".into()],
            )
        }
        Err(error) => return Err(graphql_error(error)),
    };
    Ok(PipelineSchedulePlayPayload {
        pipeline_schedule,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

async fn project_for_schedule(request: &ApiRequest, id: &ScheduleId) -> Result<String> {
    if request.actor.is_empty() {
        return Err(Error::new(DENIED));
    }
    let project: i64 = sqlx::query_scalar(
        "SELECT p.api_id FROM ci_pipeline_schedules s JOIN forge_projects p ON p.id=s.project_id WHERE s.id=$1",
    )
    .bind(id.0)
    .fetch_optional(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?
    .ok_or_else(|| Error::new(DENIED))?;
    Ok(project.to_string())
}

async fn delete_schedule(
    ctx: &Context<'_>,
    input: PipelineScheduleDeleteInput,
) -> Result<PipelineScheduleDeletePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let project = project_for_schedule(request, &input.id).await?;
    pipeline_schedules::remove_for_project(&request.app, &request.headers, &project, input.id.0)
        .await
        .map_err(graphql_error)?;
    Ok(PipelineScheduleDeletePayload {
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}

async fn take_schedule_ownership(
    ctx: &Context<'_>,
    input: PipelineScheduleTakeOwnershipInput,
) -> Result<PipelineScheduleTakeOwnershipPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let project = project_for_schedule(request, &input.id).await?;
    let (_, schedule, _) = pipeline_schedules::take_ownership_for_project(
        &request.app,
        &request.headers,
        &project,
        input.id.0,
    )
    .await
    .map_err(graphql_error)?;
    Ok(PipelineScheduleTakeOwnershipPayload {
        pipeline_schedule: Some(schedule.into()),
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}

async fn stop_environment(
    ctx: &Context<'_>,
    input: EnvironmentStopInput,
) -> Result<EnvironmentStopPayload> {
    let request = ctx.data::<ApiRequest>()?;
    if request.actor.is_empty() {
        return Err(Error::new(DENIED));
    }
    let number = input.id.0;
    let project: i64 = sqlx::query_scalar(
        "SELECT p.api_id FROM ci_environments e JOIN forge_projects p ON p.id=e.project_id WHERE e.id=$1",
    )
    .bind(number)
    .fetch_optional(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?
    .ok_or_else(|| Error::new(DENIED))?;
    let authorized = environments::authorized(
        &request.app,
        &request.headers,
        &project.to_string(),
        Permission::Write,
    )
    .await
    .map_err(graphql_error)?;
    let result = environments::stop_for_project(
        &request.app,
        &request.headers,
        &authorized,
        number,
        input.force.unwrap_or_default(),
    )
    .await;
    match result {
        Ok(result) => Ok(EnvironmentStopPayload {
            environment: Some(EnvironmentObject::new(
                &authorized.project,
                result.environment,
            )),
            errors: result.error.into_iter().map(str::to_owned).collect(),
            client_mutation_id: input.client_mutation_id,
        }),
        Err(error) if matches!(error.0, StatusCode::BAD_REQUEST | StatusCode::CONFLICT) => {
            Ok(EnvironmentStopPayload {
                environment: None,
                errors: vec![error.1.to_owned()],
                client_mutation_id: input.client_mutation_id,
            })
        }
        Err(error) => Err(graphql_error(error)),
    }
}
