use super::super::{
    ApiRequest, Pipeline, PipelineConnection, ProjectObject, Time,
    blob_merge_requests::State,
    boards::label_lists::{LabelObject, cards::CardMilestone},
    graphql_error,
    pipeline_header::PipelineUser,
    planning::{LabelConnection, StoredLabel, assigned_labels},
    repository::{commits::CommitConnection, last_commit::Commit},
    time_tracking::{Logs, Timelog, Tracking},
    work_items::detail::notes::{NoteConnection, merge_request},
};
use super::todos::{TodoConnection, TodoState};
use super::{MergeRequestReviewState, Pagination, pipeline_tab};
use crate::{
    access::{Permission, internal},
    repository::Repo,
    reviews,
    v4::{
        Page, Project, READABLE_PROJECTS, approvals, archived_reviews, find_from, lifecycle,
        merge_requests::{self, Row},
        open_repository, refs, review_changes, reviewers,
    },
    web::escape,
};
use async_graphql::{Context, Enum, ID, Object, Result, SimpleObject};
use axum::http::StatusCode;
use pulldown_cmark::{Event, Options, Parser, Tag, TagEnd};
use std::sync::Arc;
use tokio::sync::OnceCell;

pub(in crate::v4::graphql) mod relations;

#[derive(SimpleObject)]
struct MergeRequestAssigneeConnection {
    nodes: Vec<PipelineUser>,
}

#[derive(SimpleObject)]
struct MergeRequestReviewerConnection {
    nodes: Vec<PipelineUser>,
}

#[derive(SimpleObject)]
struct MergeRequestParticipantConnection {
    nodes: Vec<PipelineUser>,
}

#[derive(SimpleObject)]
struct ApprovalUserConnection {
    nodes: Vec<PipelineUser>,
}

#[derive(SimpleObject, serde::Serialize)]
pub(in crate::v4) struct TaskCompletionStatus {
    completed_count: i32,
    count: i32,
}

impl TaskCompletionStatus {
    pub(in crate::v4) fn from_description(description: &str) -> Self {
        let mut status = Self {
            completed_count: 0,
            count: 0,
        };
        let options = Options::ENABLE_TASKLISTS | Options::ENABLE_TABLES;
        let mut in_row = false;
        for (event, span) in Parser::new_ext(description, options).into_offset_iter() {
            let completed = match event {
                Event::TaskListMarker(checked) => checked,
                Event::Start(Tag::TableRow) => {
                    in_row = true;
                    continue;
                }
                Event::End(TagEnd::TableRow) => {
                    in_row = false;
                    continue;
                }
                // Only a standalone marker counts. Rendered text loses escapes and code spans.
                Event::Start(Tag::TableCell) if in_row => match description[span].trim_ascii() {
                    "[ ]" => false,
                    "[x]" | "[X]" => true,
                    _ => continue,
                },
                _ => continue,
            };
            status.completed_count += i32::from(completed);
            status.count += 1;
        }
        status
    }
}

#[derive(SimpleObject)]
struct DiffStatsSummary {
    file_count: i32,
    additions: i32,
    deletions: i32,
}

#[derive(SimpleObject)]
struct MergeRequestPermissions {
    can_approve: bool,
    can_merge: bool,
    admin_merge_request: bool,
    update_merge_request: bool,
    remove_source_branch: bool,
    push_to_source_branch: bool,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct UserMergeRequestInteraction {
    can_merge: bool,
    can_update: bool,
    approved: bool,
    review_state: Option<MergeRequestReviewState>,
    updated_at: Option<Time>,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum MergeabilityCheckIdentifier {
    NotOpen,
    DraftStatus,
    DiscussionsNotResolved,
    CiMustPass,
    CommitsStatus,
    NeedRebase,
    Conflict,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum MergeabilityCheckStatus {
    Success,
    Checking,
    Failed,
    Inactive,
}

#[derive(SimpleObject)]
struct MergeRequestMergeabilityCheck {
    identifier: MergeabilityCheckIdentifier,
    status: MergeabilityCheckStatus,
}

pub(in crate::v4::graphql) struct MergeRequestObject {
    tracking: Tracking,
    row: Row,
    project: Project,
    repo: Arc<Repo>,
    state: State,
    status: OnceCell<reviews::Status>,
    approvals: OnceCell<Vec<(i64, String)>>,
    discussion_counts: OnceCell<(i32, i32)>,
    votes: OnceCell<(i32, i32)>,
    target_exists: OnceCell<bool>,
    merge_status: OnceCell<&'static str>,
}

impl MergeRequestObject {
    pub(in crate::v4::graphql) fn new(
        row: Row,
        project: Project,
        repo: Arc<Repo>,
        state: State,
        status: Option<reviews::Status>,
    ) -> Self {
        Self {
            tracking: Tracking::review(&project, row.id),
            row,
            project,
            repo,
            state,
            status: OnceCell::new_with(status),
            approvals: OnceCell::new(),
            discussion_counts: OnceCell::new(),
            votes: OnceCell::new(),
            target_exists: OnceCell::new(),
            merge_status: OnceCell::new(),
        }
    }

    fn project_path(&self) -> String {
        format!("{}/{}", self.project.owner, self.project.name)
    }

    async fn status(&self, request: &ApiRequest) -> Result<&reviews::Status> {
        self.status
            .get_or_try_init(|| async {
                self.row
                    .status(&request.app, &self.repo)
                    .await
                    .map_err(graphql_error)
            })
            .await
    }

    async fn approval_users(&self, request: &ApiRequest) -> Result<&[(i64, String)]> {
        let value = self
            .approvals
            .get_or_try_init(|| async {
                let status = self.status(request).await?;
                let mut db = request
                    .app
                    .db
                    .acquire()
                    .await
                    .map_err(internal)
                    .map_err(graphql_error)?;
                let (votes, _) = approvals::votes(
                    &mut db,
                    self.row.id,
                    status.revisions.as_ref().map(|refs| refs.head.as_str()),
                    self.row.historical,
                    &request.actor,
                )
                .await
                .map_err(graphql_error)?;
                Ok::<_, async_graphql::Error>(
                    votes
                        .iter()
                        .filter_map(|vote| {
                            Some((
                                vote["user"]["id"].as_i64()?,
                                vote["user"]["username"].as_str()?.to_owned(),
                            ))
                        })
                        .collect(),
                )
            })
            .await?;
        Ok(value)
    }

    async fn discussion_counts(&self, request: &ApiRequest) -> Result<(i32, i32)> {
        self.discussion_counts.get_or_try_init(|| async {
            sqlx::query_as(
                "SELECT count(*)::int,count(resolved_at)::int FROM review_threads WHERE review_id=$1",
            ).bind(self.row.id).fetch_one(&request.app.db).await.map_err(internal).map_err(graphql_error)
        }).await.copied()
    }

    async fn vote_counts(&self, request: &ApiRequest) -> Result<(i32, i32)> {
        self.votes
            .get_or_try_init(|| async {
                sqlx::query_as(
                    "SELECT count(*) FILTER(WHERE name='thumbsup')::int,
                        count(*) FILTER(WHERE name='thumbsdown')::int
                 FROM review_awards WHERE review_id=$1",
                )
                .bind(self.row.api_id)
                .fetch_one(&request.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)
            })
            .await
            .copied()
    }

    async fn source_project(&self, request: &ApiRequest) -> Result<Option<Project>> {
        let Some(id) = self.row.source_api_id else {
            return Ok(Some(self.project.clone()));
        };
        match find_from(
            &request.app,
            &request.actor,
            &id.to_string(),
            READABLE_PROJECTS,
        )
        .await
        {
            Ok(project) => Ok(Some(project)),
            Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => {
                Ok(None)
            }
            Err(error) => Err(graphql_error(error)),
        }
    }

    async fn target_exists(&self) -> Result<bool> {
        self.target_exists
            .get_or_try_init(|| async {
                let branch = format!("refs/heads/{}", self.row.target_branch);
                reviews::object(&self.repo, &branch)
                    .await
                    .map(|object| object.is_some())
                    .map_err(graphql_error)
            })
            .await
            .copied()
    }

    async fn merge_status(&self, request: &ApiRequest) -> Result<&'static str> {
        self.merge_status
            .get_or_try_init(|| async {
                reviews::mergeability_for(&request.app, &self.repo, self.row.id)
                    .await
                    .map(|result| result.0.detailed_status())
                    .map_err(graphql_error)
            })
            .await
            .copied()
    }

    pub(in crate::v4::graphql) fn project_id(&self) -> uuid::Uuid {
        self.project.id
    }

    pub(in crate::v4::graphql) async fn review_user(
        &self,
        ctx: &Context<'_>,
        id: i64,
        username: &str,
        name: String,
    ) -> Result<PipelineUser> {
        let request = ctx.data::<ApiRequest>()?;
        let mut user = PipelineUser::account(&request.app, id, username.to_owned(), name);
        let fields = ctx.look_ahead();
        if !fields.field("mergeRequestInteraction").exists()
            && !fields
                .field("nodes")
                .field("mergeRequestInteraction")
                .exists()
        {
            return Ok(user);
        }
        let approved = self
            .approval_users(request)
            .await?
            .iter()
            .any(|(user_id, _)| *user_id == id);
        let (review_state, updated_at) = if self.row.reviewer_id == Some(id) {
            let head = self
                .status(request)
                .await?
                .revisions
                .as_ref()
                .map(|refs| refs.head.as_str());
            let review: Option<(bool, chrono::DateTime<chrono::Utc>)> = sqlx::query_as(
                "SELECT coalesce(v.unapproved_sha=$4,false),greatest(v.created_at,a.approved_at)
                     FROM review_reviewers v LEFT JOIN review_approvals a
                        ON a.review_id=$5 AND a.username=v.username AND a.head_sha=$4
                     WHERE v.project_id=$1 AND v.review_iid=$2 AND v.username=$3",
            )
            .bind(self.project.id)
            .bind(self.row.iid)
            .bind(username)
            .bind(head)
            .bind(self.row.id)
            .fetch_optional(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
            let state = if approved {
                MergeRequestReviewState::Approved
            } else if review.is_some_and(|(unapproved, _)| unapproved) {
                MergeRequestReviewState::Unapproved
            } else {
                MergeRequestReviewState::Unreviewed
            };
            (Some(state), review.map(|(_, time)| Time::millis(time)))
        } else {
            (None, None)
        };
        let mut can_merge = false;
        let mut can_update = false;
        if !self.row.historical {
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            let role: Option<String> =
                sqlx::query_scalar("SELECT role FROM forge_readable_projects($1) WHERE id=$2")
                    .bind(username)
                    .bind(self.project.id)
                    .fetch_optional(&mut *db)
                    .await
                    .map_err(internal)
                    .map_err(graphql_error)?;
            if let Some(role) = role
                && lifecycle::is_writable(&mut db, self.project.id)
                    .await
                    .map_err(graphql_error)?
            {
                let permission = Permission::from_role(&role).map_err(graphql_error)?;
                let writer = permission >= Permission::Write;
                can_merge = writer
                    && reviews::can_merge(&self.repo, &self.row.target_branch, permission)
                        .map_err(graphql_error)?;
                can_update =
                    writer || (username == self.row.author && self.row.source_api_id.is_some());
            }
        }
        user.merge_request_interaction = Some(UserMergeRequestInteraction {
            can_merge,
            can_update,
            approved,
            review_state,
            updated_at,
        });
        Ok(user)
    }
}

#[Object(name = "MergeRequest")]
impl MergeRequestObject {
    pub(in crate::v4::graphql) async fn name(&self) -> &str {
        &self.row.title
    }

    async fn time_estimate(&self, ctx: &Context<'_>) -> Result<i32> {
        Ok(self.tracking.stats(ctx).await?.time_estimate)
    }

    async fn total_time_spent(&self, ctx: &Context<'_>) -> Result<i32> {
        Ok(self.tracking.stats(ctx).await?.total_time_spent)
    }

    async fn human_time_estimate(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        Ok(self.tracking.stats(ctx).await?.human_time_estimate())
    }

    async fn human_total_time_spent(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        Ok(self.tracking.stats(ctx).await?.human_total_time_spent())
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn timelogs(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        last: Option<i32>,
        before: Option<String>,
    ) -> Result<Logs<Timelog>> {
        self.tracking
            .logs(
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

    async fn id(&self) -> ID {
        ID(format!("gid://gitlab/MergeRequest/{}", self.row.api_id))
    }

    async fn iid(&self) -> String {
        self.row.iid.to_string()
    }

    async fn title(&self) -> &str {
        &self.row.title
    }

    async fn title_html(&self) -> String {
        escape(&self.row.title)
    }

    async fn web_url(&self, ctx: &Context<'_>) -> Result<String> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(format!(
            "{}{}/-/merge_requests/{}",
            request.app.origin,
            self.project_path(),
            self.row.iid,
        ))
    }

    async fn reference(&self, full: Option<bool>) -> String {
        if full.unwrap_or_default() {
            format!("{}!{}", self.project_path(), self.row.iid)
        } else {
            format!("!{}", self.row.iid)
        }
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn work_item_relations(
        &self,
        ctx: &Context<'_>,
        types: Option<Vec<relations::MergeRequestWorkItemLinkType>>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<relations::Relations> {
        let page = Pagination {
            after,
            before,
            first,
            last,
        };
        relations::list(ctx, self, types.unwrap_or_default(), page).await
    }

    async fn closed_at(&self, ctx: &Context<'_>) -> Result<Option<Time>> {
        let request = ctx.data::<ApiRequest>()?;
        let status = self.status(request).await?;
        if let Some(history) = &status.archive {
            return Ok(history.closed_at.map(Time::millis));
        }
        status
            .closed_at(&self.repo)
            .await
            .map(|time| time.map(Time::millis))
            .map_err(graphql_error)
    }

    async fn state(&self) -> State {
        self.state
    }

    async fn created_at(&self) -> Time {
        Time::millis(self.row.created_at)
    }

    async fn updated_at(&self) -> Time {
        Time::millis(self.row.updated_at)
    }

    async fn merged_at(&self, ctx: &Context<'_>) -> Result<Option<Time>> {
        if self.row.historical || self.state != State::Merged {
            return Ok(self.row.historical_merged_at.map(Time::millis));
        }
        let request = ctx.data::<ApiRequest>()?;
        sqlx::query_scalar(
            "SELECT created_at FROM review_activity WHERE review_id=$1 AND action='accepted'",
        )
        .bind(self.row.id)
        .fetch_optional(&request.app.db)
        .await
        .map(|date| date.map(Time::millis))
        .map_err(internal)
        .map_err(graphql_error)
    }

    async fn prepared_at(&self) -> Option<Time> {
        (!self.row.historical).then_some(Time::millis(self.row.created_at))
    }

    async fn diff_stats_summary(&self, ctx: &Context<'_>) -> Result<Option<DiffStatsSummary>> {
        let request = ctx.data::<ApiRequest>()?;
        let status = self.status(request).await?;
        let bytes = match review_changes::review_diff(&request.app, &self.repo, self.row.id, status)
            .await
        {
            Ok(bytes) => bytes,
            Err(error) if error.0 == StatusCode::CONFLICT => return Ok(None),
            Err(error) => return Err(graphql_error(error)),
        };
        let (_, total) = review_changes::diff_page(&bytes, &Page { number: 1, size: 0 }, false)
            .map_err(graphql_error)?;
        let file_count = i32::try_from(total)
            .map_err(internal)
            .map_err(graphql_error)?;
        let (additions, deletions) =
            review_changes::changed_lines(&bytes).map_err(graphql_error)?;
        Ok(Some(DiffStatsSummary {
            file_count,
            additions: additions as i32,
            deletions: deletions as i32,
        }))
    }

    async fn draft(&self) -> bool {
        self.row.draft
    }

    async fn auto_merge_enabled(&self) -> bool {
        self.row.auto_merge_enabled()
    }

    async fn preparing(&self) -> bool {
        false
    }

    async fn merge_error(&self) -> Option<String> {
        None
    }

    async fn should_remove_source_branch(&self) -> bool {
        false
    }

    async fn force_remove_source_branch(&self) -> bool {
        self.row.remove_source_branch
    }

    async fn default_merge_commit_message(&self) -> String {
        self.row
            .default_merge_commit_message(&self.project_path(), false)
    }

    async fn default_squash_commit_message(&self) -> &str {
        &self.row.title
    }

    async fn squash(&self) -> bool {
        self.row.squash
    }

    async fn squash_on_merge(&self) -> bool {
        self.project.squash_option.effective(self.row.squash)
    }

    async fn squash_read_only(&self) -> bool {
        use crate::squash::Policy;
        matches!(self.project.squash_option, Policy::Always | Policy::Never)
    }

    async fn supports_lock_on_merge(&self) -> bool {
        false
    }

    async fn diff_head_sha(&self, ctx: &Context<'_>) -> Result<Option<&str>> {
        let status = self.status(ctx.data::<ApiRequest>()?).await?;
        Ok(status.revisions.as_ref().map(|refs| refs.head.as_str()))
    }

    async fn mergeability_checks(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Vec<MergeRequestMergeabilityCheck>> {
        use MergeabilityCheckIdentifier as Check;
        use MergeabilityCheckStatus as Status;
        let status = self.merge_status(ctx.data::<ApiRequest>()?).await?;
        let result = |identifier, status| MergeRequestMergeabilityCheck { identifier, status };
        let mut checks = vec![
            result(
                Check::NotOpen,
                if self.state == State::Opened {
                    Status::Success
                } else {
                    Status::Failed
                },
            ),
            result(
                Check::DraftStatus,
                if self.row.draft {
                    Status::Failed
                } else {
                    Status::Success
                },
            ),
            result(Check::CiMustPass, Status::Inactive),
        ];
        if !self.project.require_resolved_discussions {
            checks.push(result(Check::DiscussionsNotResolved, Status::Inactive));
        }
        match status {
            "commits_status" => checks.push(result(Check::CommitsStatus, Status::Failed)),
            "discussions_not_resolved" => {
                checks.push(result(Check::DiscussionsNotResolved, Status::Failed))
            }
            "conflict" => checks.push(result(Check::Conflict, Status::Failed)),
            "need_rebase" => checks.push(result(Check::NeedRebase, Status::Failed)),
            "mergeable" => checks.push(result(Check::Conflict, Status::Success)),
            "unchecked" => checks.push(result(Check::Conflict, Status::Checking)),
            _ => {}
        }
        Ok(checks)
    }

    async fn commits_without_merge_commits(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Option<CommitConnection>> {
        let request = ctx.data::<ApiRequest>()?;
        let status = self.status(request).await?;
        let commits = if let Some(history) = &status.archive {
            if !history.has_commits {
                return Ok(None);
            }
            archived_reviews::commits(&request.app.db, self.row.id).await
        } else if let Some(revisions) = &status.revisions {
            refs::range_commits(&self.repo, &revisions.base, &revisions.head).await
        } else {
            return Ok(None);
        }
        .map_err(graphql_error)?;
        let path = format!("/{}", self.project_path());
        let nodes = commits
            .iter()
            .rev()
            .filter_map(|row| {
                if row["parent_ids"]
                    .as_array()
                    .is_some_and(|parents| parents.len() > 1)
                {
                    return None;
                }
                Commit::from_metadata(row["id"].as_str()?, self.project.id, &path, row)
            })
            .collect();
        Ok(Some(CommitConnection::complete(nodes)))
    }

    async fn web_path(&self) -> String {
        format!("/{}/-/merge_requests/{}", self.project_path(), self.row.iid)
    }

    async fn project(&self) -> ProjectObject {
        ProjectObject::with_repo(self.project.clone(), Arc::clone(&self.repo))
    }

    async fn hidden(&self) -> bool {
        false
    }

    async fn author(&self, ctx: &Context<'_>) -> Result<PipelineUser> {
        let request = ctx.data::<ApiRequest>()?;
        let name: String = sqlx::query_scalar(
            "SELECT coalesce(display_name, username) FROM accounts WHERE api_id=$1",
        )
        .bind(self.row.author_id)
        .fetch_one(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        self.review_user(ctx, self.row.author_id, &self.row.author, name)
            .await
    }

    async fn assignees(&self, ctx: &Context<'_>) -> Result<MergeRequestAssigneeConnection> {
        let nodes = if let Some((id, username)) =
            self.row.assignee_id.zip(self.row.assignee_name.as_ref())
        {
            let name = self.row.assignee_display_name.as_ref().unwrap_or(username);
            vec![self.review_user(ctx, id, username, name.clone()).await?]
        } else {
            Vec::new()
        };
        Ok(MergeRequestAssigneeConnection { nodes })
    }

    async fn reviewers(&self, ctx: &Context<'_>) -> Result<MergeRequestReviewerConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let nodes = if let Some((id, username)) =
            self.row.reviewer_id.zip(self.row.reviewer_name.as_ref())
        {
            let name: String = sqlx::query_scalar(
                "SELECT coalesce(display_name, username) FROM accounts WHERE api_id=$1",
            )
            .bind(id)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
            vec![self.review_user(ctx, id, username, name).await?]
        } else {
            vec![]
        };
        Ok(MergeRequestReviewerConnection { nodes })
    }

    async fn labels(&self, ctx: &Context<'_>) -> Result<LabelConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let labels: Vec<StoredLabel> = sqlx::query_as(
            "SELECT l.id,l.group_id,l.name,l.color,l.description,l.archived
             FROM review_labels x JOIN project_labels l ON l.id=x.label_id
             WHERE x.project_id=$1 AND x.review_iid=$2 AND forge_planning_scope(x.project_id,l.project_id,l.group_id)
             ORDER BY l.name,l.id",
        ).bind(self.project.id).bind(self.row.iid).fetch_all(&request.app.db).await.map_err(internal).map_err(graphql_error)?;
        Ok(assigned_labels(
            labels.into_iter().map(LabelObject::from).collect(),
        ))
    }

    async fn milestone(&self) -> Option<CardMilestone> {
        self.row
            .milestone
            .as_ref()
            .and_then(|data| CardMilestone::from_data(&self.project_path(), data))
    }

    async fn head_pipeline(&self, ctx: &Context<'_>) -> Result<Option<Pipeline>> {
        let request = ctx.data::<ApiRequest>()?;
        let Some(head) = self
            .status(request)
            .await?
            .revisions
            .as_ref()
            .map(|refs| &refs.head)
        else {
            return Ok(None);
        };
        let projects = merge_requests::pipeline_projects(
            &request.app,
            &request.actor,
            &self.project,
            &self.row,
        )
        .await
        .map_err(graphql_error)?;
        let selected = merge_requests::find_head_pipeline(&request.app, &projects, &self.row, head)
            .await
            .map_err(graphql_error)?;
        if let Some((project_id, _, iid)) = selected
            && let Some(project) = projects.iter().find(|project| project.id == project_id)
        {
            return super::super::pipeline_needs::pipeline_for(
                request,
                project,
                iid,
                &ctx.look_ahead(),
                true,
            )
            .await;
        }
        Ok(None)
    }

    async fn source_branch(&self) -> &str {
        &self.row.source_branch
    }

    async fn pipelines(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
        ids: Option<Vec<ID>>,
    ) -> Result<PipelineConnection> {
        let status = self.status(ctx.data::<ApiRequest>()?).await?;
        pipeline_tab::list(
            ctx,
            &self.project,
            &self.row,
            status,
            Pagination {
                first,
                last,
                after: after.filter(|value| !value.is_empty()),
                before: before.filter(|value| !value.is_empty()),
            },
            ids,
        )
        .await
    }

    async fn pipeline_creation_requests(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Vec<pipeline_tab::PipelineCreationRequest>> {
        pipeline_tab::creation_requests(ctx, &self.project, &self.row).await
    }

    async fn should_be_rebased(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(self.merge_status(ctx.data::<ApiRequest>()?).await? == "need_rebase")
    }

    async fn source_branch_protected(&self, ctx: &Context<'_>) -> Result<bool> {
        let request = ctx.data::<ApiRequest>()?;
        let Some(source) = self.source_project(request).await? else {
            return Ok(false);
        };
        let (_, repo) =
            open_repository(&request.app, request.actor.clone(), source).map_err(graphql_error)?;
        Ok(crate::protection::branches::Policy::load(&repo.path)
            .map_err(internal)
            .map_err(graphql_error)?
            .matches(self.row.source_branch.as_bytes()))
    }

    async fn target_branch(&self) -> &str {
        &self.row.target_branch
    }

    async fn target_branch_path(&self) -> Result<Option<String>> {
        if !self.target_exists().await? {
            return Ok(None);
        }
        let mut url = self
            .repo
            .project_url
            .clone()
            .ok_or_else(|| graphql_error(internal("missing repository URL")))?;
        url.path_segments_mut()
            .map_err(|_| graphql_error(internal("invalid repository URL")))?
            .extend(["-", "commits"])
            .extend(self.row.target_branch.split('/'));
        Ok(Some(url.path().to_owned()))
    }

    async fn source_branch_exists(&self, ctx: &Context<'_>) -> Result<bool> {
        let request = ctx.data::<ApiRequest>()?;
        let branch = format!("refs/heads/{}", self.row.source_branch);
        let Some(source) = self.source_project(request).await? else {
            return Ok(false);
        };
        if source.id == self.project.id {
            return Ok(reviews::object(&self.repo, &branch)
                .await
                .map_err(graphql_error)?
                .is_some());
        }
        let (_, source_repo) =
            open_repository(&request.app, request.actor.clone(), source).map_err(graphql_error)?;
        Ok(reviews::object(&source_repo, &branch)
            .await
            .map_err(graphql_error)?
            .is_some())
    }

    async fn target_branch_exists(&self) -> Result<bool> {
        self.target_exists().await
    }

    async fn conflicts(&self, ctx: &Context<'_>) -> Result<bool> {
        if self.state != State::Opened {
            return Ok(false);
        }
        let request = ctx.data::<ApiRequest>()?;
        Ok(self.merge_status(request).await? == "conflict")
    }

    async fn commit_count(&self, ctx: &Context<'_>) -> Result<Option<i32>> {
        let request = ctx.data::<ApiRequest>()?;
        let status = self.status(request).await?;
        if let Some(history) = &status.archive {
            if !history.has_commits {
                return Ok(None);
            }
            let commits = archived_reviews::commits(&request.app.db, self.row.id)
                .await
                .map_err(graphql_error)?;
            return Ok(Some(commits.len() as i32));
        }
        let Some(refs) = &status.revisions else {
            return Ok(None);
        };
        let range = format!("{}..{}", refs.base, refs.head);
        let count = self
            .repo
            .read(&["rev-list", "--count", &range, "--"], 128)
            .await
            .map_err(graphql_error)?;
        std::str::from_utf8(&count)
            .map_err(internal)
            .map_err(graphql_error)?
            .trim()
            .parse()
            .map(Some)
            .map_err(internal)
            .map_err(graphql_error)
    }

    async fn task_completion_status(&self) -> TaskCompletionStatus {
        TaskCompletionStatus::from_description(&self.row.description)
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn notes(
        &self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<NoteConnection> {
        let page = Pagination {
            after,
            before,
            first,
            last,
        };
        merge_request::list(ctx.data::<ApiRequest>()?, &self.project, &self.row, page).await
    }

    async fn mergeable_discussions_state(&self, ctx: &Context<'_>) -> Result<bool> {
        let request = ctx.data::<ApiRequest>()?;
        let blocked = crate::discussion_policy::blocked(&request.app.db, self.row.id)
            .await
            .map_err(graphql_error)?;
        Ok(!blocked)
    }

    async fn resolvable_discussions_count(&self, ctx: &Context<'_>) -> Result<i32> {
        self.discussion_counts(ctx.data::<ApiRequest>()?)
            .await
            .map(|(total, _)| total)
    }

    async fn resolved_discussions_count(&self, ctx: &Context<'_>) -> Result<i32> {
        self.discussion_counts(ctx.data::<ApiRequest>()?)
            .await
            .map(|(_, resolved)| resolved)
    }

    async fn upvotes(&self, ctx: &Context<'_>) -> Result<i32> {
        self.vote_counts(ctx.data::<ApiRequest>()?)
            .await
            .map(|(up, _)| up)
    }

    async fn downvotes(&self, ctx: &Context<'_>) -> Result<i32> {
        self.vote_counts(ctx.data::<ApiRequest>()?)
            .await
            .map(|(_, down)| down)
    }

    async fn approved(&self, ctx: &Context<'_>) -> Result<bool> {
        self.approval_users(ctx.data::<ApiRequest>()?)
            .await
            .map(|ids| !ids.is_empty())
    }

    async fn approved_by(&self, ctx: &Context<'_>) -> Result<ApprovalUserConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let approvals = self.approval_users(request).await?;
        let nodes = approvals
            .iter()
            .map(|(id, username)| {
                PipelineUser::account(&request.app, *id, username.clone(), username.clone())
            })
            .collect();
        Ok(ApprovalUserConnection { nodes })
    }

    async fn user_permissions(&self, ctx: &Context<'_>) -> Result<MergeRequestPermissions> {
        let request = ctx.data::<ApiRequest>()?;
        let mut permissions = MergeRequestPermissions {
            can_approve: false,
            can_merge: false,
            admin_merge_request: false,
            update_merge_request: false,
            remove_source_branch: false,
            push_to_source_branch: false,
        };
        if request.actor.is_empty() || self.row.historical {
            return Ok(permissions);
        }
        let writable = {
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            lifecycle::is_writable(&mut db, self.project.id)
                .await
                .map_err(graphql_error)?
        };
        if !writable {
            return Ok(permissions);
        }
        let writer = self.repo.permission >= Permission::Write;
        let author = self.row.author == request.actor;
        let assigned = self.row.assignee_name.as_deref() == Some(request.actor.as_str());
        permissions.admin_merge_request = writer;
        permissions.update_merge_request = writer || (author && self.row.source_api_id.is_some());
        permissions.can_merge = writer
            && reviews::can_merge(&self.repo, &self.row.target_branch, self.repo.permission)
                .map_err(graphql_error)?;
        permissions.remove_source_branch = permissions.can_merge
            && self.row.source_api_id.is_none()
            && crate::protection::may_remove_source(&self.repo.path, &self.row.source_branch)
                .map_err(internal)
                .map_err(graphql_error)?;
        if ctx.look_ahead().field("pushToSourceBranch").exists()
            && let Some(source) = self.source_project(request).await?
        {
            let (source, repo) = open_repository(&request.app, request.actor.clone(), source)
                .map_err(graphql_error)?;
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            permissions.push_to_source_branch = repo.permission >= Permission::Write
                && lifecycle::is_writable(&mut db, source.id)
                    .await
                    .map_err(graphql_error)?
                && crate::protection::branches::Policy::load(&repo.path)
                    .map_err(internal)
                    .map_err(graphql_error)?
                    .can_push(self.row.source_branch.as_bytes(), repo.permission.level());
        }
        permissions.can_approve = self.state == State::Opened
            && (writer || author || assigned)
            && self.status(request).await?.revisions.is_some()
            && !self
                .approval_users(request)
                .await?
                .iter()
                .any(|(_, username)| username == &request.actor);
        Ok(permissions)
    }

    async fn allows_multiple_reviewers(&self) -> bool {
        false
    }

    async fn participants(&self, ctx: &Context<'_>) -> Result<MergeRequestParticipantConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let mut db = request
            .app
            .db
            .acquire()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        let rows = reviewers::participant_rows(&mut db, self.row.id, 100, 0)
            .await
            .map_err(graphql_error)?;
        let nodes = rows
            .into_iter()
            .map(|(id, username, name)| PipelineUser::account(&request.app, id, username, name))
            .collect();
        Ok(MergeRequestParticipantConnection { nodes })
    }

    #[graphql(complexity = "20 * child_complexity + 1")]
    async fn stack(&self, ctx: &Context<'_>) -> Result<Vec<MergeRequestObject>> {
        if self.state != State::Opened {
            return Ok(Vec::new());
        }
        let request = ctx.data::<ApiRequest>()?;
        let rows = merge_requests::stack_rows(&request.app, &self.repo, &self.project, &self.row)
            .await
            .map_err(graphql_error)?;
        Ok(rows
            .into_iter()
            .map(|row| {
                Self::new(
                    row,
                    self.project.clone(),
                    Arc::clone(&self.repo),
                    State::Opened,
                    None,
                )
            })
            .collect())
    }

    async fn subscribed(&self, ctx: &Context<'_>) -> Result<bool> {
        let request = ctx.data::<ApiRequest>()?;
        crate::v4::notifications::subscribed(
            &request.app.db,
            &request.actor,
            self.project.id,
            crate::v4::metadata::Kind::Review,
            self.row.iid,
        )
        .await
        .map_err(graphql_error)
    }

    async fn current_user_todos(
        &self,
        ctx: &Context<'_>,
        state: Option<TodoState>,
    ) -> Result<TodoConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let rows: Vec<(i64, bool)> = sqlx::query_as(
            "SELECT t.id,t.done_at IS NOT NULL FROM personal_todos t
             JOIN project_access p ON p.id=t.project_id AND p.actor=t.username
             WHERE t.username=$1 AND t.project_id=$2 AND t.review_iid=$3
               AND forge_thread_visible($1,$2,NULL,$3,NULL)
               AND ($4::boolean IS NULL OR (t.done_at IS NOT NULL)=$4)
             ORDER BY t.id DESC LIMIT 100",
        )
        .bind(&request.actor)
        .bind(self.project.id)
        .bind(self.row.iid)
        .bind(state.map(|state| state == TodoState::Done))
        .fetch_all(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        Ok(TodoConnection::new(rows))
    }
}
