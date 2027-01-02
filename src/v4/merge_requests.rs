use super::archived_reviews;
use super::{
    Pagination, Project, bad_request, input::NestedInput, readable_repository, repository,
};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    repository::{LIST_LIMIT, Repo},
    reviews,
};
use axum::{
    Json,
    extract::{FromRequest, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashMap;
use uuid::Uuid;

mod changes_count;

#[derive(Clone, sqlx::FromRow)]
pub(super) struct Row {
    native_opened: bool,
    has_imported_approvals: bool,
    pub(super) historical: bool,
    pub(super) historical_merged_at: Option<DateTime<Utc>>,
    historical_squash_sha: Option<String>,
    historical_merge_sha: Option<String>,
    historical_head: Option<String>,
    retarget_diff_refs: Option<Value>,
    pub(super) squash: bool,
    pub(super) remove_source_branch: bool,
    pub(super) draft: bool,
    pub(super) milestone: Option<Value>,
    labels: Vec<String>,
    pub(super) assignee_id: Option<i64>,
    pub(super) assignee_name: Option<String>,
    pub(super) assignee_display_name: Option<String>,
    pub(super) reviewer_name: Option<String>,
    pub(super) reviewer_id: Option<i64>,
    pub(super) id: Uuid,
    pub(super) api_id: i64,
    pub(super) iid: i64,
    pub(super) title: String,
    pub(super) description: String,
    description_is_null: bool,
    pub(super) author: String,
    pub(super) author_id: i64,
    author_bot: bool,
    time_estimate: i32,
    total_time_spent: i32,
    user_notes_count: i64,
    upvotes: i64,
    downvotes: i64,
    pub(super) source_api_id: Option<i64>,
    pub(super) source_branch: String,
    pub(super) target_branch: String,
    pub(super) created_at: DateTime<Utc>,
    pub(super) updated_at: DateTime<Utc>,
    project_id: Uuid,
}
const FROM: &str = "FROM review_details r JOIN reviews timestamps ON timestamps.id=r.id LEFT JOIN gitlab_review_history h ON h.review_id=r.id
    LEFT JOIN accounts assignee_user ON assignee_user.api_id=r.assignee_id
    LEFT JOIN review_reviewers reviewer ON reviewer.project_id=r.project_id AND reviewer.review_iid=r.iid
    LEFT JOIN accounts reviewer_user ON reviewer_user.username=reviewer.username
        AND EXISTS(SELECT FROM forge_readable_projects(reviewer.username) visible WHERE visible.id=r.project_id)";
const COLUMNS: &str = "EXISTS(SELECT FROM review_activity a WHERE a.review_id=r.id AND a.action='opened') AS native_opened,
    EXISTS(SELECT FROM gitlab_review_approvals a WHERE a.review_id=r.id) AS has_imported_approvals,(SELECT p.api_id FROM review_sources s JOIN forge_projects p ON p.id=s.source_project_id WHERE s.review_id=r.id) AS source_api_id, h.review_id IS NOT NULL AS historical,
    h.squash_sha AS historical_squash_sha,h.merge_sha AS historical_merge_sha,h.head_sha AS historical_head,h.merged_at AS historical_merged_at,timestamps.retarget_diff_refs,r.remove_source_branch,r.squash,forge_ready_title(r.title)<>r.title AS draft,r.id,r.api_id,r.iid,r.title,r.description,r.author,r.author_id,r.source_branch,r.target_branch,r.created_at,timestamps.updated_at,r.milestone,r.labels,r.assignee_id,r.assignee_name,assignee_user.display_name AS assignee_display_name,
    (SELECT resource_bot FROM accounts WHERE api_id=r.author_id) AS author_bot,
    timestamps.time_estimate,timestamps.description_is_null,
    (SELECT coalesce(sum(t.time_spent),0)::int FROM timelogs t WHERE t.review_id=r.id) AS total_time_spent,
    (SELECT count(*) FROM review_comments WHERE review_id=r.id) AS user_notes_count,
    (SELECT count(*) FROM review_awards WHERE review_id=r.api_id AND name='thumbsup') AS upvotes,
    (SELECT count(*) FROM review_awards WHERE review_id=r.api_id AND name='thumbsdown') AS downvotes,
    reviewer_user.username AS reviewer_name,reviewer_user.api_id AS reviewer_id,r.project_id";
impl Row {
    // A source record denotes a fork even after detachment. Its branch is
    // outside the target project's merge transaction, so no choice is recorded.
    fn native_source_removal(&self, merged: bool, requested: bool) -> Value {
        if merged && self.source_api_id.is_none() {
            Value::Bool(requested)
        } else {
            Value::Null
        }
    }

    pub(super) fn default_merge_commit_message(
        &self,
        path: &str,
        include_description: bool,
    ) -> String {
        let description = if include_description && !self.description.is_empty() {
            format!("{}\n\n", self.description)
        } else {
            String::new()
        };
        format!(
            "Merge branch '{}' into '{}'\n\n{}\n\n{description}See merge request {path}!{}",
            self.source_branch, self.target_branch, self.title, self.iid,
        )
    }

    // No auto-merge strategy is enabled. Scheduling requests are rejected and
    // the importer skips open merge requests that already have a scheduled merge.
    pub(super) fn auto_merge_enabled(&self) -> bool {
        false
    }

    pub(super) fn json(&self, app: &App, project: &Project, state: &str) -> Value {
        let url = format!(
            "{}{}/{}/-/merge_requests/{}",
            app.origin, project.owner, project.name, self.iid
        );
        let assignee = self
            .assignee_id
            .zip(self.assignee_name.as_deref())
            .map(|(id, username)| {
                let mut user = super::profiles::basic(app, id, username);
                user["name"] = json!(self.assignee_display_name.as_deref().unwrap_or(username));
                user
            });
        let reviewers = self
            .reviewer_id
            .zip(self.reviewer_name.as_ref())
            .map(|(id, name)| super::profiles::basic(app, id, name));
        let mut body = json!({
            "time_stats":super::graphql::time_tracking::Stats::totals(self.time_estimate, self.total_time_spent),
            "user_notes_count":self.user_notes_count,"upvotes":self.upvotes,"downvotes":self.downvotes,
            "reviewers":reviewers.iter().collect::<Vec<_>>(),"squash":self.squash,"squash_on_merge":project.squash_option.effective(self.squash),"force_remove_source_branch":self.remove_source_branch,"draft":self.draft,"work_in_progress":self.draft,"labels":self.labels,"assignee":assignee,"assignees":assignee.iter().collect::<Vec<_>>(),"id":self.api_id,"iid":self.iid,"project_id":project.api_id,"source_project_id":self.source_api_id.unwrap_or(project.api_id),
            "target_project_id":project.api_id,"milestone":self.milestone.clone().map(|m|super::milestones::body(app,project,m)),"title":self.title,"description":(!self.description_is_null).then_some(&self.description),
            "source_branch":self.source_branch,"target_branch":self.target_branch,"created_at":self.created_at,"updated_at":self.updated_at,
            "merge_when_pipeline_succeeds":self.auto_merge_enabled(),
            "task_completion_status":super::graphql::TaskCompletionStatus::from_description(&self.description),
            "author":super::profiles::basic(app,self.author_id,&self.author),"state":state,"web_url":url});
        // Only native creation records this event. An open import can lack an archive.
        if self.native_opened && !self.historical {
            body["discussion_locked"] = Value::Null;
            body["imported"] = json!(false);
            body["imported_from"] = json!("none");
            body["merge_after"] = Value::Null;
        }
        body
    }
    async fn accepted_by(
        &self,
        app: &App,
        project: &Project,
        repo: &Repo,
    ) -> WebResult<Option<(DateTime<Utc>, Value)>> {
        // Match the visibility rules for a resource bot that created a membership.
        type Event = (
            DateTime<Utc>,
            i64,
            String,
            String,
            Option<String>,
            bool,
            bool,
        );
        let event: Option<Event> = sqlx::query_as(&format!(
            "SELECT a.created_at,u.api_id,u.username,
                    CASE WHEN u.resource_bot AND NOT EXISTS (
                        SELECT FROM resource_token_bots b LEFT JOIN namespaces n ON n.id=b.namespace_id
                        WHERE b.username=u.username AND (b.project_id=$2 OR n.visibility='public'
                            OR (n.visibility='internal' AND forge_can_read_internal($3))
                            OR EXISTS(SELECT FROM namespace_membership h
                                      WHERE h.namespace_id=n.id AND h.actor=$3))
                    ) THEN '****' ELSE coalesce(u.display_name,u.username) END,
                    CASE WHEN NOT u.resource_bot THEN {} END,u.blocked,
                    coalesce(u.login_locked_until>statement_timestamp(),false)
             FROM review_activity a JOIN accounts u ON u.username=a.actor
             WHERE a.review_id=$1 AND a.action='accepted'",
            super::profiles::PUBLIC_EMAIL
        ))
        .bind(self.id)
        .bind(project.id)
        .bind(&repo.actor)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?;
        Ok(
            event.map(|(at, id, username, name, email, blocked, locked)| {
                let mut user =
                    super::profiles::public_account(app, id, &username, name, email, blocked);
                user["locked"] = Value::Bool(locked);
                (at, user)
            }),
        )
    }
    async fn detail(&self, app: &App, project: &Project, repo: &Repo) -> WebResult<Json<Value>> {
        let status = self.status(app, repo).await?;
        let Json(mut body) = self
            .render_detail(app, project, repo, &status, true)
            .await?;
        // This is the access of the viewer to the target branch, even for a closed MR.
        let can_merge = !repo.actor.is_empty()
            && !self.historical
            && repo.permission >= crate::access::Permission::Write
            && reviews::can_merge(repo, &self.target_branch, repo.permission)?
            && sqlx::query_scalar::<_, bool>(
                "SELECT NOT archived AND deletion_marked_at IS NULL
                    AND NOT forge_group_archived(namespace_id)
                    AND NOT forge_group_pending_deletion(namespace_id)
                 FROM forge_projects WHERE id=$1",
            )
            .bind(project.id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
        if status.archive.is_none() {
            // The merge endpoint loads its row before publishing. Read the accepted
            // event after settlement, as for the GraphQL mergedAt field.
            let accepted = if status.state == "merged" {
                self.accepted_by(app, project, repo).await?
            } else {
                None
            };
            let merged_at = accepted.as_ref().map(|(at, _)| *at);
            // An open import need not have an archive or a local creator event.
            // There is no separate scheduled merge user on a native request.
            if self.native_opened || accepted.is_some() {
                let actor = accepted.map_or(Value::Null, |(_, user)| user);
                body["merged_by"] = actor.clone();
                body["merge_user"] = actor;
            }
            let stamp = merged_at.map(|t| t.to_rfc3339_opts(SecondsFormat::Millis, true));
            body["merged_at"] = json!(stamp);
        }
        body["user"] = json!({"can_merge":can_merge});
        // Reporter and higher can read pipeline metadata even when internal CI
        // is disabled. A missing pipeline must not change who can read an object.
        if body.get("head_pipeline").is_none()
            && self.native_opened
            && !self.historical
            && self.source_api_id.is_none_or(|id| id == project.api_id)
            && !repo.actor.is_empty()
            && project.code_visible()
            && project
                .direct_level
                .max(project.group_level)
                .is_some_and(|level| level >= 20)
        {
            body["head_pipeline"] = Value::Null;
        }
        Ok(Json(body))
    }
    pub(super) async fn status(&self, app: &App, repo: &Repo) -> WebResult<reviews::Status> {
        reviews::status(
            &app.db,
            repo,
            self.id,
            &self.source_branch,
            &self.target_branch,
        )
        .await
    }
    async fn latest_closer(
        &self,
        app: &App,
        anonymous: bool,
        imported_event: Option<i64>,
    ) -> WebResult<Value> {
        // The last state event, not the last close, determines whether the actor still applies.
        type Actor = (i64, String, String, Option<String>, bool, bool);
        let actor: Option<Actor> = sqlx::query_as(&format!(
            "SELECT u.api_id,u.username,
                    CASE WHEN u.resource_bot AND $2 THEN '****' ELSE coalesce(u.display_name,u.username) END,
                    {} AS public_email,u.blocked,
                    coalesce(u.login_locked_until>statement_timestamp(),false)
             FROM (SELECT author,action FROM resource_events
                   WHERE review_id=$1 AND kind='state' AND ($3::bigint IS NULL OR id=$3)
                   ORDER BY id DESC LIMIT 1) e
             JOIN accounts u ON u.username=e.author WHERE e.action='closed'",
            super::profiles::PUBLIC_EMAIL
        ))
        .bind(self.api_id)
        .bind(anonymous)
        .bind(imported_event)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?;
        let Some((id, username, name, email, blocked, locked)) = actor else {
            return Ok(Value::Null);
        };
        let mut user = super::profiles::public_account(app, id, &username, name, email, blocked);
        user["locked"] = Value::Bool(locked);
        Ok(user)
    }

    pub(super) async fn detail_at(
        &self,
        app: &App,
        project: &Project,
        repo: &Repo,
        status: &reviews::Status,
    ) -> WebResult<Json<Value>> {
        self.render_detail(app, project, repo, status, false).await
    }
    async fn render_detail(
        &self,
        app: &App,
        project: &Project,
        repo: &Repo,
        status: &reviews::Status,
        include_count: bool,
    ) -> WebResult<Json<Value>> {
        let mut body = self.json(
            app,
            project,
            if status.state == "open" {
                "opened"
            } else {
                status.state
            },
        );
        self.add_references(&mut body, project, None);
        body["author"]["bot"] = json!(self.author_bot);
        let imported_event = status
            .archive
            .as_ref()
            .and_then(|history| history.closure_event_id);
        if (self.native_opened && status.archive.is_none()) || imported_event.is_some() {
            body["closed_by"] = if status.state == "closed" {
                self.latest_closer(app, repo.actor.is_empty(), imported_event)
                    .await?
            } else {
                Value::Null
            };
        }
        body["subscribed"] = json!(
            super::notifications::subscribed(
                &app.db,
                &repo.actor,
                project.id,
                super::metadata::Kind::Review,
                self.iid
            )
            .await?
        );
        if self.has_imported_approvals {
            body["has_imported_approvals"] = json!(true);
        }
        // GitCrab validates branches and publishes the source snapshot before returning
        // from a native creation. Imported history can lack its original preparation time.
        if !self.historical {
            body["prepared_at"] = json!(self.created_at);
        }
        body["sha"] = json!(status.revisions.as_ref().map(|r| &r.head));
        body["merge_commit_sha"] = json!(status.merge_sha);
        if status.archive.is_none() {
            let squashed = status.strategy == Some(reviews::Strategy::Squash);
            if status.state == "merged" {
                body["squash"] = json!(squashed);
                body["squash_on_merge"] = json!(squashed);
            }
            body["squash_commit_sha"] = json!(status.squash_sha);
        }
        let Json(check) = reviews::mergeability_for(app, repo, self.id).await?;
        let closed_refs = self.retarget_diff_refs.as_ref().filter(|_| {
            status.state == "closed" && status.archive.is_none() && self.source_api_id.is_none()
        });
        let merge_status = check.public_merge_status(repo, closed_refs).await?;
        body["detailed_merge_status"] = json!(check.detailed_status());
        body["merge_status"] = json!(merge_status);
        body["has_conflicts"] = json!(merge_status == "cannot_be_merged");
        body["blocking_discussions_resolved"] =
            json!(!crate::discussion_policy::blocked(&app.db, self.id).await?);
        if let Some(h) = &status.archive {
            body["imported"] = json!(true);
            body["imported_from"] = json!("gitlab");
            body["closed_at"] = json!(h.closed_at);
            body["merged_at"] = json!(h.merged_at);
            body["squash_commit_sha"] = json!(h.squash_sha);
            body["squash_on_merge"] = json!(self.squash || h.squash_sha.is_some());
            body["diff_refs"] =
                json!({"base_sha":h.base_sha,"head_sha":h.head_sha,"start_sha":h.start_sha});
        } else {
            body["closed_at"] = json!(status.closed_at(repo).await?);
            // Fallback refs can refer to an unprepared push. Count only a saved version.
            if include_count {
                body["changes_count"] = Value::Null;
            }
            if let Some(snapshot) = reviews::versions::current(&app.db, self.id, status).await? {
                if include_count {
                    body["changes_count"] = json!(changes_count::get(repo, &snapshot).await);
                }
                body["sha"] = json!(snapshot.head_sha);
                body["diff_refs"] = json!(snapshot);
            } else if let Some(snapshot) = self
                .retarget_diff_refs
                .as_ref()
                .filter(|_| status.state == "closed")
            {
                body["sha"] = snapshot["head_sha"].clone();
                body["diff_refs"] = snapshot.clone();
            } else if let Some(tips) = &status.revisions
                && let Some(base) = super::review_changes::common_ancestor(repo, tips).await?
            {
                body["diff_refs"] =
                    json!({"base_sha":base,"start_sha":tips.base,"head_sha":tips.head});
            } else if let Some(snapshot) = &self.retarget_diff_refs {
                body["diff_refs"] = snapshot.clone();
            }
        }
        // The merge-time choice is optional and distinct from the creation preference.
        // Before a native merge there is no removal receipt to report.
        body["should_remove_source_branch"] = if self.native_opened
            && status.archive.is_none()
            && !self.auto_merge_enabled()
        {
            self.native_source_removal(status.state == "merged", status.source_removed.is_some())
        } else {
            json!(status.source_removed.is_some())
        };
        if let Some(head) = status.revisions.as_ref().map(|refs| &refs.head) {
            let projects = pipeline_projects(app, &repo.actor, project, self).await?;
            let pipeline = find_head_pipeline(app, &projects, self, head).await?;
            if let Some((project, id, _)) = pipeline {
                body["head_pipeline"] = super::pipelines::by_id(app, project, id).await?.0;
            }
        }
        Ok(Json(body))
    }

    // CE passes the group to IssuableReferences only for a group collection.
    // The deprecated reference still uses the target project's short form.
    fn add_references(&self, body: &mut Value, project: &Project, group: Option<i64>) {
        let short = format!("!{}", self.iid);
        let full = format!("{}/{}{short}", project.owner, project.name);
        let relative = match group {
            Some(id) if id == project.namespace_id => format!("{}{short}", project.name),
            Some(_) => full.clone(),
            None => short.clone(),
        };
        body["reference"] = json!(short);
        body["references"] = json!({"short":short, "relative":relative, "full":full});
    }
}
pub(super) async fn find_row(app: &App, project: Uuid, iid: i64) -> WebResult<Row> {
    sqlx::query_as(&format!(
        "SELECT {COLUMNS} {FROM} WHERE r.project_id=$1 AND r.iid=$2"
    ))
    .bind(project)
    .bind(iid)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
pub(super) async fn revision_context(
    app: &App,
    headers: &HeaderMap,
    project_id: &str,
    iid: i64,
) -> WebResult<(Repo, Uuid, reviews::Status)> {
    let (project, repo) = readable_repository(app, headers, project_id).await?;
    revision_context_for_project(app, project.id, repo, iid).await
}

pub(super) async fn revision_context_for_project(
    app: &App,
    project: Uuid,
    repo: Repo,
    iid: i64,
) -> WebResult<(Repo, Uuid, reviews::Status)> {
    let row = find_row(app, project, iid).await?;
    let status = row.status(app, &repo).await?;
    Ok((repo, row.id, status))
}

#[derive(Default, Deserialize)]
pub(super) struct DetailOptions {
    #[serde(default, deserialize_with = "super::boolean")]
    include_rebase_in_progress: bool,
}

pub(super) async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<DetailOptions>,
) -> WebResult<Json<Value>> {
    let actor = super::viewer(&app, &headers).await?;
    let project = match super::readable_project(&app, &actor, &id, true).await {
        Err(error) if actor.is_empty() => return Err(super::project_error(error)),
        result => result?,
    };
    let (project, repo) = super::open_repository(&app, actor, project)?;
    full_detail(&app, &project, &repo, iid, Some(query)).await
}

// Sample the rebase before resolving the diff, so a completed poll sees the
// published version. A title edit preserves an error, but closing or merging
// clears it in CE. Compare the queue time, not the completion time, because
// a job from the previous open period may finish after the review reopens.
async fn full_detail(
    app: &App,
    project: &Project,
    repo: &Repo,
    iid: i64,
    query: Option<DetailOptions>,
) -> WebResult<Json<Value>> {
    #[derive(sqlx::FromRow)]
    struct Detail {
        #[sqlx(flatten)]
        row: Row,
        rebase_pending: bool,
        rebase_failed: bool,
        first_contribution: Option<bool>,
    }

    let detail: Detail = sqlx::query_as(&format!(
        "SELECT {COLUMNS},
            b.review_id IS NOT NULL AND b.completed_at IS NULL AS rebase_pending,
            CASE WHEN b.failed THEN NOT EXISTS(
                SELECT FROM resource_events e WHERE e.review_id=r.api_id AND e.kind='state'
                AND e.action IN ('closed','merged') AND e.created_at>=b.queued_at
            ) ELSE false END AS rebase_failed,
            CASE WHEN $3 THEN NOT EXISTS (
                SELECT FROM reviews prior
                WHERE prior.project_id=r.project_id AND prior.author=r.author AND prior.id<>r.id
                  AND (prior.imported_state='merged' OR EXISTS (
                      SELECT FROM review_activity accepted
                      WHERE accepted.review_id=prior.id AND accepted.action='accepted'))
            ) END AS first_contribution
         {FROM} LEFT JOIN review_rebases b ON b.review_id=r.id
         WHERE r.project_id=$1 AND r.iid=$2"
    ))
    .bind(project.id)
    .bind(iid)
    .bind(query.is_some())
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(super::issues::item_missing)?;
    let Json(mut body) = detail.row.detail(app, project, repo).await?;
    // Only detail GETs request this field. Merged requests use a frozen metric in CE.
    if let Some(first) = detail.first_contribution
        && matches!(body["state"].as_str(), Some("opened" | "closed"))
    {
        body["first_contribution"] = json!(first);
    }
    if query.is_some_and(|options| options.include_rebase_in_progress) {
        body["rebase_in_progress"] = json!(detail.rebase_pending);
    }
    let failed = detail.rebase_failed && body["state"] == "opened";
    body["merge_error"] = json!(failed.then_some("Rebase failed. Please rebase locally."));
    Ok(Json(body))
}

pub(super) async fn locked_review(
    app: &App,
    repo: &Repo,
    row: &Row,
    token: &[u8; 32],
) -> WebResult<(sqlx::Transaction<'static, sqlx::Postgres>, reviews::Review)> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock_shared(&mut tx).await?;
    super::lifecycle::writable(&mut tx, repo.id).await?;
    sqlx::query("SELECT FROM forge_projects WHERE id=$1 AND ready FOR SHARE")
        .bind(repo.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    crate::access::lock_token(&mut tx, &repo.actor, token).await?;
    let role:String=sqlx::query_scalar("SELECT role FROM forge_readable_projects($1)
        WHERE id=$2 AND forge_repository_code_readable(id,$1) AND forge_merge_requests_available(id,$1)")
        .bind(&repo.actor).bind(repo.id).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    if crate::access::Permission::from_role(&role)? < repo.permission {
        return Err(super::issues::forbidden());
    }
    let review = reviews::lock_review(&mut tx, repo.id, row.id).await?;
    Ok((tx, review))
}

pub(super) async fn merge_ref(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let (actor, token) = crate::access::authenticated_v4(&app.db, &headers).await?;
    let (project, repo) = super::repository_for(&app, actor, &id).await?;
    let row = find_row(&app, project.id, iid).await?;
    let status = row.status(&app, &repo).await?;
    let tips = status
        .revisions
        .filter(|_| status.state == "open")
        .ok_or_else(|| bad_request("Merge request is not open or a branch is missing"))?;
    let (tx, review) = locked_review(&app, &repo, &row, &token).await?;
    if row.target_branch != review.target_branch {
        return Err(bad_request("Target branch changed"));
    }
    let id = reviews::preview(&repo, &review, &tips).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(json!({"commit_id":id})))
}

pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (actor, token) = crate::access::authenticated_v4(&app.db, &headers).await?;
    let (project, repo) = super::repository_for(&app, actor, &id).await?;
    let row = find_row(&app, project.id, iid).await?;
    if repo.permission != crate::access::Permission::Manage {
        return Err(super::issues::forbidden());
    }
    // Merge publication takes this same lock before preparing its receipt.
    let _guard = crate::discussion_policy::guard(&repo.path, true).await?;
    let (mut tx, _review) = locked_review(&app, &repo, &row, &token).await?;
    let updated: DateTime<Utc> =
        sqlx::query_scalar("SELECT updated_at FROM reviews WHERE id=$1 FOR UPDATE")
            .bind(row.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    super::require_unmodified_since(&headers, updated)?;
    sqlx::query("DELETE FROM recently_viewed_items WHERE project_id=$1 AND kind='review' AND target_number=$2")
        .bind(repo.id).bind(iid).execute(&mut *tx).await.map_err(internal)?;
    sqlx::query("DELETE FROM reviews WHERE id=$1 AND project_id=$2")
        .bind(row.id)
        .bind(repo.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    // The database owns visibility. Release private retention refs only after
    // commit, so a failed DELETE can never strand a live review without its Git objects.
    if reviews::release_refs(&repo, row.id).await.is_err() {
        eprintln!(
            "Could not release Git refs for removed merge request {}",
            row.id
        );
    }
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn pipelines(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(mut pagination): Query<Pagination>,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let row = find_row(&app, project.id, iid).await?;
    pagination.per_page.get_or_insert_with(|| "15".into());
    let page = pagination.validate()?;
    let response = |rows: Vec<Value>, total: u64| {
        let pages = total.div_ceil(u64::from(page.size));
        let current = u64::from(page.number);
        let previous = (current > 1 && current <= pages).then_some(current - 1);
        page.response_with_navigation(&app.origin, &uri, rows, total, pages, previous)
    };
    let actor = crate::access::identify_v4(&app.db, &headers).await?;
    let projects = pipeline_projects(&app, &actor, &project, &row).await?;
    if projects.is_empty() {
        return response(Vec::new(), 0);
    }
    let project_ids = projects
        .iter()
        .map(|project| project.id)
        .collect::<Vec<_>>();
    let status = row.status(&app, &repo).await?;
    let head = status.revisions.map(|tips| tips.head);
    let fields = super::pipelines::PIPELINE.replace("$1||", "$5||");
    let mut tx = super::issues::snapshot(&app.db).await?;
    let total = row
        .pipeline_count(&mut *tx, &project_ids, head.as_deref())
        .await?;
    let rows: Vec<Value> = sqlx::query_scalar(&format!(
        "SELECT ({fields})-'name' {REVIEW_PIPELINES} ORDER BY c.id DESC LIMIT $6 OFFSET $7",
    ))
    .bind(&project_ids)
    .bind(&row.source_branch)
    .bind(row.id)
    .bind(&head)
    .bind(app.origin.as_str())
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    response(rows, total as u64)
}

impl Row {
    pub(super) async fn pipeline_count<'a>(
        &self,
        db: impl sqlx::Executor<'a, Database = sqlx::Postgres>,
        visible_projects: &[Uuid],
        head: Option<&str>,
    ) -> WebResult<i64> {
        if visible_projects.is_empty() {
            return Ok(0);
        }
        sqlx::query_scalar(&format!("SELECT count(*) {REVIEW_PIPELINES}"))
            .bind(visible_projects)
            .bind(&self.source_branch)
            .bind(self.id)
            .bind(head)
            .fetch_one(db)
            .await
            .map_err(internal)
    }
}

pub(super) const REVIEW_PIPELINES: &str = concat!(
    "FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id
    WHERE c.project_id=ANY($1) AND (c.merge_request_id=$3 OR (
      c.project_id=coalesce((SELECT s.source_project_id FROM review_sources s WHERE s.review_id=$3),
                           (SELECT r.project_id FROM reviews r WHERE r.id=$3))
      AND c.branch=$2 AND NOT c.tag AND c.source NOT IN ('parent_pipeline','merge_request_event')
      AND (c.sha=$4 OR c.sha IN (
        SELECT v.head_commit_sha FROM review_diff_versions v
        LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id
        WHERE v.review_id=$3 ",
    include_str!("../reviews/version_order.sql"),
    " LIMIT 100))))"
);

pub(super) async fn find_head_pipeline(
    app: &App,
    projects: &[Project],
    row: &Row,
    head: &str,
) -> WebResult<Option<(Uuid, i64, i64)>> {
    if projects.is_empty() {
        return Ok(None);
    }
    let ids = projects
        .iter()
        .map(|project| project.id)
        .collect::<Vec<_>>();
    sqlx::query_as(&format!(
        "SELECT c.project_id,c.id,c.iid {REVIEW_PIPELINES}
        AND c.sha=$4 ORDER BY (c.source='merge_request_event') DESC,c.id DESC LIMIT 1"
    ))
    .bind(ids)
    .bind(&row.source_branch)
    .bind(row.id)
    .bind(head)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)
}

pub(super) async fn pipeline_projects(
    app: &App,
    actor: &str,
    project: &Project,
    row: &Row,
) -> WebResult<Vec<Project>> {
    let mut projects = Vec::new();
    if let Some(target) = pipeline_project(app, actor, project.api_id).await? {
        projects.push(target);
    }
    if let Some(source) = row.source_api_id.filter(|source| *source != project.api_id)
        && let Some(source) = pipeline_project(app, actor, source).await?
    {
        projects.push(source);
    }
    Ok(projects)
}

async fn pipeline_project(app: &App, actor: &str, project_id: i64) -> WebResult<Option<Project>> {
    let project =
        match super::issues::Context::member_for(app, actor.to_owned(), &project_id.to_string())
            .await
        {
            Ok(source) => source.project,
            Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => {
                return Ok(None);
            }
            Err(error) => return Err(error),
        };
    match super::ci_visibility::existing_reader(&app.db, &project).await {
        Ok(()) => Ok(Some(project)),
        Err(error) if error.0 == StatusCode::FORBIDDEN => Ok(None),
        Err(error) => Err(error),
    }
}

#[derive(Deserialize)]
pub(super) struct ChangesQuery {
    #[serde(default, deserialize_with = "super::boolean")]
    unidiff: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    access_raw_diffs: bool,
}

pub(super) async fn changes(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<ChangesQuery>,
) -> WebResult<Response> {
    let (project, repo) = repository(&app, &headers, &id).await?;
    let row = find_row(&app, project.id, iid).await?;
    let status = row.status(&app, &repo).await?;
    let Json(mut body) = row.detail_at(&app, &project, &repo, &status).await?;
    let bytes = super::review_changes::review_diff(&app, &repo, row.id, &status).await;
    let page = super::Page {
        number: 1,
        size: if query.access_raw_diffs {
            u32::MAX
        } else {
            1000
        },
    };
    let (items, overflow) = match &bytes {
        Ok(data) => {
            let (items, total) = super::review_changes::diff_page(data, &page, query.unidiff)?;
            (items, total > u64::from(page.size))
        }
        Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) if !query.access_raw_diffs => {
            (Vec::new(), true)
        }
        Err(WebError(code, message)) => return Err(WebError(*code, message)),
    };
    body["changes"] = serde_json::to_value(items).map_err(internal)?;
    body["overflow"] = json!(overflow);
    match super::json::response(&body) {
        Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) if !query.access_raw_diffs => {
            body["changes"] = json!([]);
            body["overflow"] = json!(true);
            super::json::response(&body)
        }
        result => result,
    }
}

pub(super) struct CreateInput(pub(super) reviews::NewReview);
impl<S: Send + Sync> FromRequest<S> for CreateInput {
    type Rejection = Response;

    async fn from_request(request: Request, state: &S) -> Result<Self, Self::Rejection> {
        if super::input::is_form(&request) {
            let NestedInput(input) =
                NestedInput::<reviews::NewReview>::from_request(request, state).await?;
            return Ok(Self(input));
        }
        let Json(input) = Json::<reviews::V4ReviewJson>::from_request(request, state)
            .await
            .map_err(IntoResponse::into_response)?;
        Ok(Self(input.into_review()))
    }
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    CreateInput(input): CreateInput,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (_, repo) = repository(&app, &headers, &id).await?;
    let (_, digest) = crate::access::authenticated_v4(&app.db, &headers).await?;
    let (target, Json(review)) = reviews::submit(&app, &repo, input, &digest).await?;
    let (project, target_repo) = readable_repository(&app, &headers, &target.to_string()).await?;
    Ok((
        StatusCode::CREATED,
        full_detail(&app, &project, &target_repo, review.iid, None).await?,
    ))
}
#[derive(Default, Deserialize)]
pub(super) struct Change {
    #[serde(default, deserialize_with = "super::present")]
    description: Option<Option<String>>,
    #[serde(flatten)]
    options: reviews::ReviewEdit,
    #[serde(flatten)]
    pub(super) metadata: super::metadata::ReviewMetadata,
    state_event: Option<reviews::StateEvent>,
    pub(super) milestone_id: Option<i64>,
    target_branch: Option<String>,
}
pub(crate) enum EditError {
    Retarget(reviews::RetargetError),
    MissingReopenBranches,
    BlankTitle,
    Other(WebError),
}

impl From<WebError> for EditError {
    fn from(error: WebError) -> Self {
        Self::Other(error)
    }
}

impl From<reviews::RetargetError> for EditError {
    fn from(error: reviews::RetargetError) -> Self {
        Self::Retarget(error)
    }
}

impl IntoResponse for EditError {
    fn into_response(self) -> Response {
        use reviews::RetargetError;
        let (status, body) = match self {
            Self::Retarget(RetargetError::InvalidTarget) => (
                StatusCode::BAD_REQUEST,
                json!({"message": {"target_branch": ["is invalid"]}}),
            ),
            Self::Retarget(RetargetError::SameBranch) => (
                StatusCode::UNPROCESSABLE_ENTITY,
                json!({"message": ["You can't use same project/branch for source and target"]}),
            ),
            Self::Retarget(RetargetError::Duplicate(iid)) => (
                StatusCode::CONFLICT,
                json!({"message": [format!(
                    "Another open merge request already exists for this source branch: !{iid}"
                )]}),
            ),
            Self::MissingReopenBranches => (
                StatusCode::UNPROCESSABLE_ENTITY,
                json!({"message": [
                    "Cannot reopen this merge request because the source or target branch no longer exists."
                ]}),
            ),
            Self::BlankTitle => (StatusCode::BAD_REQUEST, json!({"error": "title is empty"})),
            Self::Retarget(RetargetError::Other(error)) | Self::Other(error) => {
                return error.into_response();
            }
        };
        (status, [(header::CACHE_CONTROL, "no-store")], Json(body)).into_response()
    }
}

// The CE title menu sends a Rails wip_event. Use the same authorization,
// validation, transaction and webhooks as a v4 draft change.
pub(crate) async fn draft_event(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, kind, reference)): Path<(String, String, String, String)>,
    OriginalUri(uri): OriginalUri,
) -> Result<Json<Value>, EditError> {
    if kind != "merge_requests" {
        return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Method not allowed").into());
    }
    let iid = reference
        .parse::<i64>()
        .ok()
        .filter(|n| *n > 0)
        .ok_or_else(missing)?;
    let event = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .find(|(key, _)| key == "merge_request[wip_event]")
        .map(|(_, value)| value);
    let draft = match event.as_deref() {
        Some("draft") => true,
        Some("ready") => false,
        _ => return Err(bad_request("Expected a draft or ready event").into()),
    };
    let change = serde_json::from_value(json!({"draft":draft})).map_err(internal)?;
    let Json(data) = edit(
        State(app),
        headers,
        Path((format!("{owner}/{project}"), iid)),
        NestedInput(change),
    )
    .await?;
    let title = &data["title"];
    Ok(Json(
        json!({"title":title,"title_html":crate::web::escape(title.as_str().unwrap_or_default())}),
    ))
}

pub(super) async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    NestedInput(mut input): NestedInput<Change>,
) -> Result<Json<Value>, EditError> {
    if let Some(value) = input.description.take() {
        input.options.set_description(value);
    }
    let close_flag = if matches!(input.state_event, Some(reviews::StateEvent::Close)) {
        input.options.take_remove_source_branch()
    } else {
        None
    };
    let ((project, repo), edit_digest) = if input.target_branch.is_some()
        || close_flag.is_some()
        || input.metadata.requested()
        || input.milestone_id.is_some()
    {
        let (actor, digest) = crate::access::authenticated_v4(&app.db, &headers).await?;
        (super::repository_for(&app, actor, &id).await?, Some(digest))
    } else {
        (repository(&app, &headers, &id).await?, None)
    };
    let row = find_row(&app, project.id, iid).await?;
    let project_title_edit = row.source_api_id.is_none()
        && input.options.title_only()
        && !input.metadata.requested()
        && input.milestone_id.is_none();
    let edit_digest = if project_title_edit && edit_digest.is_none() {
        Some(crate::access::authenticated_v4(&app.db, &headers).await?.1)
    } else {
        edit_digest
    };
    let attributes = input.metadata.requested()
        || input.milestone_id.is_some()
        || input.options.requested()
        || input.target_branch.is_some();
    match (input.state_event, attributes) {
        (Some(state_event), false)
            if close_flag.is_none()
                || (row.native_opened && !row.historical && row.source_api_id.is_none()) =>
        {
            let change = reviews::Edit {
                state_event,
                close_preference: close_flag.zip(edit_digest),
            };
            reviews::edit_for(&app, &repo, row.id, change)
                .await
                .map_err(|error| match error {
                    WebError(StatusCode::CONFLICT, reviews::REOPEN_MISSING_BRANCH) => {
                        EditError::MissingReopenBranches
                    }
                    error => EditError::Other(error),
                })?;
        }
        (None, true) => {
            if repo.permission < crate::access::Permission::Write
                && (row.author != repo.actor
                    || row.source_api_id.is_none()
                    || input.target_branch.is_some()
                    || input.metadata.requested()
                    || input.milestone_id.is_some())
            {
                return Err(super::issues::forbidden().into());
            }
            let _discussion_guard = if input.target_branch.is_some() {
                Some(crate::discussion_policy::guard(&repo.path, true).await?)
            } else {
                None
            };
            let mut tx = app.db.begin().await.map_err(internal)?;
            if let Some(digest) = edit_digest {
                let role = crate::push_access::lock_membership(
                    &mut tx,
                    repo.id,
                    &repo.actor,
                    repo.permission,
                )
                .await?;
                if role < crate::access::Permission::Write {
                    return Err(super::issues::forbidden().into());
                }
                crate::access::lock_token(&mut tx, &repo.actor, &digest).await?;
            }
            let editing_metadata = input.metadata.requested() || input.milestone_id.is_some();
            if editing_metadata {
                if !super::merge_request_access::existing_access(&mut tx, repo.id, &repo.actor)
                    .await?
                {
                    return Err(missing().into());
                }
                super::lifecycle::writable(&mut tx, repo.id).await?;
            }
            input.metadata.lock_labels(&mut tx, repo.id).await?;
            let review = reviews::lock_review(&mut tx, repo.id, row.id).await?;
            let before = reviews::webhook::before(&app, &mut tx, &repo, row.id).await?;
            if input.target_branch.is_some() && input.options.has_blank_title() {
                return Err(EditError::BlankTitle);
            }
            let assignments = if editing_metadata {
                Some(
                    super::resource_events::Assignments::load(
                        &mut tx,
                        super::metadata::Kind::Review,
                        repo.id,
                        iid,
                    )
                    .await?,
                )
            } else {
                None
            };
            if let Some(num) = input.milestone_id {
                let milestone = super::milestones::resolve(&mut tx, repo.id, num).await?;
                sqlx::query("UPDATE reviews SET milestone_id=$2 WHERE id=$1")
                    .bind(row.id)
                    .bind(milestone)
                    .execute(&mut *tx)
                    .await
                    .map_err(internal)?;
            }
            input
                .metadata
                .apply(&mut tx, repo.id, iid, &repo.actor)
                .await?;
            if let Some(assignments) = assignments {
                assignments
                    .record(
                        &mut tx,
                        super::metadata::Kind::Review,
                        repo.id,
                        iid,
                        &repo.actor,
                    )
                    .await?;
            }
            let closed_retarget = if let Some(target) = &input.target_branch {
                if !input.options.requested() {
                    reviews::guard_edit(&mut tx, row.id).await?;
                }
                Some(reviews::retarget(&mut tx, &repo, &review, target).await?)
            } else {
                None
            };
            if input.options.requested() {
                input
                    .options
                    .apply(
                        &mut tx,
                        &repo,
                        &review,
                        closed_retarget != Some(true),
                        project_title_edit,
                    )
                    .await?;
            } else if let Some(closed) = closed_retarget
                && !reviews::rotate_generation(&repo, row.id, !closed).await?
            {
                return Err(WebError(
                    StatusCode::CONFLICT,
                    "The review changed; refresh and retry",
                )
                .into());
            }
            if closed_retarget != Some(true) {
                input
                    .options
                    .refresh_closing_candidates(&mut tx, &repo, &review, closed_retarget.is_some())
                    .await?;
            }
            sqlx::query(
                "UPDATE reviews SET updated_at=greatest(updated_at,clock_timestamp()),
                    updated_by_id=(SELECT api_id FROM accounts WHERE username=$2) WHERE id=$1",
            )
            .bind(row.id)
            .bind(&repo.actor)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
            if let Some(before) = before {
                reviews::webhook::enqueue(
                    &app,
                    &mut tx,
                    &repo,
                    row.id,
                    &repo.actor,
                    reviews::webhook::Change::Update(before),
                )
                .await?;
            }
            tx.commit().await.map_err(internal)?;
        }
        _ => {
            return Err(bad_request("Supply a state change or metadata changes separately").into());
        }
    }
    Ok(full_detail(&app, &project, &repo, iid, None).await?)
}

#[derive(Default, Deserialize)]
pub(super) struct Accept {
    sha: Option<String>,
    base_sha: Option<String>,
    strategy: Option<reviews::Strategy>,
    merge_commit_message: Option<String>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    squash: Option<bool>,
    squash_commit_message: Option<String>,
    #[serde(default)]
    auto_merge: bool,
    #[serde(default)]
    merge_when_pipeline_succeeds: bool,
    should_remove_source_branch: Option<bool>,
}

pub(super) async fn merge(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<Accept>,
    request: Request,
) -> WebResult<Response> {
    let (project, repo) = repository(&app, &headers, &id).await?;
    if repo.permission < crate::access::Permission::Write {
        return Err(WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized"));
    }
    let input = if headers.contains_key(axum::http::header::CONTENT_TYPE)
        && !headers
            .get(axum::http::header::CONTENT_LENGTH)
            .is_some_and(|n| n == "0")
    {
        let super::input::Input(value) = super::input::Input::<Accept>::from_request(request, &app)
            .await
            .map_err(|_| bad_request("Invalid merge parameters"))?;
        value
    } else {
        Accept::default()
    };
    for options in [&input, &query] {
        if options.auto_merge || options.merge_when_pipeline_succeeds {
            return Err(bad_request("Requested merge option is unavailable"));
        }
    }
    if input
        .should_remove_source_branch
        .zip(query.should_remove_source_branch)
        .is_some_and(|(a, b)| a != b)
        || input.squash.zip(query.squash).is_some_and(|(a, b)| a != b)
        || input
            .sha
            .as_ref()
            .zip(query.sha.as_ref())
            .is_some_and(|(a, b)| a != b)
        || input
            .base_sha
            .as_ref()
            .zip(query.base_sha.as_ref())
            .is_some_and(|(a, b)| a != b)
        || input
            .strategy
            .zip(query.strategy)
            .is_some_and(|(a, b)| a != b)
    {
        return Err(bad_request("Conflicting merge parameters"));
    }
    if input
        .squash_commit_message
        .as_ref()
        .zip(query.squash_commit_message.as_ref())
        .is_some_and(|(a, b)| a != b)
    {
        return Err(bad_request("Conflicting squash commit messages"));
    }
    if input
        .merge_commit_message
        .as_ref()
        .zip(query.merge_commit_message.as_ref())
        .is_some_and(|(a, b)| a != b)
    {
        return Err(bad_request("Conflicting merge commit messages"));
    }
    let strategy = input.strategy.or(query.strategy);
    let squash = input.squash.or(query.squash);
    if strategy
        .zip(squash)
        .is_some_and(|(s, flag)| (s == reviews::Strategy::Squash) != flag)
    {
        return Err(bad_request("Conflicting squash and strategy parameters"));
    }
    let row = find_row(&app, project.id, iid).await?;
    let status = reviews::status(
        &app.db,
        &repo,
        row.id,
        &row.source_branch,
        &row.target_branch,
    )
    .await?;
    if status.archive.is_some() {
        return Err(archived_reviews::immutable());
    }
    let observed = status
        .revisions
        .ok_or(WebError(StatusCode::CONFLICT, "A merge branch is missing"))?;
    let head = input.sha.or(query.sha);
    if head.as_ref().is_some_and(|sha| *sha != observed.head) {
        return Ok((
            StatusCode::CONFLICT,
            Json(json!({"message": format!("SHA does not match HEAD of source branch: {}", observed.head)})),
        ).into_response());
    }
    let request = reviews::MergeRequest {
        observed_target: Some(row.target_branch.clone()),
        should_remove_source_branch: input
            .should_remove_source_branch
            .or(query.should_remove_source_branch),
        reviewed: reviews::Revisions {
            base: input.base_sha.or(query.base_sha).unwrap_or(observed.base),
            head: head.unwrap_or(observed.head),
        },
        strategy,
        squash,
        squash_commit_message: input.squash_commit_message.or(query.squash_commit_message),
        merge_commit_message: input.merge_commit_message.or(query.merge_commit_message),
    };
    let (_, digest) = crate::access::authenticated_v4(&app.db, &headers).await?;
    reviews::merge_for(&app, &repo, row.id, request, &digest)
        .await
        .map_err(|error| match error {
            WebError(StatusCode::CONFLICT, reviews::CONTENT_CONFLICT) => {
                WebError(StatusCode::METHOD_NOT_ALLOWED, "405 Method Not Allowed")
            }
            error => error,
        })?;
    let Json(mut body) = row.detail(&app, &project, &repo).await?;
    body["merge_error"] = Value::Null;
    Ok(Json(body).into_response())
}

#[derive(Default, Deserialize)]
pub(super) struct List {
    #[serde(skip)]
    project_iids: Option<Vec<i64>>,
    #[serde(skip)]
    excluded_reviewer_id: Option<i64>,
    view: Option<String>,
    pub(super) scope: Option<String>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    pub(super) draft: Option<bool>,
    wip: Option<String>,
    #[serde(flatten)]
    pub(super) metadata: super::metadata::Filter,
    #[serde(flatten)]
    pub(super) milestone: super::milestones::Filter,
    pub(super) order_by: Option<String>,
    pub(super) sort: Option<String>,
    author_id: Option<i64>,
    pub(super) author_username: Option<String>,
    pub(super) reviewer_id: Option<String>,
    pub(super) reviewer_username: Option<String>,
    source_branch: Option<String>,
    target_branch: Option<String>,
    #[serde(flatten)]
    pagination: Pagination,
    pub(super) state: Option<String>,
    pub(super) search: Option<String>,
    #[serde(skip)]
    pub(super) graphql: ListOptions,
}

#[derive(Default)]
pub(super) struct ListOptions {
    pub(super) matching_reviews: Option<Vec<Uuid>>,
    pub(super) source_branches: Option<Vec<String>>,
    pub(super) target_branches: Option<Vec<String>>,
    pub(super) labels: Option<Vec<String>>,
    pub(super) search_in: Option<(bool, bool)>,
    pub(super) created_after: Option<DateTime<Utc>>,
    pub(super) reaction: Option<String>,
}

pub(super) struct Selection {
    pub(super) rows: Vec<Row>,
    pub(super) states: HashMap<Uuid, &'static str>,
    pub(super) total: i64,
}

// Resolve the current page in a single Git read. Fork proposals use only the snapshot
// published into the target under the original contributor's current permissions.
async fn list_items(
    app: &App,
    project: &Project,
    repo: &Repo,
    rows: &[&Row],
    states: &HashMap<Uuid, &'static str>,
    group: Option<i64>,
) -> WebResult<Vec<Value>> {
    let mut names = std::collections::BTreeSet::new();
    let mut sources = HashMap::new();
    for row in rows {
        if row.historical {
            continue;
        }
        let state = states.get(&row.id).copied().unwrap_or("opened");
        if state == "merged" {
            for kind in ["head", "squash", "commit", "source-removed", "source-kept"] {
                names.insert(format!("refs/forge/merged/{}/{kind}", row.id));
            }
        } else {
            let name = if row.source_api_id.is_some() {
                reviews::review_tip(&app.db, repo, row.id, &row.source_branch, state == "opened")
                    .await?
            } else {
                format!("refs/heads/{}", row.source_branch)
            };
            names.insert(name.clone());
            sources.insert(row.id, name);
        }
    }

    let mut refs = HashMap::new();
    if !names.is_empty() {
        let mut args = vec!["for-each-ref", "--format=%(objectname) %(refname)", "--"];
        args.extend(names.iter().map(String::as_str));
        let output = repo.read(&args, 2 * 1024 * 1024).await?;
        for bytes in output.split(|b| *b == b'\n') {
            if let Ok(line) = std::str::from_utf8(bytes)
                && let Some((sha, name)) = line.split_once(' ')
                && names.contains(name)
            {
                refs.insert(name.to_owned(), sha.to_owned());
            }
        }
    }
    Ok(rows
        .iter()
        .map(|row| {
            let state = states.get(&row.id).copied().unwrap_or("opened");
            let mut body = row.json(app, project, state);
            row.add_references(&mut body, project, group);
            let prefix = format!("refs/forge/merged/{}/", row.id);
            let receipt = |kind: &str| refs.get(&format!("{prefix}{kind}"));
            let head = if state == "merged" {
                receipt("head")
            } else {
                sources.get(&row.id).and_then(|name| refs.get(name))
            };
            let squash = receipt("squash").or(row.historical_squash_sha.as_ref());
            let published = if state == "merged" {
                receipt("commit").or(squash).or(head)
            } else {
                None
            };
            if row.native_opened && !row.historical && matches!(state, "opened" | "closed") {
                body["merged_at"] = Value::Null;
            }
            body["sha"] = json!(head.or(row.historical_head.as_ref()));
            body["merge_commit_sha"] = json!(published.or(row.historical_merge_sha.as_ref()));
            body["squash_commit_sha"] = json!(squash);
            body["author"]["bot"] = json!(row.author_bot);
            if state == "merged" || row.historical {
                let squashed = squash.is_some() || (row.historical && row.squash);
                body["squash"] = json!(squashed);
                body["squash_on_merge"] = json!(squashed);
            }
            if row.native_opened && !row.historical && !row.auto_merge_enabled() {
                if matches!(state, "opened" | "closed") {
                    body["merge_user"] = Value::Null;
                    body["merged_by"] = Value::Null;
                }
                body["should_remove_source_branch"] = row.native_source_removal(
                    state == "merged",
                    receipt("source-removed").is_some() || receipt("source-kept").is_some(),
                );
            }
            body
        })
        .collect())
}

pub(super) async fn states(
    db: &sqlx::PgPool,
    repo: &Repo,
) -> WebResult<HashMap<Uuid, &'static str>> {
    let raw = repo
        .read(
            &[
                "for-each-ref",
                "--format=%(refname)",
                "refs/forge/closed/",
                "refs/forge/merged/*/head",
            ],
            LIST_LIMIT,
        )
        .await?;
    let mut states = HashMap::new();
    for line in std::str::from_utf8(&raw).map_err(internal)?.lines() {
        let (id, state) = if let Some(id) = line.strip_prefix("refs/forge/closed/") {
            (id, "closed")
        } else if let Some(id) = line
            .strip_prefix("refs/forge/merged/")
            .and_then(|tail| tail.strip_suffix("/head"))
        {
            (id, "merged")
        } else {
            continue;
        };
        if let Ok(id) = Uuid::parse_str(id) {
            states.insert(id, state);
        }
    }
    let historical: Vec<(Uuid, String)> = sqlx::query_as(
        "SELECT id,imported_state FROM reviews WHERE project_id=$1 AND imported_state IS NOT NULL",
    )
    .bind(repo.id)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    for (id, state) in historical {
        states.insert(
            id,
            if state == "merged" {
                "merged"
            } else {
                "closed"
            },
        );
    }
    let detached: Vec<Uuid> = sqlx::query_scalar(
        "SELECT s.review_id FROM review_sources s JOIN reviews r ON r.id=s.review_id
        WHERE r.project_id=$1 AND s.detached",
    )
    .bind(repo.id)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    for id in detached {
        states.entry(id).or_insert("closed");
    }
    Ok(states)
}

pub(super) async fn stack_rows(
    app: &App,
    repo: &Repo,
    project: &Project,
    seed: &Row,
) -> WebResult<Vec<Row>> {
    let adjacent: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM reviews WHERE project_id=$1 AND author=$2 AND id<>$3
         AND (source_branch=$4 OR target_branch=$5))",
    )
    .bind(project.id)
    .bind(&seed.author)
    .bind(seed.id)
    .bind(&seed.target_branch)
    .bind(&seed.source_branch)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    if !adjacent {
        return Ok(Vec::new());
    }
    let excluded: Vec<Uuid> = states(&app.db, repo).await?.into_keys().collect();
    const LIMIT: i32 = 20;
    let rows = sqlx::query_as(&format!(
        "WITH RECURSIVE chain(id, source_branch, target_branch, distance, direction, visited) AS (
            SELECT $2::uuid,$4::text,$5::text,0,direction,ARRAY[$2::uuid]
            FROM unnest(ARRAY[-1,1]) direction
            UNION ALL
            SELECT next.id,next.source_branch,next.target_branch,
                chain.distance+chain.direction,chain.direction,chain.visited||next.id
            FROM chain JOIN LATERAL (
                SELECT id,source_branch,target_branch FROM reviews
                WHERE project_id=$1 AND author=$3 AND NOT id=ANY($7) AND NOT id=ANY(chain.visited)
                AND ((direction=-1 AND chain.target_branch<>$6 AND source_branch=chain.target_branch)
                  OR (direction=1 AND target_branch=chain.source_branch))
                ORDER BY api_id LIMIT 1
            ) next ON abs(chain.distance)<$8
        ), ordered AS (SELECT id,min(distance) AS distance FROM chain GROUP BY id)
        SELECT {COLUMNS} {FROM} JOIN ordered ON ordered.id=r.id ORDER BY ordered.distance,r.api_id"
    )).bind(project.id).bind(seed.id).bind(&seed.author).bind(&seed.source_branch)
        .bind(&seed.target_branch).bind(&project.default_branch).bind(excluded)
        .bind(LIMIT).fetch_all(&app.db).await.map_err(internal)?;
    Ok(if (2..=LIMIT as usize).contains(&rows.len()) {
        rows
    } else {
        Vec::new()
    })
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(mut q): Query<List>,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    // Only the project collection declares iids. Keep repeated array keys and comma lists.
    let mut iids = Vec::new();
    for (key, values) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        if matches!(key.as_ref(), "iids[]" | "iids") {
            iids.extend(
                values
                    .trim_end_matches(',')
                    .split_terminator(',')
                    .map(|value| value.trim().parse::<i64>().unwrap_or_default()),
            );
        } else if key == "not[reviewer_id]" {
            let Ok(id) = values.trim().parse::<i64>() else {
                return Ok(super::parameter_error("not[reviewer_id] is invalid").into_response());
            };
            q.excluded_reviewer_id = Some(id);
        }
    }
    q.project_iids = (!iids.is_empty()).then_some(iids);
    list_for(&app, project, repo, &uri, q, None).await
}
pub(super) async fn for_commit(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, reference)): Path<(String, String)>,
    Query(mut q): Query<List>,
) -> WebResult<Response> {
    let (project, repo) = super::readable_commit_repository(&app, &headers, &id).await?;
    let sha = super::tree::resolve_commit(&repo, &reference).await?;
    crate::push_events::drain(&app, repo.id)
        .await
        .map_err(internal)?;
    q.graphql.matching_reviews = Some(commit_reviews(&app, &repo, &sha).await?);
    let uri = super::repository_page_uri(&uri, &id, Some(&reference), &[])?;
    list_across(&app, vec![(project, repo)], &uri, q, None, None).await
}

async fn commit_reviews(app: &App, repo: &Repo, sha: &str) -> WebResult<Vec<Uuid>> {
    // One ancestry walk for all proposals. A source containing the commit is
    // insufficient if the target already contained it at review time.
    let output = repo
        .read(
            &[
                "for-each-ref",
                "--contains",
                sha,
                "--format=%(objectname) %(refname)",
                "refs/forge/review-diffs/",
                "refs/forge/merged/",
                "refs/forge/proposals/",
                "refs/heads/",
            ],
            LIST_LIMIT,
        )
        .await?;
    let refs = std::str::from_utf8(&output)
        .map_err(internal)?
        .lines()
        .filter_map(|line| line.split_once(' ').map(|(oid, name)| (name, oid)))
        .collect::<HashMap<_, _>>();
    let rows: Vec<(Uuid, String, String, bool)> = sqlx::query_as(concat!(
        "SELECT r.id,
            CASE WHEN diff.event_id IS NOT NULL THEN 'refs/forge/review-diffs/'||r.id||'/'||diff.event_id||'/head'
                 WHEN s.review_id IS NOT NULL THEN 'refs/forge/proposals/'||r.id
                 ELSE 'refs/heads/'||r.source_branch END,
            CASE WHEN diff.event_id IS NOT NULL THEN 'refs/forge/review-diffs/'||r.id||'/'||diff.event_id||'/start'
                 ELSE 'refs/heads/'||r.target_branch END,
            h.review_id IS NOT NULL
         FROM reviews r LEFT JOIN review_sources s ON s.review_id=r.id
         LEFT JOIN gitlab_review_history h ON h.review_id=r.id
         LEFT JOIN LATERAL (
             SELECT v.event_id FROM review_diff_versions v
             LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id
             WHERE v.review_id=r.id ",
        include_str!("../reviews/version_order.sql"),
        " LIMIT 1) diff ON true
         WHERE r.project_id=$1 AND (h.review_id IS NULL OR $2::text IN (h.head_sha,h.merge_sha,h.squash_sha)
              OR h.commits @> jsonb_build_array(jsonb_build_object('id',$2::text)))"
    ))
    .bind(repo.id)
    .bind(sha)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    Ok(rows
        .into_iter()
        .filter_map(|(id, head, start, historical)| {
            let receipt = |kind: &str| format!("refs/forge/merged/{id}/{kind}");
            let matches = if historical {
                true
            } else if refs.contains_key(receipt("head").as_str()) {
                !refs.contains_key(receipt("base").as_str())
            } else {
                refs.contains_key(head.as_str()) && !refs.contains_key(start.as_str())
            };
            (matches
                || ["commit", "squash"]
                    .iter()
                    .any(|kind| refs.get(receipt(kind).as_str()) == Some(&sha)))
            .then_some(id)
        })
        .collect())
}

pub(super) async fn in_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, num)): Path<(String, i64)>,
    Query(q): Query<List>,
) -> WebResult<Response> {
    let (project, repo) = repository(&app, &headers, &id).await?;
    list_for(&app, project, repo, &uri, q, Some(num)).await
}
async fn list_for(
    app: &App,
    project: Project,
    repo: Repo,
    uri: &axum::http::Uri,
    q: List,
    fixed: Option<i64>,
) -> WebResult<Response> {
    crate::push_events::drain(app, repo.id)
        .await
        .map_err(internal)?;
    list_across(app, vec![(project, repo)], uri, q, fixed, None).await
}

pub(super) async fn global_list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(mut q): Query<List>,
) -> WebResult<Response> {
    let actor = if q.scope.as_deref() == Some("all") {
        super::viewer(&app, &headers).await?
    } else {
        super::identify_v4(&app.db, &headers).await?
    };
    q.scope.get_or_insert_with(|| "created_by_me".into());
    q.order_by.get_or_insert_with(|| "created_at".into());
    collection(app, actor, uri, q, None, None).await
}

pub(super) async fn group_list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<List>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    collection(app, actor, uri, q, Some(id), None).await
}

pub(super) async fn group_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, num)): Path<(String, i64)>,
    Query(q): Query<List>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    collection(app, actor, uri, q, Some(id), Some(num)).await
}

async fn collection(
    app: App,
    actor: String,
    uri: axum::http::Uri,
    q: List,
    group: Option<String>,
    milestone: Option<i64>,
) -> WebResult<Response> {
    let mut tx = super::issues::snapshot(&app.db).await?;
    let group = match group {
        Some(id) => Some(super::groups::planning(&mut tx, &actor, &id).await?.id),
        None => None,
    };
    if let Some((id, num)) = group.zip(milestone) {
        super::milestones::scoped_data(&mut tx, super::group_planning::Scope::Group(id), num)
            .await?;
    }
    let projects: Vec<Project> = sqlx::query_as(&format!(
        "SELECT {} {} WHERE p.actor=$1 AND ($2::bigint IS NULL OR forge_project_in_group(p.id,$2))
         AND forge_merge_requests_available(p.id,$1) AND forge_repository_code_readable(p.id,$1) AND
         EXISTS(SELECT FROM reviews r WHERE r.project_id=p.id AND ($3::bigint IS NULL OR r.milestone_id=$3))",
        super::PROJECT_FIELDS,
        super::READABLE_PROJECTS,
    ))
    .bind(&actor)
    .bind(group)
    .bind(milestone)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut repos = Vec::with_capacity(projects.len());
    for project in projects {
        let previous = repos.last().map(|(_, repo)| repo);
        let (project, repo) = super::open_in_sequence(&app, actor.clone(), project, previous)?;
        crate::push_events::drain(&app, repo.id)
            .await
            .map_err(internal)?;
        repos.push((project, repo));
    }
    list_across(&app, repos, &uri, q, milestone, group).await
}

async fn list_across(
    app: &App,
    repos: Vec<(Project, Repo)>,
    uri: &axum::http::Uri,
    q: List,
    fixed: Option<i64>,
    group: Option<i64>,
) -> WebResult<Response> {
    // Only the project, group and global REST collections declare these parameters.
    // GraphQL also supports closed_at and calls load_list directly.
    let collection = fixed.is_none() && q.graphql.matching_reviews.is_none();
    if collection
        && let Some(order) = q.order_by.as_deref()
        && !matches!(
            order,
            "created_at"
                | "label_priority"
                | "milestone_due"
                | "popularity"
                | "priority"
                | "title"
                | "updated_at"
                | "merged_at"
        )
    {
        return Ok(super::parameter_error("order_by does not have a valid value").into_response());
    }
    let simple = match q.view.as_deref() {
        _ if !collection => false,
        None => false,
        Some("simple") => true,
        Some(_) => {
            return Ok(super::parameter_error("view does not have a valid value").into_response());
        }
    };
    let page = q.pagination.validate()?;
    let Selection {
        rows,
        states,
        total,
    } = load_list(app, &repos, q, fixed, |_| {
        (page.offset() as i64, i64::from(page.size))
    })
    .await?;
    let mut grouped: HashMap<Uuid, Vec<&Row>> = HashMap::new();
    for row in &rows {
        grouped.entry(row.project_id).or_default().push(row);
    }
    let mut items = HashMap::with_capacity(rows.len());
    for (project, repo) in &repos {
        if let Some(project_rows) = grouped.remove(&project.id) {
            let bodies = list_items(app, project, repo, &project_rows, &states, group).await?;
            // Only hydrate native closures on this page, in one Git batch per repository.
            let mut closed = HashMap::new();
            if !simple {
                let mut markers = String::new();
                for row in &project_rows {
                    if row.native_opened
                        && !row.historical
                        && states.get(&row.id).copied() == Some("closed")
                    {
                        markers.push_str(&format!("refs/forge/closed/{}\n", row.id));
                    }
                }
                read_closure_markers(repo, markers.as_bytes(), &mut closed).await?;
            }
            items.extend(
                project_rows
                    .into_iter()
                    .zip(bodies)
                    .map(|(row, mut value)| {
                        if let Some(time) = closed.get(&row.id) {
                            value["closed_at"] = json!(time);
                        }
                        (row.id, value)
                    }),
            );
        }
    }
    let mut result = rows
        .into_iter()
        .filter_map(|row| items.remove(&row.id))
        .collect::<Vec<_>>();
    if simple {
        const FIELDS: [&str; 9] = [
            "id",
            "iid",
            "project_id",
            "title",
            "description",
            "state",
            "created_at",
            "updated_at",
            "web_url",
        ];
        for row in &mut result {
            if let Some(fields) = row.as_object_mut() {
                fields.retain(|name, _| FIELDS.contains(&name.as_str()));
            }
        }
    }
    page.response(&app.origin, uri, result, total as u64)
}

// Closure times live in Git, not reviews.updated_at (which changes on edits).
// Read the markers in one bounded Git process per repository before pagination.
async fn closure_times(repo: &Repo, times: &mut HashMap<Uuid, DateTime<Utc>>) -> WebResult<()> {
    let refs = repo
        .read(
            &["for-each-ref", "--format=%(refname)", "refs/forge/closed/"],
            LIST_LIMIT,
        )
        .await?;
    read_closure_markers(repo, &refs, times).await
}

async fn read_closure_markers(
    repo: &Repo,
    refs: &[u8],
    times: &mut HashMap<Uuid, DateTime<Utc>>,
) -> WebResult<()> {
    if refs.is_empty() {
        return Ok(());
    }
    let (status, data) = repo
        .run_with_stdin(
            crate::projects::git(),
            &["cat-file", "--batch=%(objecttype) %(objectsize)"],
            LIST_LIMIT,
            super::refs::write::input(refs)?,
        )
        .await?;
    if !status.success() {
        return Err(internal("Cannot read merge request closure dates"));
    }
    let mut rest = data.as_slice();
    for reference in std::str::from_utf8(refs).map_err(internal)?.lines() {
        let Some(end) = rest.iter().position(|&b| b == b'\n') else {
            return Err(internal("Missing closure marker header"));
        };
        let header = std::str::from_utf8(&rest[..end]).map_err(internal)?;
        rest = &rest[end + 1..];
        if header.ends_with(" missing") {
            continue; // Reopened since the ref listing.
        }
        let (kind, size) = header
            .split_once(' ')
            .ok_or_else(|| internal("Invalid marker header"))?;
        let size = size.parse::<usize>().map_err(internal)?;
        if size >= rest.len() {
            return Err(internal("Incomplete closure marker"));
        }
        let (body, tail) = rest.split_at(size);
        rest = &tail[1..];
        if kind == "blob"
            && let Some(id) = reference.strip_prefix("refs/forge/closed/")
            && let Ok(id) = Uuid::parse_str(id)
            && let Ok(text) = std::str::from_utf8(body)
            && let Some(date) = text
                .lines()
                .next()
                .and_then(|line| line.strip_prefix(reviews::CLOSED_AT_PREFIX))
            && let Ok(time) = date.parse()
        {
            times.insert(id, time);
        }
    }
    Ok(())
}

pub(super) async fn load_list(
    app: &App,
    repos: &[(Project, Repo)],
    q: List,
    fixed: Option<i64>,
    window: impl FnOnce(i64) -> (i64, i64),
) -> WebResult<Selection> {
    if q.author_id.is_some() && q.author_username.is_some() {
        return Err(bad_request("Supply author_id or author_username"));
    }
    let draft = match (q.draft, q.wip.as_deref()) {
        (value, None) => value,
        (None, Some("yes")) => Some(true),
        (None, Some("no")) => Some(false),
        _ => return Err(bad_request("Supply draft or wip=yes/no")),
    };
    let mut states_by_id = HashMap::new();
    let mut closed = HashMap::new();
    for (_, repo) in repos {
        if q.order_by.as_deref() == Some("closed_at") {
            closure_times(repo, &mut closed).await?;
        }
        states_by_id.extend(states(&app.db, repo).await?);
    }
    let project_ids = repos
        .iter()
        .map(|(project, _)| project.id)
        .collect::<Vec<_>>();
    let state = q.state.as_deref().unwrap_or("all");
    if !matches!(state, "all" | "opened" | "closed" | "merged") {
        return Err(bad_request("Invalid merge request state"));
    }
    let ids = states_by_id
        .iter()
        .filter(|(_, value)| state == "opened" || **value == state)
        .map(|(id, _)| *id)
        .collect::<Vec<_>>();
    let search = q.search.as_deref().unwrap_or("");
    let (requested, title) = q.milestone.values()?;
    let milestone = fixed.or(requested);
    let (label_count, rest_labels) = q.metadata.labels();
    let labels = q.graphql.labels.as_ref().map_or(rest_labels, |labels| {
        labels.iter().map(String::as_str).collect()
    });
    let source_branches = q
        .graphql
        .source_branches
        .or_else(|| q.source_branch.map(|value| vec![value]));
    let target_branches = q
        .graphql
        .target_branches
        .or_else(|| q.target_branch.map(|value| vec![value]));
    let (in_title, in_description) = q.graphql.search_in.unwrap_or((true, true));
    let actor = repos.first().map_or("", |(_, repo)| repo.actor.as_str());
    let (assigned, assignee) = q.metadata.assignee()?;
    if q.reviewer_id.is_some() && q.reviewer_username.is_some() {
        return Err(bad_request(
            "reviewer_id, reviewer_username are mutually exclusive",
        ));
    }
    let (reviewed, reviewer) =
        super::metadata::account_id_filter(q.reviewer_id.as_deref(), "Invalid reviewer ID")?;
    let scope = match q.scope.as_deref().unwrap_or("all") {
        "all" => "",
        "created_by_me" | "authored_by_me" => "AND r.author=$24",
        "assigned_to_me" => "AND r.assignee_name=$24",
        _ => return Err(bad_request("Invalid merge request scope")),
    };
    let filter=format!("WHERE r.project_id=ANY($1) {scope} AND ($2='all' OR (r.id=ANY($3))<>($2='opened'))
        AND ($4='' OR ($20 AND strpos(lower(r.title),lower($4))>0)
                   OR ($21 AND strpos(lower(r.description),lower($4))>0))
        AND ($5::bigint IS NULL OR ($5=-1 AND r.milestone_id IS NOT NULL) OR coalesce(r.milestone_id,0)=$5)
        AND ($6::text IS NULL OR r.milestone_title=$6)
        AND ($7::bigint IS NULL OR r.author_id=$7) AND ($8::text IS NULL OR r.author=$8)
        AND ($9::text[] IS NULL OR r.source_branch=ANY($9))
        AND ($10::text[] IS NULL OR r.target_branch=ANY($10))
        AND ($11::bool IS NULL OR (cardinality(r.labels)>0)=$11) AND r.labels @> $12::text[]
        AND ($13::bool IS NULL OR (r.assignee_id IS NOT NULL)=$13)
        AND ($14::bigint IS NULL OR r.assignee_id=$14) AND ($15::text IS NULL OR r.assignee_name=$15)
        AND ($16::bool IS NULL OR (forge_ready_title(r.title)<>r.title)=$16)
        AND ($17::bool IS NULL OR (reviewer_user.api_id IS NOT NULL)=$17)
        AND ($18::bigint IS NULL OR reviewer_user.api_id=$18)
        AND ($19::text IS NULL OR lower(reviewer_user.username)=lower($19))
        AND ($22::timestamptz IS NULL OR r.created_at >= $22)
        AND ($25::uuid[] IS NULL OR r.id=ANY($25))
        AND ($26::bigint[] IS NULL OR r.iid=ANY($26))
        AND ($27::bigint IS NULL OR (reviewer_user.api_id IS DISTINCT FROM $27
            AND EXISTS(SELECT FROM accounts WHERE api_id=$27)))
        AND ($23::text IS NULL OR EXISTS(
            SELECT 1 FROM review_awards a WHERE a.review_id=r.api_id AND a.username=$24 AND a.name=$23
        ))");
    let mut tx = super::issues::snapshot(&app.db).await?;
    if let Some((num, project)) = fixed.zip(project_ids.first()) {
        super::milestones::data(&mut tx, *project, num).await?;
    }
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FROM} {filter}"))
        .bind(&project_ids)
        .bind(state)
        .bind(&ids)
        .bind(search)
        .bind(milestone)
        .bind(title)
        .bind(q.author_id)
        .bind(&q.author_username)
        .bind(&source_branches)
        .bind(&target_branches)
        .bind(label_count)
        .bind(&labels)
        .bind(assigned)
        .bind(assignee)
        .bind(&q.metadata.assignee_username)
        .bind(draft)
        .bind(reviewed)
        .bind(reviewer)
        .bind(&q.reviewer_username)
        .bind(in_title)
        .bind(in_description)
        .bind(q.graphql.created_after)
        .bind(&q.graphql.reaction)
        .bind(actor)
        .bind(&q.graphql.matching_reviews)
        .bind(&q.project_iids)
        .bind(q.excluded_reviewer_id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let (offset, limit) = window(total);
    if limit == 0 {
        tx.commit().await.map_err(internal)?;
        return Ok(Selection {
            rows: vec![],
            states: states_by_id,
            total,
        });
    }
    let direction = if q.sort.as_deref() == Some("asc") {
        "ASC"
    } else {
        "DESC"
    };
    let label_priority =
        "(SELECT min(l.priority) FROM review_labels x JOIN project_labels l ON l.id=x.label_id
        WHERE x.project_id=r.project_id AND x.review_iid=r.iid)";
    let due = "(r.milestone->>'due_date')::date";
    let priority;
    let order = match q.order_by.as_deref() {
        Some("title") => "r.title",
        Some("created_at") => "r.created_at",
        Some("updated_at") => "timestamps.updated_at",
        Some("merged_at") => {
            "coalesce(h.merged_at,(SELECT created_at FROM review_activity WHERE review_id=r.id AND action='accepted'))"
        }
        Some("closed_at") => "coalesce(h.closed_at,($30::jsonb->>r.id::text)::timestamptz)",
        Some("popularity") => {
            "(SELECT count(*) FROM review_awards WHERE review_id=r.api_id AND name='thumbsup')"
        }
        Some("label_priority") => label_priority,
        Some("milestone_due") => due,
        Some("priority") => {
            priority = format!("{due} {direction} NULLS LAST, {label_priority}");
            &priority
        }
        _ => "r.iid",
    };
    let sql = format!(
        "SELECT {COLUMNS} {FROM} {filter} ORDER BY {order} {direction} NULLS LAST, r.iid {direction}, r.id {direction} LIMIT $28 OFFSET $29"
    );
    let mut query = sqlx::query_as(&sql)
        .bind(&project_ids)
        .bind(state)
        .bind(&ids)
        .bind(search)
        .bind(milestone)
        .bind(title)
        .bind(q.author_id)
        .bind(&q.author_username)
        .bind(&source_branches)
        .bind(&target_branches)
        .bind(label_count)
        .bind(&labels)
        .bind(assigned)
        .bind(assignee)
        .bind(&q.metadata.assignee_username)
        .bind(draft)
        .bind(reviewed)
        .bind(reviewer)
        .bind(&q.reviewer_username)
        .bind(in_title)
        .bind(in_description)
        .bind(q.graphql.created_after)
        .bind(&q.graphql.reaction)
        .bind(actor)
        .bind(&q.graphql.matching_reviews)
        .bind(&q.project_iids)
        .bind(q.excluded_reviewer_id)
        .bind(limit)
        .bind(offset);
    if q.order_by.as_deref() == Some("closed_at") {
        query = query.bind(sqlx::types::Json(closed));
    }
    let rows: Vec<Row> = query.fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Selection {
        rows,
        states: states_by_id,
        total,
    })
}

/// A visible issue may have no closing reviews visible to this reader.
pub(super) async fn closed_by(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let ctx = super::issues::Context::issue_reader_for(&app, actor, &id).await?;
    let page = pagination.validate()?;
    let mut tx = super::issues::snapshot(&app.db).await?;
    let issue = ctx.readable_issue_id(&mut tx, iid).await?;
    let project_id = ctx.project.id;
    let available = if ctx.actor.is_empty() {
        super::merge_request_access::anonymous_public_access(&mut tx, project_id).await?
    } else {
        super::merge_request_access::existing_access(&mut tx, project_id, &ctx.actor).await?
    };
    if !available || !ctx.project.code_visible() {
        return page.response(&app.origin, &uri, Vec::<Value>::new(), 0);
    }
    // A settled merge uses only confirmed links. Mentions and issue text
    // are not evidence of a closing relationship.
    const CLOSING: &str = "WHERE r.project_id=$1 AND forge_repository_code_readable($1,$3)
        AND r.id IN (
            SELECT l.review_id FROM merge_closing_links l WHERE l.issue_id=$2
            UNION
            SELECT w.review_id FROM review_work_items w
            WHERE w.issue_id=$2 AND w.closes AND NOT EXISTS (
                SELECT FROM review_activity a WHERE a.review_id=w.review_id AND a.action='accepted'
            )
            UNION
            SELECT c.review_id FROM review_closing_candidates c
            WHERE c.issue_id=$2 AND NOT EXISTS (
                SELECT FROM review_activity a WHERE a.review_id=c.review_id AND a.action='accepted'
            )
        )";
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) FROM reviews r {CLOSING}"))
        .bind(project_id)
        .bind(issue)
        .bind(&ctx.actor)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    if page.offset() >= total as u64 {
        return page.response(&app.origin, &uri, Vec::<Value>::new(), total as u64);
    }
    let rows: Vec<Row> = sqlx::query_as(&format!(
        "SELECT {COLUMNS} {FROM} {CLOSING} ORDER BY r.api_id DESC LIMIT $4 OFFSET $5"
    ))
    .bind(project_id)
    .bind(issue)
    .bind(&ctx.actor)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let (project, repo) = super::open_repository(&app, ctx.actor, ctx.project)?;
    let states = states(&app.db, &repo).await?;
    let items = list_items(
        &app,
        &project,
        &repo,
        &rows.iter().collect::<Vec<_>>(),
        &states,
        None,
    )
    .await?;
    page.response(&app.origin, &uri, items, total as u64)
}

pub(super) async fn related(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(q): Query<Pagination>,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let page = q.validate()?;
    let (rows, total) =
        related_rows(&app, &repo, iid, i64::from(page.size), page.offset() as i64).await?;
    if rows.is_empty() {
        return page.response(&app.origin, &uri, Vec::<Value>::new(), total);
    }
    let states = states(&app.db, &repo).await?;
    let items = list_items(
        &app,
        &project,
        &repo,
        &rows.iter().collect::<Vec<_>>(),
        &states,
        None,
    )
    .await?;
    page.response(&app.origin, &uri, items, total)
}

pub(super) async fn related_rows(
    app: &App,
    repo: &Repo,
    iid: i64,
    limit: i64,
    offset: i64,
) -> WebResult<(Vec<Row>, u64)> {
    let mut tx = super::issues::snapshot(&app.db).await?;
    let issue: i64 = sqlx::query_scalar("SELECT id FROM forge_readable_issues($3,$1) WHERE iid=$2")
        .bind(repo.id)
        .bind(iid)
        .bind(&repo.actor)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let available = if repo.actor.is_empty() {
        super::merge_request_access::anonymous_public_access(&mut tx, repo.id).await?
    } else {
        super::merge_request_access::existing_access(&mut tx, repo.id, &repo.actor).await?
    };
    if !available {
        return Ok((Vec::new(), 0));
    }
    let pattern = format!(r"(?<![[:alnum:]_./-])#{iid}(?![[:alnum:]_])");
    let filter = r"WHERE r.project_id=$1 AND (
        r.title ~ $2 OR r.description ~ $2 OR
        r.id IN (SELECT review_id FROM merge_closing_links WHERE issue_id=$3) OR
        r.id IN (SELECT review_id FROM review_work_items WHERE issue_id=$3) OR r.iid::text IN (
          SELECT hit[1] FROM (
            SELECT title AS body FROM issues WHERE id=$3 UNION ALL
            SELECT description FROM issues WHERE id=$3 UNION ALL
            SELECT body FROM issue_notes WHERE issue_id=$3 AND NOT internal
          ) texts CROSS JOIN LATERAL regexp_matches(texts.body,'(?<![[:alnum:]_./-])!([1-9][0-9]*)(?![[:alnum:]_])','g') hit))";
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FROM} {filter}"))
        .bind(repo.id)
        .bind(&pattern)
        .bind(issue)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Row> = sqlx::query_as(&format!(
        "SELECT {COLUMNS} {FROM} {filter} ORDER BY r.iid DESC LIMIT $4 OFFSET $5"
    ))
    .bind(repo.id)
    .bind(&pattern)
    .bind(issue)
    .bind(limit)
    .bind(offset)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((rows, total as u64))
}

pub(super) async fn related_issues(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let page = pagination.validate()?;
    let (project, repo) = readable_repository(&app, &headers, &id).await?;
    let review = find_row(&app, project.id, iid).await?;
    let mut numbers = crate::issue_closures::mentioned(&review.title);
    numbers.extend(crate::issue_closures::mentioned(&review.description));
    let linked: Vec<i64> = sqlx::query_scalar(
        "SELECT i.iid FROM merge_closing_links l JOIN forge_issues i ON i.id=l.issue_id
         WHERE l.review_id=$1 AND i.project_id=$2
         UNION SELECT i.iid FROM review_work_items w JOIN forge_issues i ON i.id=w.issue_id
         WHERE w.review_id=$1 AND i.project_id=$2",
    )
    .bind(review.id)
    .bind(project.id)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    numbers.extend(linked);
    if review.target_branch == project.default_branch && !review.historical {
        let status = review.status(&app, &repo).await?;
        numbers.extend(
            crate::issue_closures::candidates(&repo, "", "", status.revisions.as_ref()).await?,
        );
    }
    issue_page(&app, project, &repo, page, &uri, numbers).await
}

pub(super) async fn closes(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let page = pagination.validate()?;
    let (project, repo) = repository(&app, &headers, &id).await?;
    let review = find_row(&app, project.id, iid).await?;
    let status = reviews::status(
        &app.db,
        &repo,
        review.id,
        &review.source_branch,
        &review.target_branch,
    )
    .await?;
    let mut numbers: Vec<i64> = if status.archive.is_some() {
        Vec::new()
    } else if status.state == "merged" {
        crate::issue_closures::settle(&app, &repo, review.id).await?;
        sqlx::query_scalar(
            "SELECT i.iid FROM merge_closing_links l JOIN forge_issues i ON l.issue_id=i.id
            WHERE l.review_id=$1 AND i.project_id=$2",
        )
        .bind(review.id)
        .bind(project.id)
        .fetch_all(&app.db)
        .await
        .map_err(internal)?
    } else if review.target_branch == project.default_branch {
        crate::issue_closures::candidates(
            &repo,
            &review.title,
            &review.description,
            status.revisions.as_ref(),
        )
        .await?
    } else if status.state == "closed" {
        // CE keeps the saved closing links when a closed MR is retargeted.
        sqlx::query_scalar(
            "SELECT i.iid FROM review_closing_candidates c JOIN forge_issues i ON i.id=c.issue_id
             WHERE c.review_id=$1 AND i.project_id=$2",
        )
        .bind(review.id)
        .bind(project.id)
        .fetch_all(&app.db)
        .await
        .map_err(internal)?
    } else {
        vec![]
    };
    if status.archive.is_none()
        && status.state != "merged"
        && review.target_branch == project.default_branch
    {
        let explicit: Vec<i64> = sqlx::query_scalar(
            "SELECT i.iid FROM review_work_items w JOIN forge_issues i ON i.id=w.issue_id
             WHERE w.review_id=$1 AND w.closes AND i.project_id=$2",
        )
        .bind(review.id)
        .bind(project.id)
        .fetch_all(&app.db)
        .await
        .map_err(internal)?;
        numbers.extend(explicit);
    }
    issue_page(&app, project, &repo, page, &uri, numbers).await
}

async fn issue_page(
    app: &App,
    project: Project,
    repo: &Repo,
    page: super::Page,
    uri: &axum::http::Uri,
    numbers: Vec<i64>,
) -> WebResult<Response> {
    let ctx = super::issues::Context {
        project,
        actor: repo.actor.clone(),
        permission: repo.permission,
    };
    let mut tx = super::issues::snapshot(&app.db).await?;
    let total: i64 =
        sqlx::query_scalar("SELECT count(*) FROM forge_readable_issues($3,$1) WHERE iid=ANY($2)")
            .bind(ctx.project.id)
            .bind(&numbers)
            .bind(&ctx.actor)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let rows: Vec<super::issues::Issue> = sqlx::query_as(
        "SELECT * FROM forge_readable_issues($5,$1) WHERE iid=ANY($2)
        ORDER BY iid LIMIT $3 OFFSET $4",
    )
    .bind(ctx.project.id)
    .bind(&numbers)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .bind(&ctx.actor)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        uri,
        rows.iter().map(|r| r.json(app, &ctx)).collect(),
        total as u64,
    )
}
