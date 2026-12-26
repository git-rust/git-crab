use super::{
    Pagination, input::WriteError, issues, merge_requests, metadata::Kind, parameter_error,
};
use crate::{
    App,
    access::{Permission, WebResult, identify_v4, internal, missing},
    repository::Repo,
    reviews,
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/issues/{iid}/todo",
            post(mark).layer(Extension(Kind::Issue)),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/todo",
            post(mark).layer(Extension(Kind::Review)),
        )
        .route("/todos", get(list))
        .route("/todos/mark_as_done", post(done_all))
        .route("/todos/{id}/mark_as_done", post(done))
        .route("/user_counts", get(user_counts))
}

pub(crate) fn dashboard() -> Router<App> {
    Router::new()
        .route("/api/dashboard/todo-counts", get(counts))
        .route(
            "/api/dashboard/assigned-issues",
            get(assigned).layer(Extension(Kind::Issue)),
        )
        .route(
            "/api/dashboard/assigned-merge-requests",
            get(assigned).layer(Extension(Kind::Review)),
        )
}

#[derive(sqlx::FromRow)]
struct Target {
    project_number: i64,
    project_name: String,
    project_path: String,
    target_id: i64,
    iid: i64,
    title: String,
    description: String,
    query: String,
}

const TARGET_FIELDS: &str = "p.api_id AS project_number,p.display_name AS project_name,
    p.owner||'/'||p.name AS project_path,i.target_id,i.iid,i.title,i.description,i.query";

impl Target {
    fn url(&self, app: &App) -> String {
        if self.query.starts_with("?review=") {
            return format!(
                "{}{}/-/merge_requests/{}",
                app.origin, self.project_path, self.iid
            );
        }
        format!("{}{}{}", app.origin, self.project_path, self.query)
    }

    fn json(&self, app: &App) -> Value {
        json!({"id":self.target_id,"iid":self.iid,"project_id":self.project_number,
            "title":self.title,"description":self.description,"web_url":self.url(app)})
    }
}

async fn assigned(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    OriginalUri(uri): OriginalUri,
    Query(paging): Query<Pagination>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = paging.validate()?;
    let table = kind.prefix();
    let from = format!(
        "FROM {table}_assignees a JOIN personal_targets i
        ON i.project_id=a.project_id AND i.iid=a.{table}_iid AND i.kind=$2
        JOIN project_access p ON p.id=i.project_id AND p.actor=$1
        WHERE coalesce(a.member_name,a.owner_name)=$1
          AND forge_thread_visible($1,i.project_id,CASE WHEN i.kind='Issue' THEN i.iid END,
               CASE WHEN i.kind='MergeRequest' THEN i.iid END,NULL)"
    );
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {from}"))
        .bind(&actor)
        .bind(kind.name())
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Target> = sqlx::query_as(&format!(
        "SELECT {TARGET_FIELDS} {from}
        ORDER BY i.created_at DESC,i.target_id DESC LIMIT $3 OFFSET $4"
    ))
    .bind(&actor)
    .bind(kind.name())
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let entries = rows
        .iter()
        .map(|target| json!({"target":target.json(&app),"project_path":target.project_path}))
        .collect();
    page.response(&app.origin, &uri, entries, total as u64)
}

#[derive(sqlx::FromRow)]
pub(super) struct Todo {
    pub(super) id: i64,
    note_id: Option<i64>,
    note_body: Option<String>,
    author_name: String,
    author_id: i64,
    action: String,
    kind: String,
    created_at: DateTime<Utc>,
    done_at: Option<DateTime<Utc>>,
    project_slug: String,
    project_description: Option<String>,
    project_created_at: DateTime<Utc>,
    namespace_full_name: String,
    issue: Option<sqlx::types::Json<issues::Issue>>,
    #[sqlx(flatten)]
    target: Target,
}

impl Todo {
    fn json(&self, app: &App) -> Value {
        let target = if let Some(issue) = &self.issue {
            let mut body = issue.entity(app, &self.target.project_path, self.target.project_number);
            let project = format!(
                "{}api/v4/projects/{}",
                app.origin, self.target.project_number
            );
            let url = format!("{project}/issues/{}", issue.iid);
            body["_links"] = json!({
                "self":url, "notes":format!("{url}/notes"),
                "award_emoji":format!("{url}/award_emoji"), "project":project,
                "closed_as_duplicate_of":null
            });
            body
        } else {
            self.target.json(app)
        };
        let mut target_url = target["web_url"].as_str().unwrap_or_default().to_owned();
        if let Some(note) = self.note_id {
            target_url.push_str(&format!("#note_{note}"));
        }
        json!({"id":self.id,"project":{"id":self.target.project_number,"name":self.target.project_name,
            "path_with_namespace":self.target.project_path,"path":self.project_slug,
            "name_with_namespace":format!("{} / {}",self.namespace_full_name,self.target.project_name),
            "description":self.project_description,"created_at":self.project_created_at},"author":super::profiles::basic(app,self.author_id,&self.author_name),
            "action_name":self.action,"target_type":self.kind,"target":target,
            "target_url":target_url,"body":self.note_body.as_ref().unwrap_or(&self.target.title),
            "state":if self.done_at.is_some() {"done"} else {"pending"},
            "created_at":self.created_at,"updated_at":self.done_at.unwrap_or(self.created_at)})
    }
}

pub(super) const TODO_FROM: &str = "FROM personal_todos t JOIN accounts u ON u.username=t.author_name
    JOIN LATERAL forge_visible_projects(t.username) p ON p.id=t.project_id
    JOIN namespaces n ON n.id=p.namespace_id
    JOIN projects todo_project ON todo_project.id=t.project_id
    LEFT JOIN issue_notes note ON note.id=t.issue_note_id LEFT JOIN review_comments c ON c.id=t.review_note_id
    JOIN personal_targets i ON i.project_id=t.project_id AND
        ((i.kind='Issue' AND i.iid=t.issue_iid) OR (i.kind='MergeRequest' AND i.iid=t.review_iid))
    WHERE t.username=$1 AND forge_thread_visible($1,t.project_id,t.issue_iid,t.review_iid,t.issue_note_id)";
const TODO_FIELDS: &str = "t.id,t.author_name,u.api_id AS author_id,t.action,i.kind,t.created_at,t.done_at,coalesce(note.id,c.id) AS note_id,coalesce(note.body,c.body) AS note_body,
    p.name AS project_slug,todo_project.created_at AS project_created_at,
    CASE WHEN NOT todo_project.description_is_null THEN p.description END AS project_description,
    (SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality)
     FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
     JOIN namespaces ancestor ON ancestor.id=k.id) AS namespace_full_name,
    (SELECT to_jsonb(d) FROM forge_readable_issues($1,t.project_id) d
     WHERE t.issue_iid IS NOT NULL AND d.iid=t.issue_iid) AS issue";

pub(super) async fn notify(
    conn: &mut sqlx::PgConnection,
    project: uuid::Uuid,
    kind: Kind,
    iid: i64,
    recipient: &str,
    author: &str,
    action: &str,
) -> WebResult<()> {
    if recipient != author {
        let column = kind.prefix();
        sqlx::query(&format!(
            "INSERT INTO personal_todos(username,author_name,project_id,{column}_iid,action)
            VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING"
        ))
        .bind(recipient)
        .bind(author)
        .bind(project)
        .bind(iid)
        .bind(action)
        .execute(conn)
        .await
        .map_err(internal)?;
    }
    Ok(())
}

// CE merge_requests_helper.rb supplies these lists and an instance-relative
// two-week window for the Merged tab. Vue handles grouping and all rendering.
pub(super) async fn merge_requests_page(app: &App, actor: &str) -> WebResult<String> {
    let (role, drafts): (bool, bool) = sqlx::query_as(
        "SELECT mr_dashboard_role_based,mr_dashboard_show_drafts
         FROM work_item_user_preferences WHERE username=$1",
    )
    .bind(actor)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .unwrap_or((false, true));
    let (kind, active) = if role {
        (
            "role_based",
            include_str!("../../web/dashboard/merge_requests_role.json"),
        )
    } else {
        (
            "action_based",
            include_str!("../../web/dashboard/merge_requests_workflow.json"),
        )
    };
    let active = active.replace(r#""@SHOW_DRAFTS@""#, if drafts { "true" } else { "false" });
    let after = (Utc::now() - chrono::Duration::weeks(2))
        .to_rfc3339_opts(chrono::SecondsFormat::Secs, false);
    Ok(include_str!("../../web/dashboard/merge_requests.html")
        .replace("@ACTIVE@", &crate::web::escape(&active))
        .replace("@LIST_TYPE@", kind)
        .replace("@SHOW_DRAFTS@", if drafts { "true" } else { "false" })
        .replace(
            "@MERGED_TITLE@",
            if role {
                "Assigned"
            } else {
                "Your merge requests"
            },
        )
        .replace("@MERGED_AFTER@", &after))
}

pub(super) const AWAKE: &str = "(t.snoozed_until IS NULL OR t.snoozed_until<=now())";

pub(super) async fn todos_page(app: &App, actor: &str, lang: &str) -> WebResult<String> {
    let any: bool = sqlx::query_scalar(&format!("SELECT EXISTS(SELECT 1 {TODO_FROM})"))
        .bind(actor)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    if any {
        return Ok(include_str!("../../web/dashboard/todos.html")
            .replace("@USERNAME@", &crate::web::escape(actor)));
    }
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let title = text(
        "Your To-Do List shows what to work on next",
        "Список дел показывает, над чем работать дальше",
    );
    let description = text(
        "When an issue or merge request is assigned to you, or when you receive a <strong>@mention</strong> in a comment, this automatically triggers a new item in your To-Do List.",
        "Когда вам назначают задачу или запрос на слияние или вы получаете <strong>@упоминание</strong> в комментарии, в вашем списке дел автоматически появляется новый пункт.",
    );
    let hint = text(
        "It's how you always know what to work on next.",
        "Так вы всегда будете знать, над чем работать дальше.",
    );
    Ok(include_str!("../../web/dashboard/todos_empty.html")
        .replace("@TITLE@", title)
        .replace("@DESCRIPTION@", description)
        .replace("@HINT@", hint))
}

async fn counts(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let counts: Value = sqlx::query_scalar(&format!("SELECT coalesce(jsonb_object_agg(action,n),'{{}}'::jsonb)
        FROM (SELECT t.action,count(*) AS n {TODO_FROM} AND t.done_at IS NULL AND {AWAKE} GROUP BY t.action) counts"))
        .bind(actor).fetch_one(&app.db).await.map_err(internal)?;
    Ok(Json(counts))
}

async fn user_counts(State(app): State<App>, headers: HeaderMap) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let counts = account_counts(&app, &actor).await?;
    Ok(([(header::CACHE_CONTROL, "private, no-store")], Json(counts)).into_response())
}

pub(crate) async fn navigation_counts(app: &App, actor: &str) -> WebResult<Value> {
    let last_update = Utc::now().timestamp_millis();
    let mut counts = account_counts(app, actor).await?;
    counts["last_update"] = json!(last_update);
    Ok(counts)
}

async fn account_counts(app: &App, actor: &str) -> WebResult<Value> {
    let mut tx = issues::snapshot(&app.db).await?;
    let todos: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) {TODO_FROM} AND t.done_at IS NULL AND {AWAKE}"
    ))
    .bind(actor)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let assigned_issues: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM issue_assignees a JOIN projects p ON p.id=a.project_id
         JOIN LATERAL forge_readable_issues($1,p.id) i ON i.iid=a.issue_iid
         WHERE coalesce(a.member_name,a.owner_name)=$1 AND NOT i.is_closed
           AND NOT p.archived AND p.deletion_marked_at IS NULL
           AND NOT forge_group_pending_deletion(p.namespace_id)",
    )
    .bind(actor)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    // The default CE dashboard lists authored and assigned requests without a
    // reviewer in Assigned, and requests awaiting this caller in Review requested.
    let candidates: Vec<NavigationReview> = sqlx::query_as(
        "SELECT r.project_id,r.id,r.source_branch,a.role,
                reviewer.username IS NULL AS assigned,
                approval.head_sha AS approved_head
         FROM reviews r JOIN forge_readable_projects($1) a ON a.id=r.project_id
         JOIN projects p ON p.id=r.project_id
         LEFT JOIN review_assignees assignee ON assignee.project_id=r.project_id AND assignee.review_iid=r.iid
         LEFT JOIN review_reviewers reviewer ON reviewer.project_id=r.project_id AND reviewer.review_iid=r.iid
         LEFT JOIN review_approvals approval ON approval.review_id=r.id AND approval.username=$1
         WHERE ((r.author=$1 OR coalesce(assignee.member_name,assignee.owner_name)=$1) AND reviewer.username IS NULL
                 OR reviewer.username=$1)
            AND r.imported_state IS NULL AND NOT p.archived AND p.deletion_marked_at IS NULL
           AND NOT forge_group_pending_deletion(p.namespace_id)
            AND forge_merge_requests_available(p.id,$1)
         ORDER BY r.project_id",
    )
    .bind(actor)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;

    let mut assigned = 0;
    let mut review_requested = 0;
    for group in candidates.chunk_by(|a, b| a.project_id == b.project_id) {
        let project = &group[0];
        let repo = Repo::authorized(
            app,
            actor.to_owned(),
            project.project_id,
            Permission::from_role(&project.role)?.max(Permission::Read),
        )?;
        let inactive = merge_requests::states(&app.db, &repo).await?;
        for candidate in group {
            if inactive.contains_key(&candidate.id) {
                continue;
            }
            if candidate.assigned {
                assigned += 1;
            } else if candidate.pending(&app.db, &repo).await? {
                review_requested += 1;
            }
        }
    }
    Ok(json!({
        "merge_requests": assigned,
        "assigned_merge_requests": assigned,
        "review_requested_merge_requests": review_requested,
        "assigned_issues": assigned_issues,
        "todos": todos
    }))
}

#[derive(sqlx::FromRow)]
struct NavigationReview {
    project_id: Uuid,
    id: Uuid,
    source_branch: String,
    role: String,
    assigned: bool,
    approved_head: Option<String>,
}

impl NavigationReview {
    async fn pending(&self, db: &sqlx::PgPool, repo: &Repo) -> WebResult<bool> {
        let Some(approval) = self.approved_head.as_ref() else {
            return Ok(true);
        };
        let reference = reviews::review_tip(db, repo, self.id, &self.source_branch, false).await?;
        Ok(reviews::object(repo, &reference).await?.as_ref() != Some(approval))
    }
}

async fn one(conn: &mut sqlx::PgConnection, actor: &str, id: i64) -> WebResult<Todo> {
    sqlx::query_as(&format!(
        "SELECT {TARGET_FIELDS},{TODO_FIELDS} {TODO_FROM} AND t.id=$2"
    ))
    .bind(actor)
    .bind(id)
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

// `Todo.action_names` and `TodosFinder.todo_types` of CE 19.6.2. A value that GitCrab never
// records is still a valid filter which matches nothing.
const ACTIONS: &[&str] = &[
    "assigned",
    "review_requested",
    "mentioned",
    "build_failed",
    "marked",
    "approval_required",
    "unmergeable",
    "directly_addressed",
    "member_access_requested",
    "review_submitted",
    "review_approved",
    "review_changes_requested",
    "ssh_key_expired",
    "ssh_key_expiring_soon",
    "transfer_failed",
];
const TARGET_TYPES: &[&str] = &[
    "Commit",
    "Issue",
    "WorkItem",
    "MergeRequest",
    "DesignManagement::Design",
    "AlertManagement::Alert",
    "Namespace",
    "Project",
    "Key",
    "WikiPage::Meta",
];
// As in CE, a group covers the projects of its subgroups and never a personal namespace.
// `$n` stands for the number of the bound parameter.
const IN_GROUP: &str =
    "($n::bigint IS NULL OR (n.kind='group' AND n.traversal_ids @> ARRAY[$n::bigint]))";

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    paging: Pagination,
    state: Option<String>,
    project_id: Option<i64>,
    author_id: Option<i64>,
    group_id: Option<i64>,
    #[serde(rename = "type")]
    kind: Option<String>,
    action: Option<String>,
}

impl Filter {
    /// Whether finished reminders are wanted, once CE would accept every listed value.
    fn finished(&self) -> Result<bool, (StatusCode, Json<Value>)> {
        let allows = |value: &Option<String>, values: &[&str]| {
            value.as_deref().is_none_or(|value| values.contains(&value))
        };
        if !allows(&self.state, &["pending", "done"]) {
            return Err(parameter_error("state does not have a valid value"));
        }
        if !allows(&self.action, ACTIONS) {
            return Err(parameter_error("action does not have a valid value"));
        }
        if !allows(&self.kind, TARGET_TYPES) {
            return Err(parameter_error("type does not have a valid value"));
        }
        Ok(self.state.as_deref() == Some("done"))
    }
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> Result<Response, WriteError> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = q.paging.validate()?;
    let complete = q.finished()?;
    let in_group = IN_GROUP.replace("$n", "$7");
    let filter = format!(
        "{TODO_FROM} AND (t.done_at IS NOT NULL)=$2 AND {AWAKE} AND ($3::bigint IS NULL OR p.api_id=$3)
        AND ($4::text IS NULL OR i.kind=$4) AND ($5::text IS NULL OR t.action=$5) AND ($6::bigint IS NULL OR u.api_id=$6)
        AND {in_group}"
    );
    let mut tx = issues::snapshot(&app.db).await?;
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(complete)
        .bind(q.project_id)
        .bind(&q.kind)
        .bind(&q.action)
        .bind(q.author_id)
        .bind(q.group_id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Todo> = sqlx::query_as(&format!(
        "SELECT {TARGET_FIELDS},{TODO_FIELDS} {filter}
        ORDER BY t.id DESC LIMIT $8 OFFSET $9"
    ))
    .bind(&actor)
    .bind(complete)
    .bind(q.project_id)
    .bind(&q.kind)
    .bind(&q.action)
    .bind(q.author_id)
    .bind(q.group_id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(page.response(
        &app.origin,
        &uri,
        rows.iter().map(|t| t.json(&app)).collect(),
        total as u64,
    )?)
}

async fn mark(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Extension(kind): Extension<Kind>,
) -> WebResult<Response> {
    Ok(match create_todo(&app, &headers, &id, iid, kind).await? {
        Some(todo) => (StatusCode::CREATED, Json(todo.json(&app))).into_response(),
        None => StatusCode::NOT_MODIFIED.into_response(),
    })
}

pub(super) async fn create_todo(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    iid: i64,
    kind: Kind,
) -> WebResult<Option<Todo>> {
    let ctx = issues::Context::load(app, headers, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock(&mut tx).await?;
    let target: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM personal_targets i JOIN project_access p ON p.id=i.project_id
        WHERE p.actor=$1 AND i.project_id=$2 AND i.iid=$3 AND i.kind=$4
            AND forge_thread_visible($1,i.project_id,CASE WHEN i.kind='Issue' THEN i.iid END,
               CASE WHEN i.kind='MergeRequest' THEN i.iid END,NULL))",
    )
    .bind(&ctx.actor)
    .bind(ctx.project.id)
    .bind(iid)
    .bind(kind.name())
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if !target {
        return Err(missing());
    }
    let column = kind.prefix();
    let todo: Option<i64> = sqlx::query_scalar(&format!(
        "INSERT INTO personal_todos(username,author_name,project_id,{column}_iid)
        VALUES($1,$1,$2,$3) ON CONFLICT DO NOTHING RETURNING id"
    ))
    .bind(&ctx.actor)
    .bind(ctx.project.id)
    .bind(iid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let created = match todo {
        Some(id) => Some(one(&mut tx, &ctx.actor, id).await?),
        None => None,
    };
    tx.commit().await.map_err(internal)?;
    Ok(created)
}

async fn done_all(
    State(app): State<App>,
    headers: HeaderMap,
    Query(q): Query<Filter>,
) -> Result<StatusCode, WriteError> {
    let actor = identify_v4(&app.db, &headers).await?;
    if q.finished()? {
        return Ok(StatusCode::NO_CONTENT);
    }
    let in_group = IN_GROUP.replace("$n", "$6");
    sqlx::query(&format!("UPDATE personal_todos SET done_at=now() WHERE id IN (SELECT t.id {TODO_FROM}
          AND t.done_at IS NULL AND {AWAKE} AND ($2::bigint IS NULL OR p.api_id=$2)
          AND ($3::text IS NULL OR i.kind=$3) AND ($4::text IS NULL OR t.action=$4) AND ($5::bigint IS NULL OR u.api_id=$5)
          AND {in_group})"))
        .bind(actor).bind(q.project_id).bind(q.kind).bind(q.action).bind(q.author_id).bind(q.group_id)
        .execute(&app.db).await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn done(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<Response> {
    let todo = complete_todo(&app, &headers, id).await?;
    Ok((StatusCode::CREATED, Json(todo.json(&app))).into_response())
}

pub(super) async fn complete_todo(app: &App, headers: &HeaderMap, id: i64) -> WebResult<Todo> {
    let actor = identify_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query(
        "UPDATE personal_todos t SET done_at=coalesce(done_at,now()),snoozed_until=NULL WHERE id=$1 AND username=$2
        AND forge_thread_visible($2,t.project_id,t.issue_iid,t.review_iid,t.issue_note_id)",
    )
    .bind(id)
    .bind(&actor)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let todo = one(&mut tx, &actor, id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(todo)
}
