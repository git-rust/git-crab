use super::{
    Pagination, Project, bad_request, find, metadata::Kind, parameter_error, project_error,
    resource_events::Assignments,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, identify_v4, internal, missing},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, NaiveDate, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool, Postgres, Transaction};
use uuid::Uuid;

pub(crate) mod resources;
pub(super) mod search;
pub(super) mod state_events;
pub(super) mod webhook;
pub(crate) use webhook::enqueue_closed;

pub(super) async fn available<'c>(
    db: impl sqlx::PgExecutor<'c>,
    project: Uuid,
    actor: &str,
) -> WebResult<bool> {
    sqlx::query_scalar("SELECT forge_issues_available($1,$2)")
        .bind(project)
        .bind(actor)
        .fetch_one(db)
        .await
        .map_err(internal)
}

pub(super) struct Context {
    pub(super) project: Project,
    pub(super) actor: String,
    pub(super) permission: Permission,
}
impl Context {
    pub(super) async fn load(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Self> {
        let actor = identify_v4(&app.db, headers).await?;
        Self::member_for(app, actor, id).await
    }

    pub(super) async fn member_for(app: &App, actor: String, id: &str) -> WebResult<Self> {
        let project = find(app, &actor, id).await?;
        Self::with_project(actor, project)
    }

    pub(super) fn with_project(actor: String, project: Project) -> WebResult<Self> {
        let permission = Permission::from_role(&project.role)?;
        Ok(Self {
            project,
            actor,
            permission,
        })
    }
    pub(super) async fn reader_for(app: &App, actor: String, id: &str) -> WebResult<Self> {
        let project = super::find_from(app, &actor, id, super::READABLE_PROJECTS).await?;
        Self::with_project(actor, project)
    }

    pub(super) async fn issue_reader_for(app: &App, actor: String, id: &str) -> WebResult<Self> {
        let project = super::find_from(app, &actor, id, super::VISIBLE_PROJECTS)
            .await
            .map_err(project_error)?;
        Self::with_project(actor, project)
    }

    pub(super) async fn issue_member_for(app: &App, actor: String, id: &str) -> WebResult<Self> {
        let project = super::find_from(app, &actor, id, super::PROJECT_MEMBERSHIP)
            .await
            .map_err(project_error)?;
        Self::with_project(actor, project)
    }

    pub(super) async fn lock_issue_membership(&self, db: &mut PgConnection) -> WebResult<()> {
        super::groups::lock_shared(db).await?;
        super::lifecycle::writable(db, self.project.id).await?;
        sqlx::query("SELECT FROM project_membership WHERE id=$1 AND actor=$2 AND role=$3")
            .bind(self.project.id)
            .bind(&self.actor)
            .bind(&self.project.role)
            .fetch_optional(db)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        Ok(())
    }
    fn member_level(&self) -> Option<i32> {
        self.project.direct_level.max(self.project.group_level)
    }
    fn can_set_issue_metadata(&self) -> bool {
        self.member_level()
            .is_some_and(|level| level >= i32::from(Permission::Plan.level()))
    }
    fn may_edit(&self, author: &str) -> bool {
        self.can_set_issue_metadata()
            || (self.actor == author
                && (self.member_level().is_some() || self.project.visibility == "public"))
    }

    fn may_update_kind(&self, kind: &str) -> bool {
        kind != "incident" || self.member_level().is_some_and(|level| level >= 20)
    }

    fn may_delete(&self, author: bool, kind: &str) -> bool {
        self.permission == Permission::Manage
            || (kind != "incident"
                && (self.permission == Permission::Plan
                    || (author && self.member_level().is_some())))
    }

    async fn lock_issue_write(&self, db: &mut PgConnection) -> WebResult<()> {
        if self.member_level().is_some() {
            return self.lock_issue_membership(db).await;
        }
        // Visibility can be revoked while a nonmember is reporting or editing an issue.
        // Keep the project public until this transaction commits.
        super::groups::lock_shared(db).await?;
        super::lifecycle::writable(db, self.project.id).await?;
        sqlx::query(
            "SELECT FROM forge_projects WHERE id=$1 AND ready AND visibility='public' FOR SHARE",
        )
        .bind(self.project.id)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        Ok(())
    }

    pub(super) fn may_edit_note(&self, author: &str) -> bool {
        self.actor == author || self.permission >= Permission::Maintain
    }

    async fn require_issue_write(&self, db: &mut PgConnection, iid: Option<i64>) -> WebResult<()> {
        if available(&mut *db, self.project.id, &self.actor).await? {
            return Ok(());
        }
        // CE distinguishes an unavailable tracker from a missing issue on writes.
        // A nonmember gets the same 403 for any IID, including missing ones.
        // Members see 404 for issues their role cannot read even when enabled.
        if let Some(iid) = iid
            && self.member_level().is_some()
        {
            sqlx::query(
                "SELECT FROM issue_details WHERE project_id=$1 AND iid=$2
                AND (NOT confidential OR author=$3 OR assignee_name=$3 OR $4)",
            )
            .bind(self.project.id)
            .bind(iid)
            .bind(&self.actor)
            .bind(self.can_set_issue_metadata())
            .fetch_optional(db)
            .await
            .map_err(internal)?
            .ok_or_else(item_missing)?;
        }
        Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"))
    }

    pub(super) async fn readable_issue_id(
        &self,
        db: &mut PgConnection,
        iid: i64,
    ) -> WebResult<i64> {
        sqlx::query_scalar("SELECT id FROM forge_readable_issues($1,$2) WHERE iid=$3")
            .bind(&self.actor)
            .bind(self.project.id)
            .bind(iid)
            .fetch_optional(db)
            .await
            .map_err(internal)?
            .ok_or_else(item_missing)
    }
}

pub(super) fn user(id: i64, name: &str) -> Value {
    json!({"id":id,"name":name,"username":name})
}
pub(super) fn item_missing() -> WebError {
    WebError(StatusCode::NOT_FOUND, "404 Not found")
}

pub(super) fn forbidden() -> WebError {
    WebError(StatusCode::FORBIDDEN, "Insufficient permissions")
}
pub(super) fn validate_text(value: &str, max: usize, required: bool) -> WebResult<()> {
    if value.len() > max || value.contains('\0') || (required && value.trim().is_empty()) {
        return Err(bad_request("Missing or invalid text"));
    }
    Ok(())
}

#[derive(sqlx::FromRow, Deserialize)]
pub(super) struct Issue {
    issue_type: String,
    imported_from: String,
    discussion_locked: Option<bool>,
    confidential: bool,
    upvotes: i64,
    downvotes: i64,
    id: i64,
    pub(super) iid: i64,
    title: String,
    description: String,
    description_is_null: bool,
    author: String,
    author_id: i64,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    is_closed: bool,
    start_date: Option<NaiveDate>,
    due_date: Option<NaiveDate>,
    closed_at: Option<DateTime<Utc>>,
    closed_by: Option<String>,
    closer_id: Option<i64>,
    note_count: i64,
    milestone: Option<Value>,
    labels: Vec<String>,
    assignee_id: Option<i64>,
    assignee_name: Option<String>,
}
impl Issue {
    fn web_url(&self, app: &App, path: &str) -> String {
        format!("{}{path}/-/work_items/{}", app.origin, self.iid)
    }

    async fn project_response(&self, app: &App, ctx: &Context) -> WebResult<Value> {
        Self::project_responses(&app.db, app, ctx, std::slice::from_ref(self))
            .await?
            .pop()
            .ok_or_else(item_missing)
    }

    async fn project_responses<'c>(
        db: impl sqlx::PgExecutor<'c>,
        app: &App,
        ctx: &Context,
        issues: &[Self],
    ) -> WebResult<Vec<Value>> {
        if issues.is_empty() {
            return Ok(Vec::new());
        }
        // Query only the visible page, preserving its order even after pagination.
        let ids: Vec<_> = issues.iter().map(|issue| issue.id).collect();
        #[derive(sqlx::FromRow)]
        struct PageStats {
            #[sqlx(flatten)]
            time: super::graphql::time_tracking::Stats,
            merge_requests_count: i64,
        }
        let stats: Vec<PageStats> = sqlx::query_as(
            "SELECT i.time_estimate, spent.total_time_spent, spent.count,
               (SELECT count(*) FROM (
                    SELECT l.review_id FROM merge_closing_links l WHERE l.issue_id=i.id
                    UNION
                    SELECT c.review_id FROM review_closing_candidates c
                    WHERE c.issue_id=i.id AND forge_repository_code_readable(i.project_id,$2)
                      AND NOT EXISTS (SELECT FROM review_activity a
                                      WHERE a.review_id=c.review_id AND a.action='accepted')
                ) links JOIN reviews r ON r.id=links.review_id
                WHERE r.project_id=i.project_id
                  AND forge_merge_requests_available(r.project_id,$2)
                  AND ($2<>'' OR EXISTS (
                      SELECT FROM forge_projects p WHERE p.id=r.project_id AND p.ready
                        AND p.visibility='public' AND p.merge_requests_access_level='enabled'
                  ))) AS merge_requests_count
             FROM unnest($1::bigint[]) WITH ORDINALITY AS page(id, pos)
             JOIN forge_issues i ON i.id=page.id
             CROSS JOIN LATERAL (
                 SELECT coalesce(sum(t.time_spent),0)::int AS total_time_spent, count(*) AS count
                 FROM timelogs t WHERE t.issue_id=i.id
             ) spent ORDER BY page.pos",
        )
        .bind(&ids)
        .bind(&ctx.actor)
        .fetch_all(db)
        .await
        .map_err(internal)?;
        if stats.len() != issues.len() {
            return Err(item_missing());
        }
        Ok(issues
            .iter()
            .zip(stats)
            .map(|(issue, stats)| {
                let mut body = issue.project_json(app, ctx);
                body["time_stats"] = stats.time.json().0;
                body["merge_requests_count"] = stats.merge_requests_count.into();
                body
            })
            .collect())
    }

    fn project_json(&self, app: &App, ctx: &Context) -> Value {
        // API::Entities::Issue omits the client-specific user_permissions extension.
        let path = format!("{}/{}", ctx.project.owner, ctx.project.name);
        let mut body = self.entity(app, &path, ctx.project.api_id);
        // CE's presenter returns null when no Service Desk sender is stored.
        body["service_desk_reply_to"] = Value::Null;
        body["task_completion_status"] = json!(
            super::graphql::TaskCompletionStatus::from_description(&self.description)
        );
        // CE 19.6.2 API::Entities::Issue uses !issue.tasks? for both legacy fields.
        let no_tasks = body["task_completion_status"]["count"] == 0;
        body["has_tasks"] = json!(no_tasks);
        if no_tasks {
            body["task_status"] = json!(if self.description.trim().is_empty() {
                ""
            } else {
                "0 of 0 checklist items completed"
            });
        }
        // CE only reads a stored severity for incidents.
        if self.issue_type != "incident" {
            body["severity"] = json!("UNKNOWN");
        }
        // Within the issue's own project, no namespace or project prefix is needed.
        let references = &mut body["references"];
        references["relative"] = references["short"].clone();
        // CE keeps the key on unmoved issues. No local move destination is stored.
        body["moved_to_id"] = Value::Null;
        body["_links"] = self.links(app, ctx.project.api_id);
        body
    }

    pub(super) fn links(&self, app: &App, project_api_id: i64) -> Value {
        let project = format!("{}api/v4/projects/{project_api_id}", app.origin);
        let url = format!("{project}/issues/{}", self.iid);
        // CE only links a readable duplicate target. These issues store no duplicate relation.
        json!({
            "self": url,
            "notes": format!("{url}/notes"),
            "award_emoji": format!("{url}/award_emoji"),
            "project": project,
            "closed_as_duplicate_of": null
        })
    }

    pub(super) fn json(&self, app: &App, ctx: &Context) -> Value {
        let path = format!("{}/{}", ctx.project.owner, ctx.project.name);
        self.json_at(
            app,
            &path,
            ctx.project.api_id,
            ctx.may_update_kind(&self.issue_type) && ctx.may_edit(&self.author),
            ctx.may_update_kind(&self.issue_type) && ctx.can_set_issue_metadata(),
            ctx.may_delete(ctx.actor == self.author, &self.issue_type),
        )
    }

    pub(super) fn json_at(
        &self,
        app: &App,
        path: &str,
        project_id: i64,
        can_edit: bool,
        can_set_metadata: bool,
        can_delete: bool,
    ) -> Value {
        let mut body = self.entity(app, path, project_id);
        body["user_permissions"] = json!({
            "can_update":can_edit,"can_set_issue_metadata":can_set_metadata,"can_delete":can_delete
        });
        body
    }

    pub(super) fn entity(&self, app: &App, path: &str, project_id: i64) -> Value {
        let reference = format!("#{}", self.iid);
        let url = self.web_url(app, path);
        let assignee = self
            .assignee_id
            .zip(self.assignee_name.as_ref())
            .map(|(id, name)| super::profiles::basic(app, id, name));
        json!({"id":self.id,"iid":self.iid,"project_id":project_id,"title":self.title,
            "imported":self.imported_from!="none","imported_from":self.imported_from,
            "discussion_locked":self.discussion_locked,
            "type":self.issue_type.to_uppercase(),
            "description":(!self.description_is_null).then_some(&self.description),"issue_type":self.issue_type,"confidential":self.confidential,"upvotes":self.upvotes,"downvotes":self.downvotes,"state":if self.is_closed {"closed"} else {"opened"},
            "author":super::profiles::basic(app,self.author_id,&self.author),"created_at":self.created_at,"updated_at":self.updated_at,
            "start_date":self.start_date,"due_date":self.due_date,"closed_at":self.closed_at,"closed_by":self.closer_id.zip(self.closed_by.as_ref()).map(|(id,name)|super::profiles::basic(app,id,name)),
            "web_url":url,"user_notes_count":self.note_count,"labels":self.labels,"milestone":self.milestone.clone().map(|m|super::milestones::body_at(app,path,m)),"assignee":assignee,"assignees":assignee.iter().collect::<Vec<_>>(),"references":{"short":reference,"full":format!("{path}{reference}")}})
    }
}

async fn read_issue(db: &mut PgConnection, project: Uuid, iid: i64) -> WebResult<Issue> {
    sqlx::query_as("SELECT * FROM issue_details WHERE project_id=$1 AND iid=$2")
        .bind(project)
        .bind(iid)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

#[derive(Deserialize)]
pub(super) struct IssueQuery {
    confidential: Option<bool>,
    #[serde(flatten)]
    milestone: super::milestones::Filter,
    #[serde(flatten)]
    pagination: Pagination,
    state: Option<String>,
    search: Option<String>,
    sort: Option<String>,
    order_by: Option<String>,
    #[serde(flatten)]
    metadata: super::metadata::Filter,
}

pub(super) fn direction(input: Option<&str>) -> WebResult<&'static str> {
    match input.unwrap_or("desc") {
        "asc" => Ok("ASC"),
        "desc" => Ok("DESC"),
        _ => Err(bad_request("Invalid sort direction")),
    }
}
pub(super) async fn snapshot(pool: &PgPool) -> WebResult<Transaction<'static, Postgres>> {
    let mut tx = pool.begin().await.map_err(internal)?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    Ok(tx)
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<IssueQuery>,
) -> WebResult<Response> {
    list_for(&app, &headers, &id, &uri, q, None).await
}
pub(super) async fn in_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, num)): Path<(String, i64)>,
    Query(q): Query<IssueQuery>,
) -> WebResult<Response> {
    list_for(&app, &headers, &id, &uri, q, Some(num)).await
}
async fn list_for(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    uri: &axum::http::Uri,
    q: IssueQuery,
    fixed: Option<i64>,
) -> WebResult<Response> {
    let ctx = if fixed.is_some() {
        Context::load(app, headers, id).await?
    } else {
        Context::issue_reader_for(app, super::viewer(app, headers).await?, id).await?
    };
    let page = q.pagination.validate()?;
    let closed = match q.state.as_deref().unwrap_or("all") {
        "all" => None,
        "opened" => Some(false),
        "closed" => Some(true),
        _ => return Ok(parameter_error("state does not have a valid value").into_response()),
    };
    let order = match q.order_by.as_deref().unwrap_or("created_at") {
        "created_at" => "created_at",
        "updated_at" => "updated_at",
        _ => return Ok(parameter_error("order_by does not have a valid value").into_response()),
    };
    let Ok(dir) = direction(q.sort.as_deref()) else {
        return Ok(parameter_error("sort does not have a valid value").into_response());
    };
    let search = q.search.as_deref().unwrap_or("");
    let (label_count, labels) = q.metadata.labels();
    let (assigned, assignee) = q.metadata.assignee()?;
    let (requested_milestone, milestone_name) = q.milestone.values()?;
    let milestone = fixed.or(requested_milestone);
    let mut iids = Vec::new();
    if fixed.is_none() {
        // Query<IssueQuery> cannot preserve repeated iids[] as a list.
        for (key, values) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        {
            if matches!(key.as_ref(), "iids" | "iids[]") {
                iids.extend(
                    values
                        .trim_end_matches(',')
                        .split_terminator(',')
                        .map(|s| s.trim().parse::<i64>().unwrap_or_default()),
                );
            }
        }
    }
    let filter = "WHERE project_id=$1 AND ($2::boolean IS NULL OR is_closed=$2)
        AND ($3='' OR strpos(lower(title),lower($3))>0 OR strpos(lower(description),lower($3))>0)
        AND ($4::boolean IS NULL OR (cardinality(labels)>0)=$4) AND labels @> $5::text[]
        AND ($6::boolean IS NULL OR (assignee_id IS NOT NULL)=$6)
        AND ($7::bigint IS NULL OR assignee_id=$7) AND ($8::text IS NULL OR assignee_name=$8)
        AND ($9::bigint IS NULL OR ($9=-1 AND milestone_id IS NOT NULL) OR coalesce(milestone_id,0)=$9)
        AND ($10::text IS NULL OR milestone_title=$10) AND ($12::boolean IS NULL OR confidential=$12)
        AND (cardinality($13::bigint[])=0 OR iid=ANY($13))";
    let mut tx = snapshot(&app.db).await?;
    if let Some(num) = fixed {
        super::milestones::data(&mut tx, ctx.project.id, num).await?;
    }
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM forge_readable_issues($11,$1) {filter}"
    ))
    .bind(ctx.project.id)
    .bind(closed)
    .bind(search)
    .bind(label_count)
    .bind(&labels)
    .bind(assigned)
    .bind(assignee)
    .bind(q.metadata.assignee_username.as_deref())
    .bind(milestone)
    .bind(milestone_name)
    .bind(&ctx.actor)
    .bind(q.confidential)
    .bind(&iids)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Issue> = sqlx::query_as(&format!(
        "SELECT * FROM forge_readable_issues($11,$1) {filter} ORDER BY {order} {dir}, iid {dir} LIMIT $14 OFFSET $15"
    ))
    .bind(ctx.project.id)
    .bind(closed)
    .bind(search)
    .bind(label_count)
    .bind(&labels)
    .bind(assigned)
    .bind(assignee)
    .bind(q.metadata.assignee_username.as_deref()).bind(milestone).bind(milestone_name).bind(&ctx.actor).bind(q.confidential)
    .bind(&iids)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let body = if fixed.is_some() {
        rows.iter().map(|row| row.json(app, &ctx)).collect()
    } else {
        Issue::project_responses(&mut *tx, app, &ctx, &rows).await?
    };
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, uri, body, total as u64)
}

pub(super) async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let ctx = Context::issue_reader_for(&app, super::viewer(&app, &headers).await?, &id).await?;

    let mut body =
        sqlx::query_as::<_, Issue>("SELECT * FROM forge_readable_issues($1,$2) WHERE iid=$3")
            .bind(&ctx.actor)
            .bind(ctx.project.id)
            .bind(iid)
            .fetch_optional(&app.db)
            .await
            .map_err(internal)?
            .ok_or_else(item_missing)?
            .project_response(&app, &ctx)
            .await?;
    body["subscribed"] = json!(
        super::notifications::subscribed(
            &app.db,
            &ctx.actor,
            ctx.project.id,
            super::metadata::Kind::Issue,
            iid
        )
        .await?
    );
    Ok(Json(body))
}

// CE considers assignees, then notes and system activity, then the author.
// Check each participant's current access before counting or slicing the list.
// The caller's ability to see an internal note is a separate condition.
const PARTICIPANTS: &str = "FROM issue_details i
    JOIN LATERAL (
        SELECT DISTINCT ON (username) username, priority, ordinal FROM (
            SELECT i.assignee_name AS username, 0 AS priority, 0::bigint AS ordinal
            UNION ALL
            SELECT n.author, CASE WHEN n.system THEN 2 ELSE 1 END, n.id
            FROM issue_activity n WHERE n.issue_id=i.id
              AND (NOT n.internal OR forge_can_read_internal_issue_notes($2,i.project_id))
            UNION ALL SELECT i.author, 3, 0
        ) sources ORDER BY username,priority,ordinal
    ) people ON true
    JOIN accounts u ON u.username=people.username
    WHERE i.id=$1 AND EXISTS(
        SELECT FROM forge_visible_projects(u.username) p WHERE p.id=i.project_id
          AND (NOT i.confidential OR greatest(p.direct_level,p.group_level)>=15)
    )";

pub(super) async fn participants(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(paging): Query<Pagination>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let project = super::find_from_connection(&mut *tx, &actor, &id, super::VISIBLE_PROJECTS)
        .await
        .map_err(project_error)?;
    let ctx = Context::with_project(actor, project)?;
    let issue = ctx.readable_issue_id(&mut tx, iid).await?;
    let page = paging.validate()?;
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {PARTICIPANTS}"))
        .bind(issue)
        .bind(&ctx.actor)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    type Entry = (i64, String, String, Option<String>, bool, bool);
    let rows: Vec<Entry> = sqlx::query_as(&format!(
        "SELECT u.api_id,u.username,
                CASE WHEN u.resource_bot AND $2='' THEN '****'
                     ELSE coalesce(u.display_name,u.username) END,
                {},u.blocked,coalesce(u.login_locked_until>statement_timestamp(),false)
         {PARTICIPANTS}
         ORDER BY people.priority,people.ordinal,u.api_id LIMIT $3 OFFSET $4",
        super::profiles::PUBLIC_EMAIL
    ))
    .bind(issue)
    .bind(&ctx.actor)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let users = rows
        .into_iter()
        .map(|(id, username, name, email, blocked, locked)| {
            let mut user =
                super::profiles::public_account(&app, id, &username, name, email, blocked);
            user["locked"] = Value::Bool(locked);
            user
        })
        .collect();
    page.response(&app.origin, &uri, users, total as u64)
}

#[derive(Default, Deserialize)]
pub(super) struct NewIssue {
    #[serde(skip)]
    pub(super) move_after_id: Option<i64>,
    #[serde(skip)]
    pub(super) label_ids: Vec<i64>,
    pub(super) issue_type: Option<String>,
    #[serde(default)]
    confidential: bool,
    #[serde(flatten)]
    metadata: super::labels::Changes,
    #[serde(flatten)]
    pub(super) assignment: super::members::Assignment,
    pub(super) milestone_id: Option<i64>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) start_date: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) due_date: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    title: Option<Option<String>>,
    description: Option<String>,
}
pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    crate::v4::input::Input(input): crate::v4::input::Input<NewIssue>,
) -> super::input::WriteResult<(StatusCode, Json<Value>)> {
    let (ctx, issue) = create_report(&app, &headers, &id, input).await?;
    let mut body = issue.project_response(&app, &ctx).await?;
    body["subscribed"] = json!(true);
    Ok((StatusCode::CREATED, Json(body)))
}

pub(super) async fn create_report(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    mut input: NewIssue,
) -> super::input::WriteResult<(Context, Issue)> {
    let (actor, token) = authenticated_v4(&app.db, headers)
        .await
        .map_err(project_error)?;
    let ctx = Context::issue_reader_for(app, actor, id).await?;
    if ctx.member_level().is_none() {
        if ctx.project.visibility != "public" {
            return Err(project_error(missing()).into());
        }
        // CE allows a nonmember to report an issue or task, including a confidential
        // one. It ignores scheduling, assignment and labels, and downgrades incidents.
        input = NewIssue {
            title: input.title,
            description: input.description,
            confidential: input.confidential,
            issue_type: input.issue_type.filter(|kind| kind != "incident"),
            ..NewIssue::default()
        };
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_write(&mut tx).await?;
    crate::access::lock_token(&mut tx, &ctx.actor, &token).await?;
    let issue = create_locked(app, &mut tx, &ctx, input).await?;
    tx.commit().await.map_err(internal)?;
    Ok((ctx, issue))
}

impl NewIssue {
    pub(super) fn text(title: &str, description: &str) -> Self {
        Self::report(title.to_owned(), Some(description.to_owned()), false)
    }

    pub(super) fn report(title: String, description: Option<String>, confidential: bool) -> Self {
        Self {
            title: Some(Some(title)),
            description,
            confidential,
            ..Self::default()
        }
    }
}

// Both the REST token and linked ChatOps identity are checked under the caller's
// transaction. Keep issue numbering, quick actions and events atomic with it.
pub(super) async fn create_locked(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    ctx: &Context,
    mut input: NewIssue,
) -> super::input::WriteResult<Issue> {
    ctx.require_issue_write(tx, None).await?;
    let title = input
        .title
        .as_ref()
        .ok_or_else(|| parameter_error("title is missing"))?;
    let title = validate_title(title)?;
    let description = input.description.as_deref().unwrap_or_default();
    validate_text(description, 65536, false)?;
    let commands = resources::Commands::extract(description.trim_end());
    let issue_type = issue_type(input.issue_type.as_deref())?.unwrap_or("issue");
    let start_date = super::milestones::date(input.start_date)?.flatten();
    let due_date = super::milestones::date(input.due_date)?.flatten();
    validate_dates(start_date, due_date)?;
    if input.assignment.requested() || input.milestone_id.is_some() {
        ctx.require_writer()?;
    }
    if input.metadata.requested() || !input.label_ids.is_empty() {
        ctx.require_writer()?;
        super::labels::lock(tx, ctx.project.id).await?;
        if !input.label_ids.is_empty() {
            let names: Vec<String> = sqlx::query_scalar(
                "SELECT name FROM project_labels WHERE id=ANY($1) AND NOT archived
                 AND forge_planning_scope($2,project_id,group_id) FOR SHARE",
            )
            .bind(&input.label_ids)
            .bind(ctx.project.id)
            .fetch_all(&mut **tx)
            .await
            .map_err(internal)?;
            if names.len() != input.label_ids.len() {
                return Err(parameter_error("Invalid label selection").into());
            }
            input.metadata = super::labels::Changes::for_push(names, vec![]);
        }
    }
    let milestone =
        super::milestones::resolve(tx, ctx.project.id, input.milestone_id.unwrap_or(0)).await?;
    let iid:i64=sqlx::query_scalar("INSERT INTO issue_counters(project_id,last_iid) VALUES($1,1)
        ON CONFLICT(project_id) DO UPDATE SET last_iid=issue_counters.last_iid+1 RETURNING last_iid")
        .bind(ctx.project.id).fetch_one(&mut **tx).await.map_err(internal)?;
    sqlx::query(
        "INSERT INTO forge_issues(project_id,iid,title,description,author,milestone_id,due_date,confidential,issue_type,description_is_null,start_date) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
    )
    .bind(ctx.project.id)
    .bind(iid)
    .bind(title)
    .bind(commands.body.as_ref())
    .bind(&ctx.actor).bind(milestone).bind(due_date).bind(input.confidential).bind(issue_type)
    .bind(input.description.is_none())
    .bind(start_date)
    .execute(&mut **tx)
    .await
    .map_err(internal)?;
    commands.apply(tx, ctx, iid, true).await?;
    input
        .metadata
        .apply(tx, ctx.project.id, super::metadata::Kind::Issue, iid)
        .await?;
    input
        .assignment
        .apply(
            tx,
            ctx.project.id,
            super::metadata::Kind::Issue,
            iid,
            &ctx.actor,
        )
        .await?;
    if input.metadata.requested() || milestone.is_some() {
        Assignments::default()
            .record(tx, Kind::Issue, ctx.project.id, iid, &ctx.actor)
            .await?;
    }
    let issue = read_issue(tx, ctx.project.id, iid).await?;
    if let Some(anchor) = input.move_after_id
        && ctx.can_set_issue_metadata()
    {
        super::boards::position_new(tx, ctx, issue.id, anchor).await?;
    }
    super::notifications::created(
        tx,
        ctx.project.id,
        super::metadata::Kind::Issue,
        iid,
        &ctx.actor,
        &issue.title,
        &issue.description,
    )
    .await?;
    if webhook::enabled(tx, ctx.project.id, Some(issue.confidential)).await? {
        webhook::enqueue(
            app,
            tx,
            &webhook::Project::from(&ctx.project),
            &ctx.actor,
            &issue,
            webhook::Change::Created,
        )
        .await?;
    }
    Ok(issue)
}

#[derive(Default, Deserialize)]
pub(super) struct Edit {
    issue_type: Option<String>,
    discussion_locked: Option<bool>,
    confidential: Option<bool>,
    #[serde(flatten)]
    metadata: super::labels::Changes,
    #[serde(flatten)]
    assignment: super::members::Assignment,
    pub(super) milestone_id: Option<i64>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) start_date: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) due_date: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    title: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    description: Option<Option<String>>,
    state_event: Option<String>,
}
// Serialize link and visibility changes so a parent and a child cannot pass
// opposite confidentiality checks against each other's pre-update state.
pub(super) async fn lock_hierarchy(db: &mut PgConnection, project: Uuid) -> WebResult<()> {
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1::uuid::text,257))")
        .bind(project)
        .execute(db)
        .await
        .map_err(internal)?;
    Ok(())
}

async fn confidentiality_error(
    db: &mut PgConnection,
    project: Uuid,
    iid: i64,
    confidential: bool,
) -> WebResult<Option<&'static str>> {
    let conflict: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM forge_issues i JOIN work_item_parent_links l
          ON i.id=CASE WHEN $3 THEN l.parent_id ELSE l.child_id END
          JOIN issues related ON related.id=CASE WHEN $3 THEN l.child_id ELSE l.parent_id END
          WHERE i.project_id=$1 AND i.iid=$2 AND related.confidential<>$3)",
    )
    .bind(project)
    .bind(iid)
    .bind(confidential)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    Ok(conflict.then_some(if confidential {
        "A confidential issue must have only confidential children. Make any child items confidential and try again."
    } else {
        "A non-confidential issue cannot have a confidential parent."
    }))
}

fn validate_title(value: &Option<String>) -> super::input::WriteResult<&str> {
    let title = value.as_deref().unwrap_or_default().trim();
    let message = if title.is_empty() {
        "can't be blank"
    } else if title.chars().count() > 255 {
        "is too long (maximum is 255 characters)"
    } else {
        if title.contains('\0') {
            return Err(bad_request("Missing or invalid text").into());
        }
        return Ok(title);
    };
    Err((
        StatusCode::BAD_REQUEST,
        Json(json!({"message":{"title":[message]}})),
    )
        .into())
}

fn validate_dates(
    start: Option<NaiveDate>,
    due: Option<NaiveDate>,
) -> super::input::WriteResult<()> {
    if start.zip(due).is_some_and(|(start, due)| start > due) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":{"due_date":["must be greater than or equal to start date"]}})),
        )
            .into());
    }
    Ok(())
}

fn issue_type(value: Option<&str>) -> super::input::WriteResult<Option<&'static str>> {
    match value {
        None | Some("test_case") => Ok(None),
        Some("issue") => Ok(Some("issue")),
        Some("task") => Ok(Some("task")),
        Some("incident") => Ok(Some("incident")),
        Some(_) => Err(parameter_error("issue_type does not have a valid value").into()),
    }
}

pub(super) async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    super::input::Input(input): super::input::Input<Edit>,
) -> super::input::WriteResult<Response> {
    let (ctx, issue) = edit_report(&app, &headers, &id, iid, None, input).await?;
    let mut body = issue.project_response(&app, &ctx).await?;
    body["subscribed"] = json!(
        super::notifications::subscribed(
            &app.db,
            &ctx.actor,
            ctx.project.id,
            super::metadata::Kind::Issue,
            iid
        )
        .await?
    );
    Ok(Json(body).into_response())
}

impl Edit {
    pub(super) fn work_item(
        title: Option<Option<String>>,
        description: Option<String>,
        event: Option<&str>,
    ) -> Self {
        Self {
            title,
            description: description.map(Some),
            state_event: event.map(str::to_owned),
            ..Self::default()
        }
    }
}

pub(super) async fn edit_report(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    iid: i64,
    expected_id: Option<i64>,
    mut input: Edit,
) -> super::input::WriteResult<(Context, Issue)> {
    let (actor, token) = authenticated_v4(&app.db, headers)
        .await
        .map_err(project_error)?;
    let ctx = Context::issue_reader_for(app, actor, id).await?;
    if ctx.member_level().is_none() {
        // CE limits a public issue author without membership to content and state.
        // Omitted and forbidden metadata must never clear the current values.
        input = Edit {
            title: input.title,
            description: input.description,
            state_event: input.state_event,
            ..Edit::default()
        };
    } else if ctx.permission == Permission::Plan {
        input.issue_type = None;
    }
    // A Guest may schedule a new report but cannot reschedule a saved one.
    if !ctx.can_set_issue_metadata() {
        input.start_date = None;
        input.due_date = None;
        input.discussion_locked = None;
    }
    let issue_type = issue_type(input.issue_type.as_deref())?;
    let title = input.title.as_ref().map(validate_title).transpose()?;
    if let Some(Some(description)) = &input.description {
        validate_text(description, 65536, false)?;
    }
    let changes_assignment = input.assignment.requested();
    let changes_metadata =
        changes_assignment || input.milestone_id.is_some() || input.metadata.requested();
    let updates_details = changes_metadata
        || input.description.is_some()
        || input.title.is_some()
        || input.start_date.is_some()
        || input.due_date.is_some()
        || input.issue_type.is_some();
    let mut confidentiality_only =
        input.confidential.is_some() && input.state_event.is_none() && !updates_details;
    let close = match input.state_event.as_deref() {
        Some("close") => Some(true),
        Some("reopen") => Some(false),
        None => None,
        _ => return Err(parameter_error("state_event does not have a valid value").into()),
    };
    let start_date = super::milestones::date(input.start_date)?;
    let due_date = super::milestones::date(input.due_date)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_write(&mut tx).await?;
    ctx.require_issue_write(&mut tx, Some(iid)).await?;
    if input.confidential.is_some() || input.issue_type.is_some() {
        lock_hierarchy(&mut tx, ctx.project.id).await?;
    }
    if changes_metadata && !ctx.can_set_issue_metadata() {
        return Err(forbidden().into());
    }
    if input.metadata.requested() {
        super::labels::lock(&mut tx, ctx.project.id).await?;
    }
    let milestone =
        super::milestones::resolve(&mut tx, ctx.project.id, input.milestone_id.unwrap_or(0))
            .await?;
    #[derive(sqlx::FromRow)]
    struct LockedIssue {
        author: String,
        is_closed: bool,
        issue_type: String,
        title: String,
        description: String,
        description_is_null: bool,
        start_date: Option<NaiveDate>,
        due_date: Option<NaiveDate>,
    }
    let LockedIssue {
        author,
        is_closed: was_closed,
        issue_type: old_type,
        title: old_title,
        description: old_description,
        description_is_null: was_null,
        start_date: old_start,
        due_date: old_due,
    } = sqlx::query_as(
        "SELECT author,is_closed,issue_type,title,description,description_is_null,start_date,due_date
         FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE",
    )
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(item_missing)?;
    let actual_id = ctx.readable_issue_id(&mut tx, iid).await?;
    if expected_id.is_some_and(|id| id != actual_id) {
        return Err(item_missing().into());
    }
    if changes_assignment {
        input
            .assignment
            .lock_assignee_and_actor(&mut tx, ctx.project.id, &ctx.actor)
            .await?;
    }
    crate::access::lock_token(&mut tx, &ctx.actor, &token).await?;
    if ctx.permission == Permission::Guest {
        if confidentiality_only && !ctx.may_edit(&author) {
            let assigned: bool = sqlx::query_scalar(
                "SELECT coalesce(assignee_name=$3,false) FROM issue_details WHERE project_id=$1 AND iid=$2",
            )
            .bind(ctx.project.id)
            .bind(iid)
            .bind(&ctx.actor)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
            confidentiality_only = assigned;
        }
        // CE accepts the request from an eligible Guest and preserves the flag.
        input.confidential = None;
    }

    if !ctx.may_update_kind(&old_type) || !(ctx.may_edit(&author) || confidentiality_only) {
        return Err(forbidden().into());
    }
    validate_dates(start_date.unwrap_or(old_start), due_date.unwrap_or(old_due))?;
    if let Some(value) = input.confidential
        && let Some(message) = confidentiality_error(&mut tx, ctx.project.id, iid, value).await?
    {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":{"base":[message]}})),
        )
            .into());
    }
    if let Some(kind) = issue_type
        && kind != old_type
        && (kind == "task" || old_type == "task")
    {
        let reason = if kind == "task" {
            "can not be changed to Task"
        } else {
            "can not be changed from Task"
        };
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":{"work_item_type_id":[reason]}})),
        )
            .into());
    }
    let previous = if webhook::enabled(&mut tx, ctx.project.id, None).await? {
        let issue = read_issue(&mut tx, ctx.project.id, iid).await?;
        Some(
            webhook::Snapshot::load(app, &mut tx, ctx.project.id, ctx.project.api_id, &issue)
                .await?,
        )
    } else {
        None
    };
    let assignments = if input.metadata.requested() || input.milestone_id.is_some() {
        Some(Assignments::load(&mut tx, Kind::Issue, ctx.project.id, iid).await?)
    } else {
        None
    };
    let labels_changed = input
        .metadata
        .apply(&mut tx, ctx.project.id, super::metadata::Kind::Issue, iid)
        .await?;
    let assignment_changed = input
        .assignment
        .apply(
            &mut tx,
            ctx.project.id,
            super::metadata::Kind::Issue,
            iid,
            &ctx.actor,
        )
        .await?;
    let commands = input
        .description
        .as_ref()
        .map(|value| resources::Commands::extract(value.as_deref().unwrap_or_default().trim_end()));
    if let Some(commands) = &commands {
        commands.apply(&mut tx, &ctx, iid, false).await?;
    }
    let changed = sqlx::query(
        "UPDATE forge_issues SET title=coalesce($3,title),description=coalesce($4,description),
        description_is_null=coalesce($15,description_is_null),
        issue_type=coalesce($13,issue_type),
        discussion_locked=coalesce($14,discussion_locked),
        is_closed=coalesce($5,is_closed),confidential=coalesce($12,confidential),
        closed_at=CASE WHEN $5 AND NOT is_closed THEN now() WHEN NOT $5 THEN NULL ELSE closed_at END,
        closed_by=CASE WHEN $5 AND NOT is_closed THEN $6 WHEN NOT $5 THEN NULL ELSE closed_by END,
        milestone_id=CASE WHEN $8 THEN $9 ELSE milestone_id END,
        start_date=CASE WHEN $16 THEN $17 ELSE start_date END,
        due_date=CASE WHEN $10 THEN $11 ELSE due_date END,
        updated_at=now() WHERE project_id=$1 AND iid=$2 AND (
        $7 OR confidential IS DISTINCT FROM coalesce($12,confidential) OR ($8 AND milestone_id IS DISTINCT FROM $9) OR title IS DISTINCT FROM coalesce($3,title) OR description IS DISTINCT FROM coalesce($4,description) OR
        ($16 AND start_date IS DISTINCT FROM $17) OR ($10 AND due_date IS DISTINCT FROM $11) OR ($5::boolean IS NOT NULL AND $5<>is_closed)
        OR issue_type IS DISTINCT FROM coalesce($13,issue_type)
        OR discussion_locked IS DISTINCT FROM coalesce($14,discussion_locked)
        OR description_is_null IS DISTINCT FROM coalesce($15,description_is_null))",
    )
    .bind(ctx.project.id)
    .bind(iid)
    .bind(title)
    .bind(commands.as_ref().map(|command| command.body.as_ref()))
    .bind(close)
    .bind(&ctx.actor)
    .bind(labels_changed || assignment_changed)
    .bind(input.milestone_id.is_some())
    .bind(milestone)
    .bind(due_date.is_some())
    .bind(due_date.flatten())
    .bind(input.confidential)
    .bind(issue_type)
    .bind(input.discussion_locked)
    .bind(input.description.as_ref().map(Option::is_none))
    .bind(start_date.is_some())
    .bind(start_date.flatten())
    .execute(&mut *tx)
    .await
    .map_err(internal)?
    .rows_affected()
        != 0;
    if let Some(assignments) = assignments {
        assignments
            .record(&mut tx, Kind::Issue, ctx.project.id, iid, &ctx.actor)
            .await?;
    }
    let issue = read_issue(&mut tx, ctx.project.id, iid).await?;
    if changed && (input.title.is_some() || input.description.is_some()) {
        // Compare the stored values under the row lock. Retrying an edit or
        // applying a metadata-only quick action must not add another note.
        sqlx::query(
            "INSERT INTO issue_edit_events(issue_id,author,old_title,new_title)
             SELECT $1::bigint,$2::text,$3::text,$4::text WHERE $3 <> $4
             UNION ALL SELECT $1,$2,NULL,NULL WHERE $5",
        )
        .bind(actual_id)
        .bind(&ctx.actor)
        .bind(&old_title)
        .bind(&issue.title)
        .bind(old_description != issue.description || was_null != issue.description_is_null)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
        super::notifications::edited(
            &mut tx,
            ctx.project.id,
            super::metadata::Kind::Issue,
            iid,
            &ctx.actor,
            (&old_title, &old_description),
            (&issue.title, &issue.description),
        )
        .await?;
    }
    edit_events(
        app,
        &mut tx,
        &ctx,
        &issue,
        was_closed,
        previous.filter(|_| changed),
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok((ctx, issue))
}

// The caller holds the visible issue row for update. ChatOps requires the
// project-wide update permission even if the linked user authored the issue.
pub(super) async fn close_locked(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    ctx: &Context,
    issue: &Issue,
) -> WebResult<Option<Issue>> {
    if !ctx.can_set_issue_metadata() || !ctx.may_update_kind(&issue.issue_type) {
        return Err(forbidden());
    }
    if issue.is_closed {
        return Ok(None);
    }
    let previous = if webhook::enabled(tx, ctx.project.id, Some(issue.confidential)).await? {
        Some(webhook::Snapshot::load(app, tx, ctx.project.id, ctx.project.api_id, issue).await?)
    } else {
        None
    };
    sqlx::query(
        "UPDATE forge_issues SET is_closed=true,closed_at=now(),closed_by=$3,updated_at=now()
        WHERE project_id=$1 AND id=$2",
    )
    .bind(ctx.project.id)
    .bind(issue.id)
    .bind(&ctx.actor)
    .execute(&mut **tx)
    .await
    .map_err(internal)?;
    let closed = read_issue(tx, ctx.project.id, issue.iid).await?;
    edit_events(app, tx, ctx, &closed, false, previous).await?;
    Ok(Some(closed))
}

async fn edit_events(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    ctx: &Context,
    issue: &Issue,
    was_closed: bool,
    previous: Option<webhook::Snapshot>,
) -> WebResult<()> {
    let (state_event, action) = match (was_closed, issue.is_closed) {
        (false, true) => (Some("closed"), "close"),
        (true, false) => (Some("reopened"), "reopen"),
        _ => (None, "update"),
    };
    if let Some(state) = state_event {
        super::notifications::state_change(
            tx,
            ctx.project.id,
            super::metadata::Kind::Issue,
            issue.iid,
            &ctx.actor,
            issue.is_closed,
        )
        .await?;
        sqlx::query("INSERT INTO issue_state_events(issue_id,author,state) VALUES($1,$2,$3)")
            .bind(issue.id)
            .bind(&ctx.actor)
            .bind(state)
            .execute(&mut **tx)
            .await
            .map_err(internal)?;
    }
    if let Some(previous) = previous {
        webhook::enqueue(
            app,
            tx,
            &webhook::Project::from(&ctx.project),
            &ctx.actor,
            issue,
            webhook::Change::Edited { action, previous },
        )
        .await?;
    }
    Ok(())
}

pub(super) async fn move_on_board(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    ctx: &Context,
    iid: i64,
    removed_labels: &[i64],
    to_label: Option<i64>,
    close: bool,
) -> WebResult<i64> {
    let before = read_issue(tx, ctx.project.id, iid).await?;
    if removed_labels.is_empty() && to_label.is_none() && close == before.is_closed {
        return Ok(before.id);
    }
    let previous = if webhook::enabled(tx, ctx.project.id, Some(before.confidential)).await? {
        Some(webhook::Snapshot::load(app, tx, ctx.project.id, ctx.project.api_id, &before).await?)
    } else {
        None
    };
    let assignments = Assignments::load(tx, Kind::Issue, ctx.project.id, iid).await?;
    if !removed_labels.is_empty() {
        sqlx::query(
            "DELETE FROM issue_labels WHERE project_id=$1 AND issue_iid=$2 AND label_id=ANY($3)",
        )
        .bind(ctx.project.id)
        .bind(iid)
        .bind(removed_labels)
        .execute(&mut **tx)
        .await
        .map_err(internal)?;
    }
    if let Some(label) = to_label {
        sqlx::query(
            "INSERT INTO issue_labels(project_id,issue_iid,label_id) VALUES($1,$2,$3)
            ON CONFLICT DO NOTHING",
        )
        .bind(ctx.project.id)
        .bind(iid)
        .bind(label)
        .execute(&mut **tx)
        .await
        .map_err(internal)?;
    }
    sqlx::query("UPDATE issues SET is_closed=$2,updated_at=now(),
        closed_at=CASE WHEN $2 AND NOT is_closed THEN now() WHEN NOT $2 THEN NULL ELSE closed_at END,
        closed_by=CASE WHEN $2 AND NOT is_closed THEN $3 WHEN NOT $2 THEN NULL ELSE closed_by END WHERE id=$1")
        .bind(before.id).bind(close).bind(&ctx.actor).execute(&mut **tx).await.map_err(internal)?;
    assignments
        .record(tx, Kind::Issue, ctx.project.id, iid, &ctx.actor)
        .await?;
    let after = read_issue(tx, ctx.project.id, iid).await?;
    edit_events(app, tx, ctx, &after, before.is_closed, previous).await?;
    Ok(after.id)
}

pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (actor, token) = crate::access::authenticated_v4(&app.db, &headers)
        .await
        .map_err(project_error)?;
    let ctx = Context::issue_reader_for(&app, actor, &project).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_write(&mut tx).await?;
    ctx.require_issue_write(&mut tx, Some(iid)).await?;
    if ctx.member_level().is_none() {
        return Err(project_error(missing()));
    }
    let (id, updated, is_author, kind): (i64, DateTime<Utc>, bool, String) = sqlx::query_as(
        "SELECT id,updated_at,author=$1,issue_type FROM forge_issues WHERE project_id=$2 AND iid=$3 FOR UPDATE",
    )
    .bind(&ctx.actor)
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::NOT_FOUND, "404 Issue Not Found"))?;
    ctx.readable_issue_id(&mut tx, iid).await.map_err(|error| {
        if error.0 == StatusCode::NOT_FOUND {
            WebError(error.0, "404 Issue Not Found")
        } else {
            error
        }
    })?;
    crate::access::lock_token(&mut tx, &ctx.actor, &token).await?;
    if !ctx.may_delete(is_author, &kind) {
        return Err(forbidden());
    }
    super::require_unmodified_since(&headers, updated)?;
    // Early schemas retain these three foreign keys without ON DELETE CASCADE.
    for statement in [
        "DELETE FROM merge_issue_targets WHERE issue_id=$1",
        "DELETE FROM merge_closing_links WHERE issue_id=$1",
        "DELETE FROM issue_notes WHERE issue_id=$1",
    ] {
        sqlx::query(statement)
            .bind(id)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    sqlx::query("DELETE FROM recently_viewed_items WHERE project_id=$1 AND kind='issue' AND target_number=$2")
        .bind(ctx.project.id).bind(iid).execute(&mut *tx).await.map_err(internal)?;
    sqlx::query("DELETE FROM issues WHERE id=$1")
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
