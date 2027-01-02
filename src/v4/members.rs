mod web;
pub(crate) use web::browser_routes;
pub(super) use web::group_page;

use super::{
    PROJECT_MEMBERSHIP, Pagination, bad_request, find_from_connection,
    input::Input,
    issues::{Context, snapshot},
    profiles::{PUBLIC_EMAIL, public_account},
};
use crate::membership::{Expiry, expiry};
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use uuid::Uuid;

pub(super) async fn transaction(
    app: &App,
    headers: &HeaderMap,
) -> WebResult<(String, Transaction<'static, Postgres>)> {
    let (actor, digest) = crate::access::authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock(&mut tx).await?;
    crate::access::lock_token(&mut tx, &actor, &digest).await?;
    Ok((actor, tx))
}

pub(super) async fn managed_project(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
) -> WebResult<super::Project> {
    use crate::access::Permission;
    let project = find_from_connection(&mut *conn, actor, id, super::READABLE_PROJECTS).await?;
    if Permission::from_role(&project.role)? < Permission::Maintain {
        return Err(super::issues::forbidden());
    }
    super::lifecycle::writable(conn, project.id).await?;
    Ok(project)
}

#[derive(Clone, Copy)]
pub(super) struct Inherited(pub bool);
impl Inherited {
    fn level(self) -> &'static str {
        if self.0 {
            "greatest(p.direct_level,p.group_level)"
        } else {
            "p.direct_level"
        }
    }
}
#[derive(sqlx::FromRow)]
struct Member {
    id: i64,
    username: String,
    name: String,
    access_level: i32,
    created_at: Option<chrono::DateTime<chrono::Utc>>,
    expires_at: Option<chrono::NaiveDate>,
    creator_id: Option<i64>,
    creator_username: Option<String>,
    creator_name: Option<String>,
    creator_email: Option<String>,
    creator_locked: bool,
}
impl Member {
    fn json(self, app: &App) -> Value {
        let mut member = super::profiles::basic(app, self.id, &self.username);
        member["name"] = json!(self.name);
        member["access_level"] = json!(self.access_level);
        if let Some(created) = self.created_at {
            member["created_at"] =
                json!(created.to_rfc3339_opts(chrono::SecondsFormat::Millis, true));
        }
        if let (Some(id), Some(username), Some(name)) =
            (self.creator_id, self.creator_username, self.creator_name)
        {
            let mut creator = public_account(app, id, &username, name, self.creator_email, false);
            creator["locked"] = json!(self.creator_locked);
            member["created_by"] = creator;
        }
        member["expires_at"] = json!(self.expires_at);
        member
    }
}
#[derive(Deserialize)]
pub(super) struct List {
    #[serde(flatten)]
    pagination: Pagination,
    query: Option<String>,
}
// CE's CommaSeparatedToIntegerArray accepts both a CSV string and repeated
// array parameters. Read the original URI so repeated array entries survive.
pub(super) fn user_ids(uri: &axum::http::Uri) -> Vec<i64> {
    fn number(value: &str) -> i64 {
        // Ruby String#to_i takes the decimal prefix. A non-number must not
        // turn a present filter into an unrestricted list.
        let s = value.trim_start();
        let bytes = s.as_bytes();
        let mut end = usize::from(s.starts_with(['+', '-']));
        while bytes.get(end).is_some_and(u8::is_ascii_digit) {
            end += 1;
            if bytes.get(end) == Some(&b'_') && bytes.get(end + 1).is_some_and(u8::is_ascii_digit) {
                end += 1;
            }
        }
        s[..end].replace('_', "").parse().unwrap_or_default()
    }

    let mut ids = Vec::new();
    for (field, values) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        match field.as_ref() {
            "user_ids" => ids.clear(),
            "user_ids[]" => {}
            _ => continue,
        }
        ids.extend(
            values
                .trim_end_matches(',')
                .split_terminator(',')
                .map(number),
        );
    }
    ids
}

const FROM: &str = "FROM project_membership p JOIN accounts a ON a.username=p.actor";
// Only an active direct grant can identify its creator. An inherited role
// must never expose an expired grant or an invited group's membership.
const DIRECT: &str = "LEFT JOIN members m ON m.project_id=p.id AND m.username=p.actor
     AND forge_project_member_level(m.role)=p.direct_level AND forge_membership_active(m.expires_at)";
const CREATOR: &str = "LEFT JOIN accounts u ON u.api_id=m.created_by_id AND NOT u.blocked";

// The project membership check grants access to the direct source only.
// Do not disclose a group bot's display name to readers outside its private group.
fn select_members(tail: std::fmt::Arguments<'_>) -> String {
    format!(
        "SELECT a.api_id AS id,a.username,coalesce(a.display_name,a.username) AS name,
         u.api_id AS creator_id,u.username AS creator_username,
         CASE WHEN u.resource_bot AND NOT EXISTS (
             SELECT FROM resource_token_bots b LEFT JOIN namespaces n ON n.id=b.namespace_id
             WHERE b.username=u.username AND (b.project_id=m.project_id OR n.visibility='public'
                 OR (n.visibility='internal' AND forge_can_read_internal($3))
                 OR EXISTS(SELECT FROM namespace_membership h WHERE h.namespace_id=n.id AND h.actor=$3))
         ) THEN '****' ELSE coalesce(u.display_name,u.username) END AS creator_name,
         CASE WHEN NOT u.resource_bot THEN {PUBLIC_EMAIL} END AS creator_email,
         coalesce(u.login_locked_until>statement_timestamp(),false) AS creator_locked,
         {tail}"
    )
}

// CE prefers the direct membership even when a group grants higher access.
// Personal owners and share-only access have no matching membership here.
const CREATED_AT: &str = "CASE WHEN p.direct_level IS NOT NULL THEN m.created_at
    ELSE
    (SELECT g.created_at FROM namespaces n JOIN group_members g ON g.namespace_id=ANY(n.traversal_ids)
     WHERE n.id=p.namespace_id AND n.kind='group' AND g.username=p.actor
       AND g.access_level=p.group_level AND forge_membership_active(g.expires_at)
     ORDER BY (g.namespace_id=n.id) DESC,g.expires_at DESC NULLS FIRST,g.created_at LIMIT 1)
    END AS created_at";
pub(super) async fn list(
    State(app): State<App>,
    axum::Extension(scope): axum::Extension<Inherited>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<List>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = q.pagination.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let project = find_from_connection(&mut *tx, &actor, &id, PROJECT_MEMBERSHIP).await?;
    let query = q.query.as_deref().unwrap_or("");
    let level = scope.level();
    let all = scope.0;
    let ids = user_ids(&uri);
    // select_members reserves $3 for the actor, unlike the count query.
    let filter = |slot: &str| {
        format!(
            "WHERE p.id=$1 AND {level} IS NOT NULL
         AND (strpos(lower(a.username),lower($2))>0 OR strpos(lower(a.display_name),lower($2))>0)
         AND (cardinality({slot}::bigint[])=0 OR a.api_id=ANY({slot}))"
        )
    };
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FROM} {}", filter("$3")))
        .bind(project.id)
        .bind(query)
        .bind(&ids)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let sql = select_members(format_args!(
        "{CREATED_AT},{level} AS access_level,forge_project_member_expiry(p.id,p.actor,{all}) AS expires_at
        {FROM} {DIRECT} {CREATOR} {}
        ORDER BY a.username LIMIT $5 OFFSET $6", filter("$4")
    ));
    let members: Vec<Member> = sqlx::query_as(&sql)
        .bind(project.id)
        .bind(query)
        .bind(actor)
        .bind(&ids)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        members
            .into_iter()
            .map(|member| member.json(&app))
            .collect(),
        total as u64,
    )
}

pub(super) async fn get(
    State(app): State<App>,
    axum::Extension(scope): axum::Extension<Inherited>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let project = find_from_connection(&mut *tx, &actor, &id, PROJECT_MEMBERSHIP).await?;
    let level = scope.level();
    let all = scope.0;
    let sql = select_members(format_args!(
        "{CREATED_AT},{level} AS access_level,forge_project_member_expiry(p.id,p.actor,{all}) AS expires_at
        {FROM} {DIRECT} {CREATOR} WHERE p.id=$1 AND {level} IS NOT NULL AND a.api_id=$2"
    ));
    let member: Member = sqlx::query_as(&sql)
        .bind(project.id)
        .bind(user)
        .bind(actor)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(member.json(&app)))
}

#[derive(Deserialize)]
#[serde(untagged)]
enum IdList {
    List(Vec<i64>),
    Text(String),
}
#[derive(Default, Deserialize)]
pub(super) struct Assignment {
    assignee_id: Option<i64>,
    assignee_ids: Option<IdList>,
}
impl Assignment {
    pub(super) fn single(id: Option<i64>) -> Self {
        Self {
            assignee_id: id,
            assignee_ids: None,
        }
    }

    pub(super) fn requested(&self) -> bool {
        self.assignee_id.is_some() || self.assignee_ids.is_some()
    }

    pub(super) async fn lock_assignee_and_actor(
        &self,
        conn: &mut PgConnection,
        project: Uuid,
        actor: &str,
    ) -> WebResult<()> {
        // Reciprocal assignments must take the actor and target account locks in the same order.
        sqlx::query(
            "SELECT FROM accounts a WHERE a.username=$1 OR (a.api_id=$2 AND EXISTS (
                SELECT FROM project_access p WHERE p.id=$3 AND p.actor=a.username
             )) ORDER BY a.username FOR NO KEY UPDATE OF a",
        )
        .bind(actor)
        .bind(self.selected()?)
        .bind(project)
        .execute(conn)
        .await
        .map_err(internal)?;
        Ok(())
    }

    fn selected(&self) -> WebResult<Option<i64>> {
        let list = match &self.assignee_ids {
            Some(IdList::List(v)) => Some(v.clone()),
            Some(IdList::Text(v)) if v.trim().is_empty() => Some(vec![]),
            Some(IdList::Text(v)) => Some(
                v.split(',')
                    .map(|s| {
                        s.trim()
                            .parse::<i64>()
                            .map_err(|_| bad_request("Invalid assignee ID"))
                    })
                    .collect::<WebResult<_>>()?,
            ),
            None => None,
        };
        let selected = match list.as_deref() {
            None => self.assignee_id.unwrap_or(0),
            Some([]) => 0,
            Some([id]) => *id,
            _ => return Err(bad_request("Only one assignee is supported")),
        };
        if selected < 0 || self.assignee_id.is_some_and(|id| id != selected) {
            return Err(bad_request("Invalid or conflicting assignee IDs"));
        }
        Ok((selected > 0).then_some(selected))
    }

    pub(super) async fn resolve(
        conn: &mut PgConnection,
        project: Uuid,
        kind: super::metadata::Kind,
        id: i64,
    ) -> WebResult<(String, String)> {
        let scope = match kind {
            super::metadata::Kind::Issue => "project_membership",
            super::metadata::Kind::Review => "project_access",
        };
        sqlx::query_as(&format!(
            "SELECT a.username,p.role FROM {scope} p
            JOIN accounts a ON a.username=p.actor WHERE p.id=$1 AND a.api_id=$2 FOR NO KEY UPDATE OF a"
        ))
        .bind(project)
        .bind(id)
        .fetch_optional(conn)
        .await
        .map_err(internal)?
        .ok_or_else(|| bad_request("Assignee is not a project member"))
    }

    pub(super) async fn apply(
        &self,
        conn: &mut PgConnection,
        project: Uuid,
        kind: super::metadata::Kind,
        iid: i64,
        actor: &str,
    ) -> WebResult<bool> {
        if !self.requested() {
            return Ok(false);
        }
        let table = kind.prefix();
        let Some(id) = self.selected()? else {
            return Ok(sqlx::query(&format!(
                "DELETE FROM {table}_assignees WHERE project_id=$1 AND {table}_iid=$2"
            ))
            .bind(project)
            .bind(iid)
            .execute(conn)
            .await
            .map_err(internal)?
            .rows_affected()
                > 0);
        };
        let (user, role) = Self::resolve(conn, project, kind, id).await?;
        let result=sqlx::query(&format!("INSERT INTO {table}_assignees(project_id,{table}_iid,member_name,owner_name) VALUES($1,$2,$3,$4)
            ON CONFLICT(project_id,{table}_iid) DO UPDATE SET member_name=excluded.member_name,owner_name=excluded.owner_name
            WHERE ({table}_assignees.member_name,{table}_assignees.owner_name) IS DISTINCT FROM (excluded.member_name,excluded.owner_name)"))
            .bind(project).bind(iid).bind((role!="owner").then_some(&user)).bind((role=="owner").then_some(&user))
            .execute(&mut *conn).await.map_err(|err| if err.as_database_error().is_some_and(|e|e.is_foreign_key_violation()){
                bad_request("Assignee is no longer a project member")
            }else{internal(err)})?;
        if result.rows_affected() > 0 {
            super::personal::notify(conn, project, kind, iid, &user, actor, "assigned").await?;
        }
        Ok(result.rows_affected() > 0)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Add {
    #[serde(default, deserialize_with = "expiry")]
    expires_at: Expiry,
    user_id: Option<i64>,
    username: Option<String>,
    access_level: i32,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Edit {
    #[serde(default, deserialize_with = "expiry")]
    expires_at: Expiry,
    access_level: i32,
}
async fn modify(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    user_id: Option<i64>,
    username: Option<String>,
    change: crate::projects::MemberChange,
    expires_at: Expiry,
) -> WebResult<Option<Json<Value>>> {
    let ctx = Context::load(app, headers, id).await?;
    if ctx.permission < crate::access::Permission::Maintain {
        return Err(super::issues::forbidden());
    }
    if user_id.is_some() == username.is_some() {
        return Err(bad_request("Provide one user_id or username"));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    let (uid, user): (i64, String) =
        sqlx::query_as("SELECT api_id,username FROM accounts WHERE api_id=$1 OR username=$2")
            .bind(user_id)
            .bind(username)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    let deleted = matches!(change, crate::projects::MemberChange::Remove { .. });
    crate::projects::change_member(
        &mut tx,
        &ctx.actor,
        &ctx.project.owner,
        &ctx.project.name,
        &user,
        change,
        expires_at,
    )
    .await?;
    let out = if deleted {
        None
    } else {
        let sql = select_members(format_args!(
            "m.created_at,m.expires_at,forge_project_member_level(m.role) AS access_level
             FROM members m JOIN accounts a ON a.username=m.username
             {CREATOR} WHERE m.project_id=$1 AND a.api_id=$2"
        ));
        let row: Member = sqlx::query_as(&sql)
            .bind(ctx.project.id)
            .bind(uid)
            .bind(&ctx.actor)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
        Some(Json(row.json(app)))
    };
    tx.commit().await.map_err(internal)?;
    Ok(out)
}
pub(super) async fn import(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, source)): Path<(String, i64)>,
) -> WebResult<(axum::http::StatusCode, Json<Value>)> {
    let (actor, mut tx) = transaction(&app, &headers).await?;
    let target = managed_project(&mut tx, &actor, &id).await?;
    let source = managed_project(&mut tx, &actor, &source.to_string()).await?;
    if source.id == target.id {
        return Err(bad_request("Choose a different project"));
    }
    // Copy only direct, active grants. Inherited access must still disappear
    // when a user leaves the source group, and bot tokens stay project-scoped.
    let grants: Vec<(String, i32, Option<chrono::NaiveDate>)> = sqlx::query_as(
        "SELECT m.username,forge_project_member_level(m.role),m.expires_at
         FROM members m JOIN accounts a ON a.username=m.username
         WHERE m.project_id=$1 AND m.username<>$2 AND forge_membership_active(m.expires_at)
           AND NOT a.blocked AND NOT a.resource_bot
           AND NOT EXISTS(SELECT FROM members d WHERE d.project_id=$3 AND d.username=m.username
                          AND forge_membership_active(d.expires_at))
         ORDER BY m.username FOR SHARE OF m,a",
    )
    .bind(source.id)
    .bind(&target.owner)
    .bind(target.id)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    for (user, level, expires) in grants {
        crate::projects::change_member(
            &mut tx,
            &actor,
            &target.owner,
            &target.name,
            &user,
            crate::projects::MemberChange::Add(crate::projects::Role::from_level(level)?),
            Some(expires),
        )
        .await?;
    }
    tx.commit().await.map_err(internal)?;
    Ok((
        axum::http::StatusCode::CREATED,
        Json(json!({"status":"success"})),
    ))
}

pub(super) async fn add(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<Add>,
) -> WebResult<(axum::http::StatusCode, Json<Value>)> {
    let role = crate::projects::Role::from_level(input.access_level)?;
    let out = modify(
        &app,
        &headers,
        &id,
        input.user_id,
        input.username,
        crate::projects::MemberChange::Add(role),
        input.expires_at,
    )
    .await?;
    Ok((axum::http::StatusCode::CREATED, out.ok_or_else(missing)?))
}
pub(super) async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
    Json(input): Json<Edit>,
) -> WebResult<Json<Value>> {
    let role = crate::projects::Role::from_level(input.access_level)?;
    modify(
        &app,
        &headers,
        &id,
        Some(user),
        None,
        crate::projects::MemberChange::Set(role),
        input.expires_at,
    )
    .await?
    .ok_or_else(missing)
}
pub(super) async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
) -> WebResult<axum::http::StatusCode> {
    modify(
        &app,
        &headers,
        &id,
        Some(user),
        None,
        crate::projects::MemberChange::Remove { required: true },
        None,
    )
    .await?;
    Ok(axum::http::StatusCode::NO_CONTENT)
}
