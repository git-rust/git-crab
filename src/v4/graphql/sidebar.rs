use super::{ApiRequest, graphql_error, work_items};
use crate::{
    access::{WebResult, internal},
    v4::{
        Project, VISIBLE_PROJECTS, find_from, group_planning::Scope, groups, merge_request_access,
        merge_requests, open_repository,
    },
};
use async_graphql::{Context, Error, ID, Json, Object, Result, SimpleObject};
use axum::http::StatusCode;
use serde_json::{Value, json};

pub(super) enum Namespace {
    Project(Box<Project>),
    Group(groups::Namespace),
    Personal(groups::Namespace),
}

impl Namespace {
    pub(super) fn project(project: Project) -> Self {
        Self::Project(Box::new(project))
    }

    pub(super) fn work_item_scope(&self) -> Result<Scope> {
        match self {
            Self::Project(project) => Ok(Scope::Project(project.id)),
            Self::Group(group) => Ok(Scope::Group(group.id)),
            Self::Personal(_) => Err(Error::new(
                "This field requires a project or group namespace",
            )),
        }
    }

    fn project_ref(&self) -> Result<&Project> {
        match self {
            Self::Project(project) => Ok(project),
            Self::Group(_) | Self::Personal(_) => {
                Err(Error::new("This field requires a project namespace"))
            }
        }
    }
}

pub(super) async fn project(ctx: &Context<'_>, full_path: &str) -> Result<Option<Namespace>> {
    let request = ctx.data::<ApiRequest>()?;
    if !request.actor.is_empty() && full_path == request.actor {
        let mut conn = request
            .app
            .db
            .acquire()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        return groups::lookup(&mut conn, &request.actor, full_path, false)
            .await
            .map(|namespace| Some(Namespace::Personal(namespace)))
            .map_err(graphql_error);
    }
    if full_path.contains('/') {
        match find_from(&request.app, &request.actor, full_path, VISIBLE_PROJECTS).await {
            Ok(project) => return Ok(Some(Namespace::project(project))),
            Err(error) if error.0 == StatusCode::NOT_FOUND => {}
            Err(error) => return Err(graphql_error(error)),
        }
    }
    super::boards::group(ctx, ID(full_path.to_owned()))
        .await
        .map(|group| group.map(|group| Namespace::Group(group.0)))
}

#[derive(Clone, Copy, Eq, PartialEq, async_graphql::Enum)]
enum NamespaceProjectSort {
    ActivityDesc,
}

#[Object]
impl Namespace {
    #[allow(clippy::too_many_arguments)]
    async fn projects(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        search: Option<String>,
        include_subgroups: Option<bool>,
        include_sibling_projects: Option<bool>,
        include_archived: Option<bool>,
        with_issues_enabled: Option<bool>,
        sort: Option<NamespaceProjectSort>,
    ) -> Result<super::projects::ProjectConnection> {
        use super::projects::{ProjectArchived, Query, UserScope};
        let mut query = Query {
            search,
            with_issues_enabled,
            archived: (include_archived == Some(false)).then_some(ProjectArchived::Exclude),
            sort: sort.map(|_| "latest_activity_desc".to_owned()),
            ..Default::default()
        };
        match self {
            Self::Group(group) if include_subgroups == Some(true) => {
                query.scope = Some(UserScope::Group(group.id));
            }
            Self::Group(group) | Self::Personal(group) => {
                query.namespace_path = Some(ID(group.full_path.clone()));
            }
            Self::Project(p) if include_sibling_projects == Some(true) => {
                query.namespace_path = Some(ID(p.owner.clone()));
            }
            Self::Project(_) => {
                return Err(Error::new(
                    "This field requires a group or personal namespace",
                ));
            }
        }
        query.load(ctx, None, None, first, None).await
    }

    async fn visibility(&self) -> &str {
        match self {
            Self::Project(p) => &p.visibility,
            Self::Group(g) | Self::Personal(g) => &g.visibility,
        }
    }

    async fn can_push_initial_commit(&self) -> bool {
        match self {
            Self::Project(_) => false,
            Self::Group(g) | Self::Personal(g) => g.can_push_initial_commit(),
        }
    }

    async fn package_settings(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<super::package_settings::Settings>> {
        use super::package_settings::{self, SettingsScope};
        let scope = match self {
            Self::Group(group) | Self::Personal(group) => SettingsScope::Namespace(group.id),
            Self::Project(project) => SettingsScope::Project {
                id: project.id,
                parent: project.namespace_id,
            },
        };
        package_settings::read(ctx, scope).await
    }

    async fn id(&self, ctx: &Context<'_>) -> Result<ID> {
        Ok(ID(match self {
            Self::Project(project) => {
                let request = ctx.data::<ApiRequest>()?;
                let id: i64 = sqlx::query_scalar(
                    "SELECT project_namespace_id FROM projects WHERE storage_id=$1",
                )
                .bind(project.id)
                .fetch_one(&request.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
                format!("gid://gitlab/Namespaces::ProjectNamespace/{id}")
            }
            Self::Group(group) => format!("gid://gitlab/Group/{}", group.id),
            Self::Personal(user) => format!("gid://gitlab/Namespaces::UserNamespace/{}", user.id),
        }))
    }

    async fn sidebar(&self, ctx: &Context<'_>) -> Result<NamespaceSidebar> {
        let request = ctx.data::<ApiRequest>()?;
        if let Self::Group(group) = self {
            return group_sidebar(request, group.id)
                .await
                .map_err(graphql_error);
        }
        let project = self.project_ref()?;
        let open_issues_count = open_issues(request, project).await?;
        let open_merge_requests_count = open_merge_requests(request, project)
            .await
            .map_err(graphql_error)?;
        Ok(NamespaceSidebar {
            open_issues_count,
            open_merge_requests_count,
            open_work_items_count: open_issues_count.min(10_000),
        })
    }

    async fn name(&self) -> &str {
        match self {
            Self::Project(project) => &project.display_name,
            Self::Group(group) | Self::Personal(group) => &group.name,
        }
    }

    async fn path(&self) -> &str {
        match self {
            Self::Project(project) => &project.name,
            Self::Group(group) | Self::Personal(group) => &group.path,
        }
    }

    async fn full_path(&self) -> String {
        match self {
            Self::Project(project) => format!("{}/{}", project.owner, project.name),
            Self::Group(group) | Self::Personal(group) => group.full_path.clone(),
        }
    }

    async fn full_name(&self) -> String {
        match self {
            Self::Project(project) => {
                format!("{} / {}", project.namespace_full_name, project.display_name)
            }
            Self::Group(group) | Self::Personal(group) => group.full_name.clone(),
        }
    }

    async fn web_url(&self, ctx: &Context<'_>) -> Result<String> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(match self {
            Self::Project(project) => {
                format!("{}{}/{}", request.app.origin, project.owner, project.name)
            }
            Self::Group(group) => groups::web_url(&request.app, "group", &group.full_path),
            Self::Personal(user) => format!("{}{}", request.app.origin, user.full_path),
        })
    }

    async fn avatar_url(&self) -> Option<String> {
        None
    }

    async fn work_item_description_templates(
        &self,
        ctx: &Context<'_>,
    ) -> Result<work_items::create::DescriptionTemplateConnection> {
        work_items::create::templates(ctx, self.project_ref()?).await
    }

    async fn work_item(
        &self,
        ctx: &Context<'_>,
        iid: String,
    ) -> Result<Option<work_items::detail::WorkItem>> {
        work_items::detail::read(ctx, self.project_ref()?, &iid).await
    }

    async fn merge_requests_enabled(&self, ctx: &Context<'_>) -> Result<bool> {
        let request = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar("SELECT forge_merge_requests_available($1,$2)")
            .bind(self.project_ref()?.id)
            .bind(&request.actor)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)
    }

    async fn available_features(&self) -> work_items::NamespaceAvailableFeatures {
        work_items::NamespaceAvailableFeatures::default()
    }

    async fn link_paths(&self, ctx: &Context<'_>) -> Result<work_items::NamespacesLinkPaths> {
        let request = ctx.data::<ApiRequest>()?;
        let email =
            if !request.actor.is_empty() && ctx.look_ahead().field("userExportEmail").exists() {
                sqlx::query_scalar(
                "SELECT coalesce(notification_email,primary_email) FROM accounts WHERE username=$1",
            )
            .bind(&request.actor)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?
            } else {
                None
            };
        if let Self::Group(group) = self {
            return Ok(work_items::NamespacesLinkPaths::group(group, email));
        }
        Ok(work_items::ProjectNamespaceLinks::project(self.project_ref()?, email).into())
    }

    async fn markdown_paths(&self) -> Result<ProjectNamespaceMarkdownPaths> {
        let project = self.project_ref()?;
        Ok(ProjectNamespaceMarkdownPaths(format!(
            "/{}/{}",
            project.owner, project.name
        )))
    }

    async fn user_permissions(
        &self,
        ctx: &Context<'_>,
    ) -> Result<work_items::NamespacePermissions> {
        let request = ctx.data::<ApiRequest>()?;
        if let Self::Group(group) = self {
            let mut permissions = work_items::NamespacePermissions::group(group);
            if ctx.look_ahead().field("createProjects").exists() {
                let mut db = request
                    .app
                    .db
                    .acquire()
                    .await
                    .map_err(internal)
                    .map_err(graphql_error)?;
                let allowed =
                    crate::projects::creation_permissions(&mut db, &request.actor, &[group.id])
                        .await
                        .map_err(graphql_error)?;
                permissions.create_projects = allowed.get(&group.id).copied().unwrap_or_default();
            }
            return Ok(permissions);
        }
        work_items::NamespacePermissions::project(
            &request.app.db,
            self.project_ref()?,
            &request.actor,
        )
        .await
        .map(|(permissions, _)| permissions)
        .map_err(graphql_error)
    }

    async fn metadata(&self, ctx: &Context<'_>) -> Result<work_items::Metadata> {
        let request = ctx.data::<ApiRequest>()?;
        if let Self::Group(group) = self {
            let has_projects = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM forge_visible_projects($1) p
                 WHERE forge_project_in_group(p.id,$2))",
            )
            .bind(&request.actor)
            .bind(group.id)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
            return Ok(work_items::Metadata::group(has_projects));
        }
        let project = self.project_ref()?;
        let (permissions, writable) =
            work_items::NamespacePermissions::project(&request.app.db, project, &request.actor)
                .await
                .map_err(graphql_error)?;
        Ok(work_items::Metadata::project(
            project,
            writable && (request.actor.is_empty() || permissions.create_work_item),
        ))
    }

    async fn subscribed_saved_view_limit(&self) -> i32 {
        work_items::saved_views::SUBSCRIPTION_LIMIT as i32
    }

    #[allow(clippy::too_many_arguments)]
    async fn saved_views(
        &self,
        ctx: &Context<'_>,
        id: Option<work_items::saved_views::WorkItemsSavedViewsSavedViewId>,
        subscribed_only: Option<bool>,
        sort: Option<work_items::saved_views::WorkItemsSavedViewsSort>,
        search: Option<String>,
        first: Option<i32>,
        after: Option<String>,
    ) -> Result<work_items::saved_views::WorkItemSavedViewTypeConnection> {
        if matches!(self, Self::Group(_)) {
            return Ok(work_items::saved_views::WorkItemSavedViewTypeConnection::empty());
        }
        work_items::saved_views::list(
            ctx,
            self.project_ref()?,
            id,
            subscribed_only,
            sort,
            search,
            work_items::saved_views::ListPage { first, after },
        )
        .await
    }

    async fn work_item_types(
        &self,
        ctx: &Context<'_>,
    ) -> Result<work_items::WorkItemTypeConnection> {
        let permissions = self.user_permissions(ctx).await?;
        Ok(work_items::WorkItemTypeConnection::project(
            permissions.create_work_item,
        ))
    }

    #[allow(clippy::too_many_arguments)]
    async fn work_items(
        &self,
        iid: Option<String>,
        exclude_projects: Option<bool>,
        exclude_group_work_items: Option<bool>,
        include_descendants: Option<bool>,
        search: Option<String>,
        sort: Option<work_items::WorkItemSort>,
        state: Option<work_items::IssuableState>,
        assignee_wildcard_id: Option<super::boards::label_lists::cards::AssigneeWildcard>,
        assignee_usernames: Option<Vec<String>>,
        author_username: Option<String>,
        closed_after: Option<super::Time>,
        closed_before: Option<super::Time>,
        confidential: Option<bool>,
        created_after: Option<super::Time>,
        created_before: Option<super::Time>,
        due_after: Option<super::Time>,
        due_before: Option<super::Time>,
        label_name: Option<Vec<String>>,
        milestone_title: Option<Vec<String>>,
        milestone_wildcard_id: Option<super::boards::label_lists::cards::MilestoneWildcard>,
        my_reaction_emoji: Option<String>,
        subscribed: Option<super::mr_list::SubscriptionStatus>,
        updated_after: Option<super::Time>,
        updated_before: Option<super::Time>,
        work_item_type_ids: Option<Vec<work_items::WorkItemsTypeId>>,
        crm_organization_id: Option<String>,
        crm_contact_id: Option<String>,
        release_tag: Option<Vec<String>>,
        release_tag_wildcard_id: Option<work_items::ReleaseTagWildcardId>,
        hierarchy_filters: Option<work_items::HierarchyFilterInput>,
        #[graphql(name = "in")] search_in: Option<Vec<super::mr_list::IssuableSearchableField>>,
        not: Option<work_items::NegatedWorkItemFilterInput>,
        or: Option<work_items::UnionedWorkItemFilterInput>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<work_items::WorkItemConnection> {
        use work_items::{CountInput, WorkItemConnection};
        let _ = (exclude_group_work_items, sort, after, before, last);
        WorkItemConnection::for_scope(
            self.work_item_scope()?,
            include_descendants.unwrap_or_default(),
            first,
            CountInput {
                iid,
                exclude_projects,
                search,
                state,
                assignee_wildcard_id,
                assignee_usernames,
                author_username,
                closed_after,
                closed_before,
                confidential,
                created_after,
                created_before,
                due_after,
                due_before,
                label_name,
                milestone_title,
                milestone_wildcard_id,
                my_reaction_emoji,
                subscribed,
                updated_after,
                updated_before,
                work_item_type_ids,
                crm_organization_id,
                crm_contact_id,
                release_tag,
                release_tag_wildcard_id,
                hierarchy_filters,
                search_in,
                not,
                or,
            },
        )
    }
}

struct ProjectNamespaceMarkdownPaths(String);

#[Object]
impl ProjectNamespaceMarkdownPaths {
    async fn uploads_path(&self) -> String {
        format!("{}/uploads", self.0)
    }

    async fn markdown_preview_path(&self, iid: Option<String>) -> Option<String> {
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        if let Some(iid) = iid {
            query.append_pair("target_id", &iid);
        }
        query.append_pair("target_type", "WorkItem");
        Some(format!("{}/-/preview_markdown?{}", self.0, query.finish()))
    }

    async fn autocomplete_sources_path(
        &self,
        iid: Option<String>,
        work_item_type_id: Option<String>,
    ) -> Json<Value> {
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        query.append_pair("type", "WorkItem");
        if let (Some("new-work-item-iid"), Some(gid)) = (iid.as_deref(), work_item_type_id) {
            if let Some(id) = gid.strip_prefix("gid://gitlab/WorkItems::Type/") {
                query.append_pair("work_item_type_id", id);
            }
        } else if let Some(iid) = iid {
            query.append_pair("type_id", &iid);
        }
        let query = query.finish();
        let path = |source: &str| format!("{}/-/autocomplete_sources/{source}?{query}", self.0);
        Json(json!({
            "members":path("members"), "issues":path("issues"),
            "mergeRequests":path("merge_requests"), "labels":path("labels"),
            "milestones":path("milestones"), "commands":path("commands"),
            "snippets":path("snippets"), "contacts":path("contacts"), "wikis":path("wikis")
        }))
    }
}

#[derive(SimpleObject)]
struct NamespaceSidebar {
    open_issues_count: i32,
    open_merge_requests_count: Option<i32>,
    open_work_items_count: i32,
}

async fn group_sidebar(request: &ApiRequest, group: i64) -> WebResult<NamespaceSidebar> {
    let open_issues_count: i32 = sqlx::query_scalar(
        "SELECT count(*)::int FROM forge_visible_projects($1) p
         CROSS JOIN LATERAL forge_readable_issues($1,p.id) i
         WHERE forge_project_in_group(p.id,$2) AND forge_issues_available(p.id,$1)
           AND NOT i.is_closed AND (NOT i.confidential OR greatest(p.direct_level,p.group_level)>=15)",
    )
    .bind(&request.actor)
    .bind(group)
    .fetch_one(&request.app.db)
    .await
    .map_err(internal)?;
    // Merge request states also depend on Git refs. Reuse the project
    // calculation only for repositories with reviews visible to this viewer.
    let projects: Vec<Project> = sqlx::query_as(&format!(
        "SELECT {} {} WHERE p.actor=$1 AND forge_project_in_group(p.id,$2)
         AND forge_merge_requests_available(p.id,$1) AND forge_repository_code_readable(p.id,$1)
         AND EXISTS(SELECT FROM reviews r WHERE r.project_id=p.id)",
        crate::v4::PROJECT_FIELDS,
        crate::v4::READABLE_PROJECTS,
    ))
    .bind(&request.actor)
    .bind(group)
    .fetch_all(&request.app.db)
    .await
    .map_err(internal)?;
    let mut reviews = 0_i32;
    for project in projects {
        reviews = reviews.saturating_add(
            open_merge_requests(request, &project)
                .await?
                .unwrap_or_default(),
        );
    }
    Ok(NamespaceSidebar {
        open_issues_count,
        open_work_items_count: open_issues_count.min(10_000),
        open_merge_requests_count: Some(reviews),
    })
}

pub(super) async fn open_issues(request: &ApiRequest, project: &Project) -> Result<i32> {
    // The CE aggregate includes confidential items only for roles with project-wide access.
    let read_confidential = project
        .direct_level
        .max(project.group_level)
        .is_some_and(|level| level >= 15);
    sqlx::query_scalar(
        "SELECT count(*)::int FROM forge_readable_issues($1,$2)
         WHERE NOT is_closed AND ($3 OR NOT confidential)",
    )
    .bind(&request.actor)
    .bind(project.id)
    .bind(read_confidential)
    .fetch_one(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)
}

pub(super) async fn open_merge_requests(
    request: &ApiRequest,
    project: &Project,
) -> WebResult<Option<i32>> {
    if !project.code_visible() {
        return Ok(None);
    }
    let db = &request.app.db;
    let available = {
        let mut connection = db.acquire().await.map_err(internal)?;
        merge_request_access::existing_access(&mut connection, project.id, &request.actor).await?
    };
    if !available {
        return Ok(None);
    }

    let (_, repo) = open_repository(&request.app, request.actor.clone(), project.clone())?;
    let inactive = merge_requests::states(db, &repo)
        .await?
        .into_keys()
        .collect::<Vec<_>>();
    sqlx::query_scalar("SELECT count(*)::int FROM reviews WHERE project_id=$1 AND id<>ALL($2)")
        .bind(project.id)
        .bind(&inactive)
        .fetch_one(db)
        .await
        .map(Some)
        .map_err(internal)
}
