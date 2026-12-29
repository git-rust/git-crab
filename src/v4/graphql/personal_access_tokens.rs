pub(super) mod granular;

use super::{
    ApiRequest, DENIED, ScheduleOwner, Time, UserCallout, UserCalloutConnection,
    UserCalloutFeatureNameEnum, graphql_error,
    mr_list::todos::TodoState,
    pipeline_header, projects,
    todo_dashboard::{
        self, Filters as TodoFilters, TodoActionEnum, TodoConnection, TodoSort, TodoTargetEnum,
    },
    work_items,
};
use crate::{
    access::internal,
    v4::admin_accounts::{self, ProfileTokenColumn, ProfileTokenKey},
};
use async_graphql::{
    ComplexObject, Context, Enum, Error, ID, InputObject, InputValueError, InputValueResult,
    Result, Scalar, ScalarType, ServerError, SimpleObject, Union, Value,
    connection::{self, Connection, CursorType, Edge, OpaqueCursor},
};
use chrono::{DateTime, NaiveDate, SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value as JsonValue;

const USER_PREFIX: &str = "gid://gitlab/User/";
const CURSOR_TIME_FORMAT: &str = "%Y-%m-%d %H:%M:%S%.9f %z";

pub(super) struct UserId(pub(super) i64);

#[Scalar(name = "UserID")]
impl ScalarType for UserId {
    fn parse(value: Value) -> InputValueResult<Self> {
        if let Value::String(value) = &value {
            if let Some(id) = value
                .strip_prefix(USER_PREFIX)
                .and_then(|id| id.parse().ok())
                .filter(|&id| id > 0)
            {
                return Ok(Self(id));
            }
            return Err(InputValueError::custom("Invalid user global ID"));
        }
        Err(InputValueError::expected_type(value))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{USER_PREFIX}{}", self.0))
    }
}

pub(super) struct Date(pub(super) NaiveDate);

#[Scalar(name = "Date")]
impl ScalarType for Date {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value.parse().map(Self).map_err(InputValueError::custom)
    }

    fn to_value(&self) -> Value {
        Value::String(self.0.to_string())
    }
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
enum AccessTokenState {
    Active,
    Inactive,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
enum AccessTokenSort {
    CreatedAsc,
    CreatedDesc,
    ExpiresAsc,
    ExpiresDesc,
    LastUsedAsc,
    LastUsedDesc,
    NameAsc,
    NameDesc,
}

#[derive(SimpleObject)]
struct TokenCount {
    count: i64,
}

type PersonalAccessTokenConnection = Connection<TokenCursor, PersonalAccessToken, TokenCount>;

struct TokenCursor(ProfileTokenKey, i64);

#[derive(Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
enum CursorKey {
    Created { created_at: String, id: String },
    Expiry { expires_at: NaiveDate, id: String },
    LastUsed { last_used_at: JsonValue, id: String },
    Name { name: String, id: String },
}

impl CursorType for TokenCursor {
    type Error = &'static str;

    fn decode_cursor(value: &str) -> std::result::Result<Self, Self::Error> {
        let wire = OpaqueCursor::<CursorKey>::decode_cursor(value)
            .map_err(|_| "Please provide a valid cursor")?;
        let parse_time = |value: &str| {
            DateTime::parse_from_str(value, CURSOR_TIME_FORMAT)
                .map(|time| time.with_timezone(&Utc))
                .map_err(|_| "Please provide a valid cursor")
        };
        let (key, id) = match wire.0 {
            CursorKey::Created { created_at, id } => {
                (ProfileTokenKey::CreatedAt(parse_time(&created_at)?), id)
            }
            CursorKey::Expiry { expires_at, id } => (ProfileTokenKey::ExpiresAt(expires_at), id),
            CursorKey::LastUsed { last_used_at, id } => {
                let time = match last_used_at {
                    JsonValue::Null => None,
                    JsonValue::String(value) => Some(parse_time(&value)?),
                    _ => return Err("Please provide a valid cursor"),
                };
                (ProfileTokenKey::LastUsedAt(time), id)
            }
            CursorKey::Name { name, id } => (ProfileTokenKey::Name(name), id),
        };
        let id = id
            .parse()
            .ok()
            .filter(|&id| id > 0)
            .ok_or("Please provide a valid cursor")?;
        Ok(Self(key, id))
    }

    fn encode_cursor(&self) -> String {
        let id = self.1.to_string();
        let cursor = match &self.0 {
            ProfileTokenKey::CreatedAt(time) => CursorKey::Created {
                created_at: time.format(CURSOR_TIME_FORMAT).to_string(),
                id,
            },
            ProfileTokenKey::ExpiresAt(expires_at) => CursorKey::Expiry {
                expires_at: *expires_at,
                id,
            },
            ProfileTokenKey::LastUsedAt(time) => CursorKey::LastUsed {
                last_used_at: time
                    .map(|time| time.format(CURSOR_TIME_FORMAT).to_string())
                    .into(),
                id,
            },
            ProfileTokenKey::Name(name) => CursorKey::Name {
                name: name.clone(),
                id,
            },
        };
        OpaqueCursor(cursor).encode_cursor()
    }
}

#[derive(Union)]
enum PersonalAccessTokenScope {
    Legacy(AccessTokenLegacyScope),
    Granular(granular::AccessTokenGranularScope),
}

#[derive(SimpleObject)]
struct AccessTokenLegacyScope {
    value: String,
}

#[derive(SimpleObject)]
struct PersonalAccessToken {
    id: ID,
    name: String,
    description: Option<String>,
    expires_at: Option<Date>,
    created_at: Time,
    last_used_at: Option<Time>,
    last_used_ips: Vec<String>,
    revoked: bool,
    active: bool,
    granular: bool,
    sudo: bool,
    scopes: Vec<PersonalAccessTokenScope>,
}

impl From<admin_accounts::Token> for PersonalAccessToken {
    fn from(token: admin_accounts::Token) -> Self {
        Self {
            id: ID(format!("gid://gitlab/PersonalAccessToken/{}", token.id)),
            name: token.name,
            description: token.description,
            expires_at: Some(Date(token.expires_at)),
            created_at: Time(token.created_at, SecondsFormat::Secs),
            last_used_at: token
                .last_used_at
                .map(|time| Time(time, SecondsFormat::Secs)),
            last_used_ips: token.last_used_ips,
            revoked: token.revoked,
            active: token.active,
            granular: token.granular_scopes.is_some(),
            sudo: false,
            scopes: match token.granular_scopes {
                Some(grants) => grants
                    .0
                    .into_iter()
                    .map(|grant| {
                        PersonalAccessTokenScope::Granular(granular::AccessTokenGranularScope(
                            grant,
                        ))
                    })
                    .collect(),
                None => token
                    .scopes
                    .into_iter()
                    .map(|value| PersonalAccessTokenScope::Legacy(AccessTokenLegacyScope { value }))
                    .collect(),
            },
        }
    }
}

pub(super) async fn user(
    ctx: &Context<'_>,
    id: Option<UserId>,
    username: Option<String>,
) -> Result<Option<ScheduleOwner>> {
    let request = ctx.data::<ApiRequest>()?;
    let error = if id.is_some() == username.is_some() {
        Some("One and only one of [id, username] arguments is required.")
    } else if request.actor.is_empty() {
        Some(DENIED)
    } else {
        None
    };
    if let Some(message) = error {
        ctx.add_error(ctx.set_error_path(ServerError::new(message, Some(ctx.item.pos))));
        return Ok(None);
    }
    let account: Option<(i64, String, String)> = sqlx::query_as(
        "SELECT api_id, username, coalesce(display_name, username)
         FROM accounts
         WHERE ($1::bigint IS NULL OR api_id=$1) AND ($2::text IS NULL OR username=lower($2))",
    )
    .bind(id.map(|id| id.0))
    .bind(username)
    .fetch_optional(&request.app.db)
    .await
    .map_err(|error| graphql_error(internal(error)))?;
    Ok(account.map(|(id, username, name)| {
        let mut user = ScheduleOwner::new(id, username);
        user.name = name;
        user
    }))
}

#[derive(SimpleObject)]
struct ProfileGroupNodes {
    nodes: Vec<super::boards::GroupObject>,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
enum GroupPermissionScope {
    CreateProjects,
}

#[derive(SimpleObject)]
struct EmailConnection {
    nodes: Vec<Email>,
}

#[derive(SimpleObject)]
struct Email {
    id: ID,
    email: String,
}

#[ComplexObject]
impl ScheduleOwner {
    async fn emails(&self, ctx: &Context<'_>) -> Result<EmailConnection> {
        let actor = &ctx.data::<ApiRequest>()?.actor;
        let nodes = self
            .email
            .as_ref()
            .filter(|_| !actor.is_empty() && actor == &self.username)
            .map(|email| Email {
                id: self.id.clone(),
                email: email.clone(),
            })
            .into_iter()
            .collect();
        Ok(EmailConnection { nodes })
    }

    async fn user_permissions(&self, ctx: &Context<'_>) -> Result<UserPermissions> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(UserPermissions {
            create_snippet: !request.actor.is_empty() && request.actor == self.username,
        })
    }

    #[graphql(complexity = "10 + 10 * child_complexity")]
    async fn recently_viewed_issues(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Vec<super::work_items::detail::WorkItem>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() || request.actor != self.username {
            return Ok(Vec::new());
        }
        let ids: Vec<i64> = sqlx::query_scalar(
            "SELECT i.id FROM recently_viewed_items r
             JOIN LATERAL forge_readable_issues($1,r.project_id) i ON i.iid=r.target_number
             WHERE r.username=$1 AND r.kind='issue' AND forge_issues_available(r.project_id,$1)
             ORDER BY r.viewed_at DESC,i.id LIMIT 10",
        )
        .bind(&request.actor)
        .fetch_all(&request.app.db)
        .await
        .map_err(crate::access::internal)
        .map_err(super::graphql_error)?;
        let mut items = Vec::new();
        for id in ids {
            if let Some(item) = Box::pin(super::work_items::detail::read_global(ctx, id)).await? {
                items.push(item);
            }
        }
        Ok(items)
    }

    async fn recently_viewed_items(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Vec<super::home::RecentlyViewedItem>> {
        super::home::recent(ctx, &self.username).await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "50 + child_complexity")]
    async fn authored_merge_requests(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        sort: Option<super::mr_list::Sort>,
        state: Option<super::blob_merge_requests::State>,
        review_state: Option<super::mr_list::MergeRequestReviewState>,
        review_states: Option<Vec<super::mr_list::MergeRequestReviewState>>,
        merged_after: Option<Time>,
        not: Option<super::mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<super::mr_list::UnionedMergeRequestFilterInput>,
        reviewer_wildcard_id: Option<super::mr_list::ReviewerWildcard>,
        ignored_reviewer_username: Option<String>,
        draft: Option<bool>,
        include_assigned: Option<bool>,
    ) -> Result<super::mr_list::MergeRequestConnection> {
        use super::dashboard_merge_requests::{Filters, Scope};
        Filters {
            sort,
            state,
            review_state,
            review_states,
            merged_after,
            not,
            or,
            reviewer_wildcard_id,
            ignored_reviewer_username,
            draft,
            ..Default::default()
        }
        .list(
            ctx,
            Some(&self.username),
            Scope::Authored(include_assigned.unwrap_or_default()),
            super::mr_list::Pagination {
                first,
                after,
                before: None,
                last: None,
            },
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "50 + child_complexity")]
    async fn review_requested_merge_requests(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        sort: Option<super::mr_list::Sort>,
        state: Option<super::blob_merge_requests::State>,
        review_state: Option<super::mr_list::MergeRequestReviewState>,
        review_states: Option<Vec<super::mr_list::MergeRequestReviewState>>,
        merged_after: Option<Time>,
        not: Option<super::mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<super::mr_list::UnionedMergeRequestFilterInput>,
    ) -> Result<super::mr_list::MergeRequestConnection> {
        use super::dashboard_merge_requests::{Filters, Scope};
        Filters {
            sort,
            state,
            review_state,
            review_states,
            merged_after,
            not,
            or,
            ..Default::default()
        }
        .list(
            ctx,
            Some(&self.username),
            Scope::Requested,
            super::mr_list::Pagination {
                first,
                after,
                before: None,
                last: None,
            },
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "50 + child_complexity")]
    async fn assigned_merge_requests(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        sort: Option<super::mr_list::Sort>,
        state: Option<super::blob_merge_requests::State>,
        review_state: Option<super::mr_list::MergeRequestReviewState>,
        review_states: Option<Vec<super::mr_list::MergeRequestReviewState>>,
        merged_after: Option<Time>,
        draft: Option<bool>,
        reviewer_wildcard_id: Option<super::mr_list::ReviewerWildcard>,
        ignored_reviewer_username: Option<String>,
        not: Option<super::mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<super::mr_list::UnionedMergeRequestFilterInput>,
    ) -> Result<super::mr_list::MergeRequestConnection> {
        use super::dashboard_merge_requests::{Filters, Scope};
        Filters {
            sort,
            state,
            review_state,
            review_states,
            merged_after,
            draft,
            reviewer_wildcard_id,
            ignored_reviewer_username,
            not,
            or,
            ..Default::default()
        }
        .list(
            ctx,
            Some(&self.username),
            Scope::Assigned,
            super::mr_list::Pagination {
                first,
                after,
                before: None,
                last: None,
            },
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "50 + child_complexity")]
    async fn assignee_or_reviewer_merge_requests(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        sort: Option<super::mr_list::Sort>,
        state: Option<super::blob_merge_requests::State>,
        review_state: Option<super::mr_list::MergeRequestReviewState>,
        review_states: Option<Vec<super::mr_list::MergeRequestReviewState>>,
        merged_after: Option<Time>,
        draft: Option<bool>,
        reviewer_wildcard_id: Option<super::mr_list::ReviewerWildcard>,
        ignored_reviewer_username: Option<String>,
        not: Option<super::mr_list::MergeRequestsResolverNegatedParams>,
        or: Option<super::mr_list::UnionedMergeRequestFilterInput>,
    ) -> Result<super::mr_list::MergeRequestConnection> {
        use super::dashboard_merge_requests::{Filters, Scope};
        Filters {
            sort,
            state,
            review_state,
            review_states,
            merged_after,
            draft,
            reviewer_wildcard_id,
            ignored_reviewer_username,
            not,
            or,
            ..Default::default()
        }
        .list(
            ctx,
            Some(&self.username),
            Scope::AssigneeOrReviewer,
            super::mr_list::Pagination {
                first,
                after,
                before: None,
                last: None,
            },
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    async fn contributed_projects(
        &self,
        ctx: &Context<'_>,
        active: Option<bool>,
        search: Option<String>,
        sort: Option<projects::ProjectSort>,
        min_access_level: Option<projects::AccessLevelEnum>,
        programming_language_name: Option<String>,
        #[graphql(default_with = "Some(false)")] include_personal: Option<bool>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<projects::ProjectConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() || request.actor != self.username {
            return Ok(None);
        }
        projects::Query {
            active,
            search,
            min_access_level,
            programming_language_name,
            sort: sort.map(projects::ProjectSort::list_order).transpose()?,
            scope: Some(projects::UserScope::Contributed {
                include_personal: include_personal.unwrap_or(false),
            }),
            ..Default::default()
        }
        .load(ctx, after, before, first, last)
        .await
        .map(Some)
    }

    #[allow(clippy::too_many_arguments)]
    async fn starred_projects(
        &self,
        ctx: &Context<'_>,
        active: Option<bool>,
        search: Option<String>,
        #[graphql(default_with = "Some(projects::ProjectSort::NameAsc)")] sort: Option<
            projects::ProjectSort,
        >,
        min_access_level: Option<projects::AccessLevelEnum>,
        programming_language_name: Option<String>,

        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<projects::ProjectConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() || request.actor != self.username {
            return Ok(None);
        }
        // async-graphql applies the field default only when the argument is absent.
        // An omitted nullable variable resolves to null, so check its declaration
        // before falling back. An explicit null must keep the normal list order.
        let sort = sort.or_else(|| {
            let argument = ctx.item.node.get_argument("sort")?;
            let variable = argument.node.clone().into_const_with(Err).err()?;
            let env = &ctx.query_env;
            let omitted =
                !env.variables.contains_key(&variable)
                    && env.operation.node.variable_definitions.iter().any(|def| {
                        def.node.name.node == variable && def.node.default_value.is_none()
                    });
            omitted.then_some(projects::ProjectSort::NameAsc)
        });
        projects::Query {
            active,
            search,
            min_access_level,
            programming_language_name,
            sort: sort.map(projects::ProjectSort::list_order).transpose()?,
            scope: Some(projects::UserScope::Starred),
            ..Default::default()
        }
        .load(ctx, after, before, first, last)
        .await
        .map(Some)
    }

    async fn user_preferences(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<work_items::preferences::UserPreferences>> {
        work_items::preferences::user_preferences(ctx, &self.username).await
    }

    async fn work_item_preferences(
        &self,
        ctx: &Context<'_>,
        namespace_path: ID,
        work_item_type_id: Option<work_items::WorkItemsTypeId>,
    ) -> Result<Option<work_items::preferences::WorkItemTypesUserPreference>> {
        work_items::preferences::project_preferences(
            ctx,
            &self.username,
            namespace_path,
            work_item_type_id,
        )
        .await
    }

    pub(super) async fn web_url(&self, ctx: &Context<'_>) -> Result<String> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(format!("{}{}", request.app.origin, self.username))
    }

    pub(super) async fn status(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<pipeline_header::UserStatus>> {
        if let Some(status) = &self.status_cache {
            return Ok(Some(status.clone()));
        }
        let request = ctx.data::<ApiRequest>()?;
        type StatusRow = (String, Option<String>, String, Option<DateTime<Utc>>);
        let row: Option<StatusRow> = sqlx::query_as(
            "SELECT emoji,message,availability::text,clear_status_at FROM user_statuses WHERE username=$1
             AND (clear_status_at IS NULL OR clear_status_at>now())",
        )
        .bind(&self.username)
        .fetch_optional(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(row.map(|(emoji, message, availability, expires)| {
            let mut status =
                pipeline_header::UserStatus::from_storage(emoji, message, &availability);
            status.clear_status_at = expires.map(Time::millis);
            status
        }))
    }

    async fn gitpod_enabled(&self) -> Option<bool> {
        Some(false)
    }

    async fn preferences_gitpod_path(&self) -> Option<String> {
        None
    }

    async fn profile_enable_gitpod_path(&self) -> Option<String> {
        None
    }

    async fn callouts(&self, ctx: &Context<'_>) -> Result<Option<UserCalloutConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() || request.actor != self.username {
            return Ok(None);
        }
        let rows: Vec<(String, DateTime<Utc>)> = sqlx::query_as(
            "SELECT feature_name,dismissed_at FROM user_callout_dismissals WHERE username=$1 ORDER BY feature_name",
        )
        .bind(&self.username)
        .fetch_all(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        let nodes = rows
            .into_iter()
            .map(|(name, dismissed)| UserCallout {
                feature_name: UserCalloutFeatureNameEnum::from_feature(&name),
                dismissed_at: Some(Time::millis(dismissed)),
            })
            .collect();
        Ok(Some(UserCalloutConnection { nodes }))
    }

    async fn namespace(&self, ctx: &Context<'_>) -> Result<Option<super::sidebar::Namespace>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() || request.actor != self.username {
            return Ok(None);
        }
        super::sidebar::project(ctx, &self.username).await
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "10 + child_complexity")]
    async fn todos(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
        state: Option<Vec<TodoState>>,
        is_snoozed: Option<bool>,
        project_id: Option<Vec<ID>>,
        group_id: Option<Vec<ID>>,
        author_id: Option<Vec<ID>>,
        action: Option<Vec<TodoActionEnum>>,
        #[graphql(name = "type")] kind: Option<Vec<TodoTargetEnum>>,
        sort: Option<TodoSort>,
    ) -> Result<Option<TodoConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor.is_empty() || request.actor != self.username {
            return Ok(None);
        }
        let filters = TodoFilters {
            state,
            is_snoozed,
            project_id,
            group_id,
            author_id,
            action,
            kind,
            sort,
        };
        todo_dashboard::list(ctx, filters, first, last, before, after)
            .await
            .map(Some)
    }

    async fn groups(
        &self,
        ctx: &Context<'_>,
        permission_scope: Option<GroupPermissionScope>,
        search: Option<String>,
    ) -> Result<Option<ProfileGroupNodes>> {
        let request = ctx.data::<ApiRequest>()?;
        if request.actor != self.username {
            return Ok(None);
        }
        let mut groups =
            crate::v4::groups::profile_group_nodes(&request.app.db, &request.actor, search)
                .await
                .map_err(graphql_error)?;
        if let Some(GroupPermissionScope::CreateProjects) = permission_scope {
            let ids = groups.iter().map(|g| g.id).collect::<Vec<_>>();
            let mut conn = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            let allowed = crate::projects::creation_permissions(&mut conn, &request.actor, &ids)
                .await
                .map_err(graphql_error)?;
            groups.retain(|g| allowed.get(&g.id) == Some(&true));
        }
        Ok(Some(ProfileGroupNodes {
            nodes: groups.into_iter().map(super::boards::GroupObject).collect(),
        }))
    }

    #[allow(clippy::too_many_arguments)]
    #[graphql(complexity = "10 + child_complexity")]
    async fn personal_access_tokens(
        &self,
        ctx: &Context<'_>,
        state: Option<AccessTokenState>,
        revoked: Option<bool>,
        id: Option<PersonalAccessTokenId>,
        expires_before: Option<Date>,
        expires_after: Option<Date>,
        created_before: Option<Time>,
        created_after: Option<Time>,
        last_used_before: Option<Time>,
        last_used_after: Option<Time>,
        search: Option<String>,
        sort: Option<AccessTokenSort>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<Option<PersonalAccessTokenConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        let look = ctx.look_ahead();
        let selects_page = ["nodes", "edges", "pageInfo"]
            .into_iter()
            .any(|field| look.field(field).exists());
        let (column, descending) = match sort.unwrap_or(AccessTokenSort::ExpiresAsc) {
            AccessTokenSort::CreatedAsc => (ProfileTokenColumn::CreatedAt, false),
            AccessTokenSort::CreatedDesc => (ProfileTokenColumn::CreatedAt, true),
            AccessTokenSort::ExpiresAsc => (ProfileTokenColumn::ExpiresAt, false),
            AccessTokenSort::ExpiresDesc => (ProfileTokenColumn::ExpiresAt, true),
            AccessTokenSort::LastUsedAsc => (ProfileTokenColumn::LastUsedAt, false),
            AccessTokenSort::LastUsedDesc => (ProfileTokenColumn::LastUsedAt, true),
            AccessTokenSort::NameAsc => (ProfileTokenColumn::Name, false),
            AccessTokenSort::NameDesc => (ProfileTokenColumn::Name, true),
        };
        let mut filter =
            admin_accounts::Filter::profile(search, revoked, expires_before.map(|date| date.0));
        filter.token_id = id.map(|id| id.0);
        filter.expires_after = expires_after.map(|date| date.0);
        filter.created_before = created_before.map(|time| time.0);
        filter.created_after = created_after.map(|time| time.0);
        filter.last_used_before = last_used_before.map(|time| time.0);
        filter.last_used_after = last_used_after.map(|time| time.0);

        let present = |cursor: Option<String>| cursor.filter(|value| !value.is_empty());
        connection::query_with(
            present(after),
            present(before),
            first.map(|size| size.max(0)),
            last.map(|size| size.max(0)),
            |after: Option<TokenCursor>, before: Option<TokenCursor>, first, last| async move {
                if selects_page && first.is_some() && last.is_some() {
                    return Err(Error::new(
                        "Can only provide either `first` or `last`, not both",
                    ));
                }
                if selects_page
                    && [&after, &before]
                        .into_iter()
                        .flatten()
                        .any(|cursor| cursor.0.column() != column)
                {
                    return Err(Error::new("Please provide a valid cursor"));
                }
                let limit = first.or(last).unwrap_or(100).min(100);
                let backwards = last.is_some();
                let has_after = after.is_some();
                let has_before = before.is_some();
                let page = selects_page.then(|| admin_accounts::ProfileTokenPage {
                    after: after.map(|cursor| (cursor.0, cursor.1)),
                    before: before.map(|cursor| (cursor.0, cursor.1)),
                    column,
                    descending,
                    backwards,
                    limit,
                });
                let Some((count, mut rows)) = filter
                    .profile_tokens(
                        &request.app,
                        &self.username,
                        &request.actor,
                        state.map(|state| state == AccessTokenState::Active),
                        page,
                    )
                    .await
                    .map_err(graphql_error)?
                else {
                    return Ok(None);
                };
                let extra = rows.len() > limit;
                rows.truncate(limit);
                if backwards {
                    rows.reverse();
                }

                let mut result = Connection::with_additional_fields(
                    has_after || (backwards && extra),
                    has_before || (first.is_some() && extra),
                    TokenCount { count },
                );
                result.edges.extend(rows.into_iter().map(|row| {
                    let key = match column {
                        ProfileTokenColumn::CreatedAt => ProfileTokenKey::CreatedAt(row.created_at),
                        ProfileTokenColumn::ExpiresAt => ProfileTokenKey::ExpiresAt(row.expires_at),
                        ProfileTokenColumn::LastUsedAt => {
                            ProfileTokenKey::LastUsedAt(row.last_used_at)
                        }
                        ProfileTokenColumn::Name => ProfileTokenKey::Name(row.name.clone()),
                    };
                    let cursor = TokenCursor(key, row.id);
                    Edge::new(cursor, row.into())
                }));
                Ok(Some(result))
            },
        )
        .await
    }
}

const TOKEN_PREFIX: &str = "gid://gitlab/PersonalAccessToken/";

struct PersonalAccessTokenId(i64);

#[Scalar(name = "PersonalAccessTokenID")]
impl ScalarType for PersonalAccessTokenId {
    fn parse(value: Value) -> InputValueResult<Self> {
        match &value {
            Value::String(value) => value
                .strip_prefix(TOKEN_PREFIX)
                .and_then(|id| id.parse().ok())
                .filter(|id| *id > 0)
                .map(Self)
                .ok_or_else(|| InputValueError::custom("Invalid personal access token global ID")),
            _ => Err(InputValueError::expected_type(value)),
        }
    }

    fn to_value(&self) -> Value {
        Value::String(format!("{TOKEN_PREFIX}{}", self.0))
    }
}

struct IsoDate(NaiveDate);

#[Scalar(name = "ISO8601Date")]
impl ScalarType for IsoDate {
    fn parse(value: Value) -> InputValueResult<Self> {
        Date::parse(value)
            .map(|date| Self(date.0))
            .map_err(InputValueError::propagate)
    }

    fn to_value(&self) -> Value {
        Date(self.0).to_value()
    }
}

#[derive(InputObject)]
pub(super) struct PersonalAccessTokenRevokeInput {
    id: PersonalAccessTokenId,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(super) struct PersonalAccessTokenRotateInput {
    id: PersonalAccessTokenId,
    expires_at: Option<IsoDate>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct PersonalAccessTokenRevokePayload {
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct PersonalAccessTokenRotatePayload {
    token: Option<String>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn revoke(
    ctx: &Context<'_>,
    input: PersonalAccessTokenRevokeInput,
) -> Result<PersonalAccessTokenRevokePayload> {
    let request = ctx.data::<ApiRequest>()?;
    admin_accounts::change_browser_token(&request.app, &request.headers, input.id.0, false, None)
        .await
        .map_err(graphql_error)?;
    Ok(PersonalAccessTokenRevokePayload {
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn rotate(
    ctx: &Context<'_>,
    input: PersonalAccessTokenRotateInput,
) -> Result<PersonalAccessTokenRotatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (token, errors) = match admin_accounts::change_browser_token(
        &request.app,
        &request.headers,
        input.id.0,
        true,
        input.expires_at.map(|date| date.0),
    )
    .await
    {
        Ok(token) => (token, vec![]),
        Err(crate::access::WebError(axum::http::StatusCode::BAD_REQUEST, message)) => {
            (None, vec![message.to_owned()])
        }
        Err(error) => return Err(graphql_error(error)),
    };
    Ok(PersonalAccessTokenRotatePayload {
        token,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(SimpleObject)]
struct UserPermissions {
    create_snippet: bool,
}
