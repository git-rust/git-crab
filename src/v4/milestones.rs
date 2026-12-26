use super::{
    Pagination, Project, bad_request,
    group_planning::Scope,
    input::{Input, WriteError, WriteResult},
    issues::{Context, snapshot, validate_text},
};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, internal, lock_token, missing},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use chrono::{DateTime, Datelike, NaiveDate};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) fn body(app: &App, project: &Project, data: Value) -> Value {
    body_at(app, &format!("{}/{}", project.owner, project.name), data)
}

pub(super) fn body_at(app: &App, path: &str, mut data: Value) -> Value {
    let group = data
        .as_object_mut()
        .and_then(|fields| fields.remove("group_path"));
    data["web_url"] = json!(
        if let Some(group) = group.as_ref().and_then(Value::as_str) {
            format!("{}groups/{group}/-/milestones/{}", app.origin, data["iid"])
        } else {
            format!("{}{path}/-/milestones/{}", app.origin, data["iid"])
        }
    );
    data
}
pub(crate) async fn resolve(
    db: &mut PgConnection,
    project: Uuid,
    id: i64,
) -> WebResult<Option<i64>> {
    if id == 0 {
        return Ok(None);
    }
    let id = sqlx::query_scalar(
        "SELECT id FROM project_milestones WHERE id=$1 AND forge_planning_scope($2,project_id,group_id) FOR KEY SHARE",
    )
    .bind(id)
    .bind(project)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(|| bad_request("Unknown project milestone"))?;
    Ok(Some(id))
}
pub(super) async fn data(db: &mut PgConnection, project: Uuid, id: i64) -> WebResult<Value> {
    sqlx::query_scalar("SELECT data FROM milestone_details WHERE id=$1 AND forge_planning_scope($2,project_id,group_id)")
        .bind(id)
        .bind(project)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
}

pub(super) async fn scoped_data(db: &mut PgConnection, scope: Scope, id: i64) -> WebResult<Value> {
    sqlx::query_scalar(
        "SELECT data FROM milestone_details WHERE id=$1 AND (project_id=$2 OR group_id=$3)",
    )
    .bind(id)
    .bind(scope.project())
    .bind(scope.group())
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

#[derive(Deserialize)]
pub(super) struct QueryList {
    #[serde(flatten)]
    pagination: Pagination,
    state: Option<String>,
    search: Option<String>,
    title: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    include_ancestors: bool,
}
pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<QueryList>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let ctx = Context::issue_reader_for(&app, actor, &id).await?;
    let page = q.pagination.validate()?;
    if q.state
        .as_deref()
        .is_some_and(|s| !matches!(s, "active" | "closed"))
    {
        return Err(bad_request("Invalid milestone state"));
    }
    let mut tx = snapshot(&app.db).await?;
    let filter = "WHERE (project_id=$1 OR ($5 AND forge_project_in_group($1,group_id)))
        AND ($2::text IS NULL OR state=$2) AND ($3::text IS NULL OR title=$3)
        AND (strpos(lower(title),lower($4))>0 OR strpos(lower(description),lower($4))>0)";
    let search = q.search.as_deref().unwrap_or("");
    let total: i64 =
        sqlx::query_scalar(&format!("SELECT count(*) FROM project_milestones {filter}"))
            .bind(ctx.project.id)
            .bind(&q.state)
            .bind(&q.title)
            .bind(search)
            .bind(q.include_ancestors)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let rows: Vec<Value> = sqlx::query_scalar(&format!(
        "SELECT data FROM milestone_details {filter} ORDER BY iid DESC,id DESC LIMIT $6 OFFSET $7"
    ))
    .bind(ctx.project.id)
    .bind(&q.state)
    .bind(&q.title)
    .bind(search)
    .bind(q.include_ancestors)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter()
            .map(|v| body(&app, &ctx.project, v))
            .collect(),
        total as u64,
    )
}
pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, num)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let actor = super::viewer(&app, &headers).await?;
    let ctx = Context::issue_reader_for(&app, actor, &id).await?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    Ok(Json(body(
        &app,
        &ctx.project,
        data(&mut conn, ctx.project.id, num).await?,
    )))
}

#[derive(Deserialize)]
pub(super) struct Fields {
    #[serde(default, deserialize_with = "super::present")]
    pub(super) title: Option<Option<String>>,
    pub(super) description: Option<String>,
    pub(super) state_event: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) start_date: Option<Option<String>>,
    #[serde(default, deserialize_with = "super::present")]
    pub(super) due_date: Option<Option<String>>,
}
pub(super) fn date(value: Option<Option<String>>) -> WebResult<Option<Option<NaiveDate>>> {
    value
        .map(|v| {
            v.filter(|v| !v.is_empty())
                .map(|s| {
                    s.parse::<NaiveDate>()
                        .map_err(|_| bad_request("Expected a date in YYYY-MM-DD format"))
                })
                .transpose()
        })
        .transpose()
}

pub(super) fn forbidden() -> WebError {
    WebError(StatusCode::FORBIDDEN, "403 Forbidden")
}

fn validation_error(updating: bool, errors: &[(&str, &str)]) -> WriteError {
    let action = if updating { "update" } else { "create" };
    // CE embeds the model's ordered field errors in a single message.
    let mut fields: Vec<(&str, Vec<&str>)> = Vec::new();
    for &(field, reason) in errors {
        if let Some((_, reasons)) = fields.iter_mut().find(|(name, _)| *name == field) {
            reasons.push(reason);
        } else {
            fields.push((field, vec![reason]));
        }
    }
    let details = fields
        .into_iter()
        .map(|(field, reasons)| format!(":{field}=>{reasons:?}"))
        .collect::<Vec<_>>()
        .join(", ");
    let message = format!("Failed to {action} milestone {{{details}}}");
    (StatusCode::BAD_REQUEST, Json(json!({"message":message}))).into()
}

fn duplicate(updating: bool) -> WriteError {
    validation_error(
        updating,
        &[(
            "title",
            "already being used for another group or project milestone.",
        )],
    )
}

// A project shares titles with its ancestors. Groups also share them with
// descendants, but sibling groups and different projects may reuse a title.
async fn check_title(
    db: &mut PgConnection,
    scope: Scope,
    title: &str,
    id: Option<i64>,
) -> WriteResult<()> {
    // The per-scope unique indexes alone cannot arbitrate a concurrent parent/child write.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 259))")
        .bind(title)
        .execute(&mut *db)
        .await
        .map_err(internal)?;
    let taken: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM project_milestones m
         LEFT JOIN namespaces target ON target.id=$2
         LEFT JOIN namespaces other ON other.id=m.group_id
         WHERE m.title=$3 AND m.id IS DISTINCT FROM $4 AND (
           ($1::uuid IS NOT NULL AND forge_planning_scope($1,m.project_id,m.group_id))
           OR ($2::bigint IS NOT NULL AND (
             m.group_id=ANY(target.traversal_ids) OR $2=ANY(other.traversal_ids)
             OR forge_project_in_group(m.project_id,$2)))))",
    )
    .bind(scope.project())
    .bind(scope.group())
    .bind(title)
    .bind(id)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    if taken {
        return Err(duplicate(id.is_some()));
    }
    Ok(())
}

#[derive(Default, sqlx::FromRow)]
struct Current {
    title: String,
    start_date: Option<NaiveDate>,
    due_date: Option<NaiveDate>,
}

// Milestones use CE's date casting: an explicitly unparseable value clears
// the date, while an omitted key preserves it on update.
fn milestone_date(input: Option<Option<String>>, old: Option<NaiveDate>) -> Option<NaiveDate> {
    let Some(value) = input else { return old };
    let value = value.as_deref()?.trim();
    if let Some((year, _)) = value.split_once('-')
        && year.len() > 4
        && year.bytes().all(|b| b.is_ascii_digit())
    {
        // Chrono requires a sign for years above 9999.
        return format!("+{value}").parse().ok();
    }
    value.parse().ok().or_else(|| {
        DateTime::parse_from_rfc3339(value)
            .ok()
            .map(|dt| dt.date_naive())
    })
}

async fn writer(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Context, sqlx::Transaction<'static, sqlx::Postgres>)> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let ctx = Context::issue_member_for(app, actor, id).await?;
    if ctx.permission < crate::access::Permission::Plan {
        return Err(forbidden());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_membership(&mut tx).await?;
    lock_token(&mut tx, &ctx.actor, &token).await?;
    Ok((ctx, tx))
}

pub(super) async fn save(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    num: Option<i64>,
    fields: Fields,
) -> WriteResult<Value> {
    let (ctx, mut tx) = writer(app, headers, id).await?;
    let record = save_in(&mut tx, Scope::Project(ctx.project.id), num, fields).await?;
    tx.commit().await.map_err(internal)?;
    Ok(body(app, &ctx.project, record))
}

pub(super) async fn save_in(
    db: &mut PgConnection,
    scope: Scope,
    num: Option<i64>,
    fields: Fields,
) -> WriteResult<Value> {
    let current = if let Some(id) = num {
        sqlx::query_as::<_, Current>(
            "SELECT title,start_date,due_date FROM project_milestones
             WHERE (project_id=$1 OR group_id=$2) AND id=$3 FOR UPDATE",
        )
        .bind(scope.project())
        .bind(scope.group())
        .bind(id)
        .fetch_optional(&mut *db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?
    } else {
        Current::default()
    };
    let title = match fields.title.as_ref() {
        Some(value) => value.as_deref().unwrap_or_default().trim(),
        None if num.is_some() => &current.title,
        None => return Err(super::parameter_error("title is missing").into()),
    };
    if title.is_empty() {
        return Err(validation_error(
            num.is_some(),
            &[("title", "can't be blank")],
        ));
    }
    // Leave room for the scope ID and tuple headers in the PostgreSQL B-tree.
    validate_text(title, 2048, true)?;
    if title != current.title {
        check_title(db, scope, title, num).await?;
    }
    if let Some(v) = &fields.description {
        validate_text(v, 65536, false)?;
    }
    let start = milestone_date(fields.start_date, current.start_date);
    let due = milestone_date(fields.due_date, current.due_date);
    let mut errors = Vec::new();
    if start.zip(due).is_some_and(|(start, due)| start >= due) {
        errors.push(("due_date", "must be greater than start date"));
    }
    for (field, date) in [("start_date", start), ("due_date", due)] {
        if date.is_some_and(|day| day.year() > 9999) {
            errors.push((field, "date must not be after 9999-12-31"));
        }
    }
    if !errors.is_empty() {
        return Err(validation_error(num.is_some(), &errors));
    }
    let state = match fields.state_event.as_deref() {
        Some("close") => Some("closed"),
        Some("activate") => Some("active"),
        None => None,
        _ => return Err(bad_request("Unknown milestone state event").into()),
    };
    let id = if let Some(id) = num {
        sqlx::query(
            "UPDATE project_milestones SET title=$2,description=coalesce($3,description),
            state=coalesce($4,state),start_date=$5,due_date=$6,updated_at=now() WHERE id=$1",
        )
        .bind(id)
        .bind(title)
        .bind(fields.description)
        .bind(state)
        .bind(start)
        .bind(due)
        .execute(&mut *db)
        .await
        .map_err(internal)?;
        id
    } else {
        let iid = next_iid(db, scope).await?;
        sqlx::query_scalar("INSERT INTO project_milestones(project_id,group_id,iid,title,description,state,start_date,due_date)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id").bind(scope.project()).bind(scope.group()).bind(iid).bind(title)
            .bind(fields.description.unwrap_or_default()).bind(state.unwrap_or("active")).bind(start).bind(due)
            .fetch_one(&mut *db).await.map_err(internal)?
    };
    Ok(scoped_data(db, scope, id).await?)
}
async fn next_iid(db: &mut PgConnection, scope: Scope) -> WebResult<i64> {
    match scope {
            Scope::Project(id) => sqlx::query_scalar("INSERT INTO milestone_counters(project_id,last_iid) VALUES($1,1)
                ON CONFLICT(project_id) DO UPDATE SET last_iid=milestone_counters.last_iid+1 RETURNING last_iid")
                .bind(id).fetch_one(&mut *db).await,
            Scope::Group(id) => sqlx::query_scalar("INSERT INTO group_milestone_counters(group_id,last_iid) VALUES($1,1)
                ON CONFLICT(group_id) DO UPDATE SET last_iid=group_milestone_counters.last_iid+1 RETURNING last_iid")
                .bind(id).fetch_one(&mut *db).await,
        }.map_err(internal)
}

pub(super) async fn promote(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, num)): Path<(String, i64)>,
) -> WriteResult<Json<u16>> {
    let (project, mut tx) = super::group_planning::promotion(&app, &headers, &id).await?;
    let title: String = sqlx::query_scalar(
        "SELECT title FROM project_milestones WHERE project_id=$1 AND id=$2 FOR UPDATE",
    )
    .bind(project.id)
    .bind(num)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let target = Scope::Group(project.namespace_id);
    check_title(&mut tx, target, &title, Some(num)).await?;
    let iid = next_iid(&mut tx, target).await?;
    sqlx::query("UPDATE project_milestones SET project_id=NULL,group_id=$1,iid=$2,updated_at=now() WHERE id=$3")
        .bind(project.namespace_id).bind(iid).bind(num).execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(200))
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(fields): Input<Fields>,
) -> WriteResult<(StatusCode, Json<Value>)> {
    Ok((
        StatusCode::CREATED,
        Json(save(&app, &headers, &id, None, fields).await?),
    ))
}
pub(super) async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, num)): Path<(String, i64)>,
    Input(fields): Input<Fields>,
) -> WriteResult<Json<Value>> {
    Ok(Json(save(&app, &headers, &id, Some(num), fields).await?))
}
pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, num)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (ctx, mut tx) = writer(&app, &headers, &id).await?;
    let result = sqlx::query("DELETE FROM project_milestones WHERE project_id=$1 AND id=$2")
        .bind(ctx.project.id)
        .bind(num)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Default, Deserialize)]
pub(super) struct Filter {
    milestone_id: Option<String>,
    pub(super) milestone: Option<String>,
}
impl Filter {
    // -1 denotes any assigned milestone; zero means an unassigned issue.
    pub(super) fn values(&self) -> WebResult<(Option<i64>, Option<&str>)> {
        if self.milestone.is_some() && self.milestone_id.is_some() {
            return Err(bad_request("Supply milestone or milestone_id"));
        }
        if let Some(name) = self.milestone.as_deref() {
            return Ok(match name.to_ascii_lowercase().as_str() {
                "none" => (Some(0), None),
                "any" => (Some(-1), None),
                _ => (None, Some(name)),
            });
        }
        Ok((
            match self.milestone_id.as_deref() {
                None | Some("") => None,
                Some(s) if s.eq_ignore_ascii_case("any") => Some(-1),
                Some(s) if s.eq_ignore_ascii_case("none") => Some(0),
                Some(s) => Some(
                    s.parse::<i64>()
                        .ok()
                        .filter(|v| *v > 0)
                        .ok_or_else(|| bad_request("Invalid milestone ID"))?,
                ),
            },
            None,
        ))
    }
}
