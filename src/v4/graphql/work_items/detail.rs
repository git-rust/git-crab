use super::super::time_tracking::Tracking;
use super::{WidgetType, WorkItemType, data};
pub(in crate::v4::graphql) mod awards;
pub(in crate::v4::graphql) mod designs;
mod development;
pub(in crate::v4::graphql) mod hierarchy;
mod links;
pub(in crate::v4::graphql) mod notes;
mod resources;

use crate::{
    access::internal,
    v4::{
        Project,
        graphql::{
            ApiRequest, ProjectObject, Time,
            boards::label_lists::{LabelObject, cards::CardMilestone},
            graphql_error,
            mr_list::{
                item::TaskCompletionStatus,
                todos::{TodoConnection, TodoState},
            },
            pipeline_header::PipelineUser,
            planning::{LabelConnection, assigned_labels},
            sidebar::Namespace,
        },
        web_repository::markdown,
    },
};
use async_graphql::{ComplexObject, Context, Enum, ID, Object, Result, SimpleObject};
use awards::WorkItemWidgetAwardEmoji;
use designs::WorkItemWidgetDesigns;
use development::WorkItemWidgetDevelopment;
use hierarchy::WorkItemWidgetHierarchy;
use links::{WorkItemWidget, WorkItemWidgetLinkedItems};
use notes::WorkItemWidgetNotes;
use resources::{WorkItemWidgetEmailParticipants, WorkItemWidgetLinkedResources};
use std::sync::Arc;
use uuid::Uuid;

pub(in crate::v4::graphql) async fn read(
    ctx: &Context<'_>,
    project: &Project,
    iid: &str,
) -> Result<Option<WorkItem>> {
    let request = ctx.data::<ApiRequest>()?;
    let Ok(iid) = iid.parse::<i64>() else {
        return Ok(None);
    };
    let detail = data::detail(&request.app, &request.actor, project.id, iid)
        .await
        .map_err(graphql_error)?;
    let Some(detail) = detail else {
        return Ok(None);
    };
    let tracker = crate::v4::integrations::tracker::load(&request.app, project)
        .await
        .map_err(graphql_error)?;
    Ok(Some(WorkItem::new(
        request,
        project,
        detail,
        tracker.as_ref(),
    )))
}

pub(in crate::v4::graphql) async fn read_global(
    ctx: &Context<'_>,
    id: i64,
) -> Result<Option<WorkItem>> {
    let request = ctx.data::<ApiRequest>()?;
    let Some((path, iid)) = readable_path(request, id).await? else {
        return Ok(None);
    };
    let project = crate::v4::find_from(
        &request.app,
        &request.actor,
        &path,
        crate::v4::VISIBLE_PROJECTS,
    )
    .await
    .map_err(graphql_error)?;
    read(ctx, &project, &iid.to_string()).await
}

async fn readable_path(request: &ApiRequest, id: i64) -> Result<Option<(String, i64)>> {
    sqlx::query_as(
        "SELECT p.owner||'/'||p.name,i.iid FROM issues i
         JOIN forge_visible_projects($1) p ON p.id=i.project_id
         WHERE i.id=$2 AND EXISTS(
            SELECT FROM forge_readable_issues($1,p.id) visible WHERE visible.id=i.id)",
    )
    .bind(&request.actor)
    .bind(id)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(in crate::v4::graphql) struct WorkItem {
    id: ID,
    iid: String,
    archived: bool,
    external_author: Option<String>,
    hidden: bool,
    imported: bool,
    title: String,
    title_html: String,
    state: WorkItemState,
    description: Option<String>,
    confidential: bool,
    created_at: Time,
    updated_at: Time,
    closed_at: Option<Time>,
    user_discussions_count: i32,
    web_url: String,
    web_path: String,
    create_note_email: Option<String>,
    moved_to_work_item_url: Option<String>,
    duplicated_to_work_item_url: Option<String>,
    project: ProjectObject,
    namespace: Namespace,
    author: PipelineUser,
    work_item_type: WorkItemType,
    user_permissions: WorkItemPermissions,
    comment_templates_paths: Vec<CommentTemplatePath>,
    features: WorkItemFeatures,
    #[graphql(skip)]
    full_path: String,
}

impl WorkItem {
    pub(super) fn new(
        request: &ApiRequest,
        project: &Project,
        detail: data::Detail,
        tracker: Option<&crate::v4::integrations::tracker::Tracker>,
    ) -> Self {
        let row = detail.row;
        let level = project
            .direct_level
            .max(project.group_level)
            .unwrap_or_default();
        let writable = detail.writable;
        let signed_in = !request.actor.is_empty();
        let author = request.actor == row.author;
        let member = writable && level >= 10;
        let incident = row.issue_type == "incident";
        let can_update_kind = !incident || level >= 20;
        let can_plan = writable && level >= 15 && can_update_kind;
        let web_path = format!("/{}/-/work_items/{}", row.project_path, row.iid);
        let web_url = format!(
            "{}{}",
            request.app.origin.origin().ascii_serialization(),
            web_path
        );
        let description = WorkItemWidgetDescription {
            kind: WidgetType::Description,
            description: (!detail.description_is_null).then(|| row.description.clone()),
            description_html: markdown::render_tracked(
                &row.description,
                Some(project.api_id),
                tracker,
            ),
            last_edited_at: None,
            last_edited_by: None,
            task_completion_status: TaskCompletionStatus::from_description(&row.description),
        };
        let labels = row
            .labels
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|label| {
                Some(LabelObject::new(
                    label["id"].as_i64()?,
                    label["group_id"].as_i64(),
                    label["title"].as_str()?.to_owned(),
                    label["color"].as_str()?.to_owned(),
                    label["description"].as_str()?.to_owned(),
                    label["archived"].as_bool().unwrap_or_default(),
                ))
            })
            .collect();
        let assignees = row
            .assignee_id
            .zip(row.assignee_name)
            .map(|(id, username)| {
                let name = row
                    .assignee_display_name
                    .unwrap_or_else(|| username.clone());
                PipelineUser::account(&request.app, id, username, name)
            })
            .into_iter()
            .collect();
        Self {
            id: ID(format!("gid://gitlab/WorkItem/{}", row.id)),
            iid: row.iid.to_string(),
            archived: detail.archived,
            external_author: None,
            hidden: false,
            imported: detail.imported,
            title_html: crate::web::escape(&row.title),
            title: row.title,
            state: if row.is_closed {
                WorkItemState::Closed
            } else {
                WorkItemState::Open
            },
            description: (!detail.description_is_null).then_some(row.description),
            confidential: row.confidential,
            created_at: Time::millis(row.created_at),
            updated_at: Time::millis(row.updated_at),
            closed_at: row.closed_at.map(Time::millis),
            user_discussions_count: count(row.note_count),
            web_url,
            web_path,
            create_note_email: None,
            moved_to_work_item_url: None,
            duplicated_to_work_item_url: None,
            project: ProjectObject::new(project.clone()),
            namespace: Namespace::project(project.clone()),
            author: PipelineUser::account(&request.app, row.author_id, row.author, row.author_name),
            work_item_type: WorkItemType::for_kind(&row.issue_type, writable && level >= 10),
            user_permissions: WorkItemPermissions {
                create_design: can_plan,
                update_design: can_plan,
                admin_parent_link: member && can_update_kind,
                admin_work_item_link: member && can_update_kind,
                create_note: writable
                    && signed_in
                    && (member || detail.discussion_locked != Some(true)),
                delete_work_item: writable
                    && (level >= 50 || (!incident && (level == 15 || (level > 0 && author)))),
                mark_note_as_internal: can_plan,
                move_work_item: can_plan,
                report_spam: false,
                set_work_item_metadata: can_plan,
                summarize_comments: false,
                update_work_item: can_plan || (writable && author && can_update_kind),
            },
            comment_templates_paths: vec![CommentTemplatePath {
                text: "Your comment templates".to_owned(),
                href: "/-/profile/comment_templates".to_owned(),
            }],
            features: WorkItemFeatures {
                current_user_todos: signed_in.then_some(WorkItemWidgetCurrentUserTodos {
                    project: project.id,
                    iid: row.iid,
                }),
                description: Arc::new(description),
                assignees: WorkItemWidgetAssignees {
                    allows_multiple_assignees: false,
                    can_invite_members: writable && level >= 40,
                    assignees: UserCoreConnection { nodes: assignees },
                },
                milestone: WorkItemWidgetMilestone {
                    milestone: row.milestone.as_ref().and_then(|milestone| {
                        CardMilestone::from_data(&row.project_path, milestone)
                    }),
                },
                start_and_due_date: (row.issue_type != "incident").then(|| {
                    WorkItemWidgetStartAndDueDate {
                        kind: WidgetType::StartAndDueDate,
                        start_date: row.start_date.map(|date| date.to_string()),
                        due_date: row.due_date.map(|date| date.to_string()),
                        roll_up: false,
                    }
                }),
                notes: WorkItemWidgetNotes::new(
                    row.project_path.clone(),
                    row.iid,
                    detail.discussion_locked,
                ),
                notifications: Some(WorkItemWidgetNotifications {
                    kind: WidgetType::Notifications,
                    subscribed: detail.subscribed,
                }),
                hierarchy: Some(WorkItemWidgetHierarchy::new(
                    project.id,
                    row.id,
                    &row.issue_type,
                )),
                error_tracking: (row.issue_type == "issue").then_some(
                    WorkItemWidgetErrorTracking {
                        kind: WidgetType::ErrorTracking,
                        identifier: None,
                    },
                ),
                award_emoji: WorkItemWidgetAwardEmoji {
                    project: project.id,
                    issue: row.id,
                    upvotes: count(row.upvotes),
                    downvotes: count(row.downvotes),
                },
                designs: (row.issue_type == "issue").then_some(WorkItemWidgetDesigns {
                    project: project.id,
                    issue: row.id,
                }),
                development: row.closing_count.map(|_| {
                    WorkItemWidgetDevelopment::new(project.clone(), row.id, row.iid, !row.is_closed)
                }),
                email_participants: Some(WorkItemWidgetEmailParticipants {
                    project: project.id,
                    issue: row.id,
                }),
                time_tracking: Some(Tracking::issue(project, row.id)),
                linked_items: WorkItemWidgetLinkedItems::new(row.id),
                crm_contacts: WorkItemWidgetCrmContacts {
                    contacts_available: false,
                },
                linked_resources: Some(WorkItemWidgetLinkedResources {
                    project: project.id,
                    issue: row.id,
                }),
                labels: WorkItemWidgetLabels {
                    allows_scoped_labels: false,
                    labels: assigned_labels(labels),
                },
                requester: None,
                participants: WorkItemWidgetParticipants {
                    project: project.id,
                    iid: row.iid,
                },
            },
            full_path: row.project_path,
        }
    }
}

#[ComplexObject]
impl WorkItem {
    async fn participants(&self, ctx: &Context<'_>) -> Result<WorkItemParticipantConnection> {
        self.features.participants.participants(ctx).await
    }

    pub(in crate::v4::graphql) async fn name(&self) -> &str {
        &self.title
    }

    async fn reference(&self, full: Option<bool>) -> String {
        let prefix = if full.unwrap_or_default() {
            self.full_path.as_str()
        } else {
            ""
        };
        format!("{prefix}#{}", self.iid)
    }

    async fn widgets(
        &self,
        ctx: &Context<'_>,
        only_types: Option<Vec<WidgetType>>,
        except_types: Option<Vec<WidgetType>>,
    ) -> Result<Vec<WorkItemWidget>> {
        if only_types.is_some() && except_types.is_some() {
            return Err(async_graphql::Error::new(
                "Specify onlyTypes or exceptTypes",
            ));
        }
        let features = &self.features;
        let mut widgets = Vec::new();
        for definition in &self.work_item_type.widget_definitions {
            let kind = definition.kind(ctx).await?;
            if only_types
                .as_ref()
                .is_some_and(|types| !types.contains(kind))
                || except_types
                    .as_ref()
                    .is_some_and(|types| types.contains(kind))
            {
                continue;
            }
            let widget = match kind {
                WidgetType::Description => {
                    Some(WorkItemWidget::Description(features.description.clone()))
                }
                WidgetType::Designs => features.designs.map(WorkItemWidget::Designs),
                WidgetType::EmailParticipants => features
                    .email_participants
                    .map(WorkItemWidget::EmailParticipants),
                WidgetType::TimeTracking => features
                    .time_tracking
                    .clone()
                    .map(WorkItemWidget::TimeTracking),
                WidgetType::LinkedItems => Some(WorkItemWidget::LinkedItems(features.linked_items)),
                WidgetType::LinkedResources => features
                    .linked_resources
                    .map(WorkItemWidget::LinkedResources),
                _ => None,
            };
            widgets.extend(widget);
        }
        Ok(widgets)
    }
}

fn count(value: i64) -> i32 {
    i32::try_from(value).unwrap_or(i32::MAX)
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum WorkItemState {
    Open,
    Closed,
}

#[derive(SimpleObject)]
struct CommentTemplatePath {
    text: String,
    href: String,
}

#[derive(SimpleObject)]
struct WorkItemPermissions {
    create_design: bool,
    update_design: bool,
    admin_parent_link: bool,
    admin_work_item_link: bool,
    create_note: bool,
    delete_work_item: bool,
    mark_note_as_internal: bool,
    move_work_item: bool,
    report_spam: bool,
    set_work_item_metadata: bool,
    summarize_comments: bool,
    update_work_item: bool,
}

#[derive(SimpleObject)]
struct WorkItemFeatures {
    current_user_todos: Option<WorkItemWidgetCurrentUserTodos>,
    description: Arc<WorkItemWidgetDescription>,
    assignees: WorkItemWidgetAssignees,
    milestone: WorkItemWidgetMilestone,
    start_and_due_date: Option<WorkItemWidgetStartAndDueDate>,
    notes: WorkItemWidgetNotes,
    notifications: Option<WorkItemWidgetNotifications>,
    hierarchy: Option<WorkItemWidgetHierarchy>,
    error_tracking: Option<WorkItemWidgetErrorTracking>,
    award_emoji: WorkItemWidgetAwardEmoji,
    designs: Option<WorkItemWidgetDesigns>,
    development: Option<WorkItemWidgetDevelopment>,
    email_participants: Option<WorkItemWidgetEmailParticipants>,
    time_tracking: Option<Tracking>,
    linked_items: WorkItemWidgetLinkedItems,
    crm_contacts: WorkItemWidgetCrmContacts,
    linked_resources: Option<WorkItemWidgetLinkedResources>,
    labels: WorkItemWidgetLabels,
    requester: Option<WorkItemWidgetRequester>,
    participants: WorkItemWidgetParticipants,
}

struct WorkItemWidgetCurrentUserTodos {
    project: Uuid,
    iid: i64,
}

#[Object]
impl WorkItemWidgetCurrentUserTodos {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::CurrentUserTodos
    }

    async fn current_user_todos(
        &self,
        ctx: &Context<'_>,
        state: Option<TodoState>,
    ) -> Result<TodoConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let done = state.map(|state| state == TodoState::Done);
        let rows = sqlx::query_as(
            "SELECT id,done_at IS NOT NULL FROM personal_todos WHERE username=$1 AND project_id=$2 AND issue_iid=$3
             AND forge_thread_visible($1,$2,$3,NULL,issue_note_id)
             AND ($4::boolean IS NULL OR (done_at IS NOT NULL)=$4) ORDER BY id DESC LIMIT 100",
        )
        .bind(&request.actor)
        .bind(self.project)
        .bind(self.iid)
        .bind(done)
        .fetch_all(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        Ok(TodoConnection::new(rows))
    }
}

struct WorkItemWidgetParticipants {
    project: Uuid,
    iid: i64,
}

#[derive(SimpleObject)]
struct WorkItemParticipantConnection {
    count: i32,
    nodes: Vec<PipelineUser>,
}

#[Object]
impl WorkItemWidgetParticipants {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::Participants
    }

    async fn participants(&self, ctx: &Context<'_>) -> Result<WorkItemParticipantConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let rows: Vec<(i64, String, String, i64, bool)> = sqlx::query_as(
            "WITH item AS (
                SELECT id,author,assignee_name FROM forge_readable_issues($1,$2) WHERE iid=$3
             ), people AS (
                SELECT author AS username FROM item
                UNION SELECT assignee_name FROM item
                UNION SELECT n.author FROM issue_notes n JOIN item i ON i.id=n.issue_id
                   WHERE NOT n.internal OR forge_can_read_internal_issue_notes($1,$2)
             )
             SELECT a.api_id,a.username,coalesce(a.display_name,a.username),count(*) OVER (),
                 EXISTS(SELECT FROM account_avatars WHERE username=a.username)
             FROM people p JOIN accounts a ON a.username=p.username
             ORDER BY a.username LIMIT 100",
        )
        .bind(&request.actor)
        .bind(self.project)
        .bind(self.iid)
        .fetch_all(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        Ok(WorkItemParticipantConnection {
            count: count(rows.first().map_or(0, |row| row.3)),
            nodes: rows
                .into_iter()
                .map(|(id, username, name, _, has_avatar)| {
                    PipelineUser::account(&request.app, id, username, name)
                        .with_uploaded_avatar(has_avatar)
                })
                .collect(),
        })
    }
}

#[derive(SimpleObject)]
struct WorkItemWidgetDescription {
    #[graphql(name = "type", owned)]
    kind: WidgetType,
    description: Option<String>,
    description_html: String,
    last_edited_at: Option<Time>,
    last_edited_by: Option<PipelineUser>,
    task_completion_status: TaskCompletionStatus,
}

#[derive(SimpleObject)]
struct UserCoreConnection {
    nodes: Vec<PipelineUser>,
}

#[derive(SimpleObject)]
struct WorkItemWidgetAssignees {
    allows_multiple_assignees: bool,
    can_invite_members: bool,
    assignees: UserCoreConnection,
}

#[derive(SimpleObject)]
struct WorkItemWidgetMilestone {
    milestone: Option<CardMilestone>,
}

#[derive(SimpleObject)]
struct WorkItemWidgetStartAndDueDate {
    #[graphql(name = "type")]
    kind: WidgetType,
    start_date: Option<String>,
    due_date: Option<String>,
    roll_up: bool,
}

#[derive(SimpleObject)]
struct WorkItemHierarchyChildren {
    page_info: async_graphql::connection::PageInfo,
    count: i32,
    nodes: Vec<WorkItem>,
}

#[derive(SimpleObject)]
struct WorkItemHierarchyDepth {
    work_item_type: WorkItemType,
    depth_limit_reached: bool,
}

#[derive(SimpleObject)]
struct WorkItemTypeCountsByState {
    counts_by_state: WorkItemCountsByState,
    work_item_type: WorkItemType,
}

#[derive(SimpleObject)]
struct WorkItemCountsByState {
    opened: i32,
    all: i32,
    closed: i32,
}

#[derive(SimpleObject)]
struct WorkItemWidgetErrorTracking {
    #[graphql(name = "type")]
    kind: WidgetType,
    identifier: Option<crate::v4::graphql::repository::BigInt>,
}

#[derive(SimpleObject)]
struct WorkItemWidgetCrmContacts {
    contacts_available: bool,
}

#[derive(SimpleObject)]
struct WorkItemWidgetLabels {
    allows_scoped_labels: bool,
    labels: LabelConnection,
}

#[derive(SimpleObject)]
struct WorkItemWidgetRequester {
    #[graphql(name = "type")]
    kind: WidgetType,
}

#[derive(SimpleObject)]
struct WorkItemWidgetNotifications {
    #[graphql(name = "type")]
    kind: WidgetType,
    subscribed: bool,
}
