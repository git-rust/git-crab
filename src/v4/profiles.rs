mod page;
pub(super) mod projects;
use super::{Pagination, bad_request, issues};
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal, missing},
    import_accounts::Profile,
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, SecondsFormat, Utc};
pub(super) use page::{Navigation, is_page, overview, redirect, routes};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, types::Json as SqlJson};

pub(super) const PUBLIC_EMAIL: &str =
    "CASE WHEN u.public_email = ''
        OR (u.public_email = u.primary_email AND u.primary_email_verified_at IS NOT NULL)
        OR EXISTS(SELECT FROM account_secondary_emails e
                  WHERE e.username=u.username AND e.email=u.public_email AND e.confirmed_at IS NOT NULL)
     THEN u.public_email END";

pub(super) fn basic(app: &App, id: i64, username: &str) -> Value {
    json!({"id":id,"name":username,"username":username,"public_email":null,"state":"active","locked":false,
        "avatar_url":format!("{}api/v4/users/{id}/avatar",app.origin),"web_url":format!("{}{username}",app.origin)})
}

pub(super) fn public_account(
    app: &App,
    id: i64,
    username: &str,
    name: String,
    public_email: Option<String>,
    blocked: bool,
) -> Value {
    let mut user = basic(app, id, username);
    user["name"] = Value::String(name);
    user["public_email"] = json!(public_email);
    if blocked {
        user["state"] = json!("blocked");
    }
    user
}

#[derive(Deserialize)]
pub(super) struct ProjectUsers {
    #[serde(flatten)]
    paging: Pagination,
    search: Option<String>,
}

// CE treats quoted phrases as one term, skips short words and falls back to
// an exact match when none of the terms have at least three characters.
fn name_patterns(query: &str) -> Vec<String> {
    static TERMS: std::sync::LazyLock<regex::Regex> =
        std::sync::LazyLock::new(|| regex::Regex::new(r#""[^"]+"|\S+"#).unwrap());
    let escape = |term: &str| {
        term.replace('\\', "\\\\")
            .replace('%', "\\%")
            .replace('_', "\\_")
    };
    let query = query.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut patterns: Vec<_> = TERMS
        .find_iter(&query)
        .map(|term| term.as_str().trim_matches('"'))
        .filter(|term| term.chars().count() >= 3)
        .map(|term| format!("%{}%", escape(term)))
        .collect();
    if patterns.is_empty() {
        patterns.push(escape(&query));
    }
    patterns
}

pub(super) async fn project_users(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(query): Query<ProjectUsers>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers)
        .await
        .map_err(super::project_error)?;
    let page = query.paging.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let project = super::find_from_connection(&mut *tx, &actor, &id, super::VISIBLE_PROJECTS)
        .await
        .map_err(super::project_error)?;
    let mut skip = Vec::new();
    for (field, ids) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        if matches!(field.as_ref(), "skip_users" | "skip_users[]") {
            skip.extend(
                ids.split(',')
                    .filter_map(|id| id.trim().parse::<i64>().ok()),
            );
        }
    }
    let search = query
        .search
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.strip_prefix('@').unwrap_or(s).to_lowercase());
    let patterns = search.as_deref().map(name_patterns);
    let filter = format!(
        "FROM (SELECT u.api_id,u.username,
                      CASE WHEN u.resource_bot AND $5 THEN '****'
                           ELSE coalesce(u.display_name,u.username) END AS name,
                      {PUBLIC_EMAIL} AS public_email,u.blocked,
                      coalesce(u.login_locked_until>statement_timestamp(),false) AS locked
               FROM project_membership p JOIN accounts u ON u.username=p.actor
               WHERE p.id=$1 AND u.api_id<>ALL($2)) team
         WHERE $3::text IS NULL OR ($3<>'' AND
             (lower(public_email)=$3 OR username ILIKE ALL($4) OR name ILIKE ALL($4)))"
    );
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(project.id)
        .bind(&skip)
        .bind(&search)
        .bind(&patterns)
        .bind(actor.is_empty())
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    type Entry = (i64, String, String, Option<String>, bool, bool);
    let rows: Vec<Entry> = sqlx::query_as(&format!(
        "SELECT * {filter}
         ORDER BY CASE WHEN lower(public_email)=$3 THEN 0 WHEN lower(username)=$3 THEN 1
                       WHEN lower(name)=$3 THEN 2 ELSE 3 END,
                  CASE WHEN $3 IS NOT NULL THEN name END, api_id
         LIMIT $6 OFFSET $7"
    ))
    .bind(project.id)
    .bind(&skip)
    .bind(&search)
    .bind(&patterns)
    .bind(actor.is_empty())
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let users = rows
        .into_iter()
        .map(|(id, username, name, email, blocked, locked)| {
            let mut user = public_account(&app, id, &username, name, email, blocked);
            user["locked"] = Value::Bool(locked);
            user
        })
        .collect();
    page.response(&app.origin, &uri, users, total as u64)
}

#[derive(Deserialize, Default)]
pub(super) struct Directory {
    #[serde(flatten)]
    paging: Pagination,
    username: Option<String>,
    search: Option<String>,
    public_email: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
    exclude_humans: Option<String>,
    without_projects: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    blocked: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    active: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    external: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    exclude_external: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    exclude_active: bool,
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<Directory>,
) -> WebResult<Response> {
    if !headers.contains_key("private-token") && !headers.contains_key(header::AUTHORIZATION) {
        return Err(issues::forbidden());
    }
    let actor = identify_v4(&app.db, &headers).await?;
    let page = query.paging.validate()?;
    let order = match query.order_by.as_deref().unwrap_or("id") {
        // GitLab's order_options_with_tie_breaker maps created_at to id by default.
        "id" | "created_at" => "api_id",
        "updated_at" => "updated_at",
        "name" => "coalesce(display_name,username)",
        "username" => "username",
        _ => return Err(bad_request("Unsupported account sort field")),
    };
    let direction = issues::direction(query.sort.as_deref())?;
    let term = query.search.as_deref().filter(|s| !s.is_empty());
    // CE ranks a matching username first for a search without an explicit order.
    let rank = if term.is_some() && query.sort.is_none() && query.order_by.is_none() {
        "(lower(username)=lower($2)) DESC, strpos(lower(username),lower($2)),"
    } else {
        ""
    };
    let mut filter = format!(
        "FROM accounts u WHERE ($1::text IS NULL OR lower(username)=lower($1))
         AND ($2::text IS NULL OR strpos(lower(username),lower($2))>0 OR strpos(lower(display_name),lower($2))>0)
         AND (NOT $3 OR blocked) AND (NOT $7 OR NOT blocked) AND ($4::text IS NULL OR {PUBLIC_EMAIL}=$4)
         AND (NOT $5 OR external IS TRUE) AND (NOT $6 OR external IS FALSE)"
    );
    // Grape treats a blank optional Boolean as unset and accepts specific
    // case variants. Other spellings have a parameter-specific error body.
    let flag = |value: Option<&str>| match value {
        Some(
            "1" | "on" | "On" | "ON" | "t" | "true" | "True" | "TRUE" | "T" | "y" | "yes" | "Yes"
            | "YES" | "Y",
        ) => Some(true),
        None
        | Some(
            "" | "0" | "off" | "Off" | "OFF" | "f" | "false" | "False" | "FALSE" | "F" | "n" | "no"
            | "No" | "NO" | "N",
        ) => Some(false),
        Some(_) => None,
    };
    let invalid = |field: &str| {
        (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": format!("{field} is invalid")})),
        )
            .into_response()
    };
    let Some(exclude_humans) = flag(query.exclude_humans.as_deref()) else {
        return Ok(invalid("exclude_humans"));
    };
    let Some(without_projects) = flag(query.without_projects.as_deref()) else {
        return Ok(invalid("without_projects"));
    };
    if exclude_humans {
        filter.push_str(" AND u.resource_bot");
    }
    let public_email = query
        .public_email
        .as_deref()
        .filter(|email| !email.is_empty());
    let mut tx = issues::snapshot(&app.db).await?;
    let admin: bool = sqlx::query_scalar("SELECT instance_admin FROM accounts WHERE username=$1")
        .bind(&actor)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    if admin && without_projects {
        // CE checks project authorizations, including inherited Guest grants.
        filter.push_str(" AND NOT EXISTS (SELECT FROM project_grants g WHERE g.actor=u.username)");
    }
    // Blocked entries are the only non-active state in this directory.
    let inactive = query.blocked || query.exclude_active;
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&query.username)
        .bind(term)
        .bind(inactive)
        .bind(public_email)
        .bind(query.external)
        .bind(query.exclude_external)
        .bind(query.active)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let statement = format!(
        "SELECT api_id, username, coalesce(display_name,username), {PUBLIC_EMAIL}, external,blocked {filter}
         ORDER BY {rank}{order} {direction}, api_id {direction}
         LIMIT $8 OFFSET $9"
    );
    type Entry = (i64, String, String, Option<String>, Option<bool>, bool);
    let rows: Vec<Entry> = sqlx::query_as(&statement)
        .bind(&query.username)
        .bind(term)
        .bind(inactive)
        .bind(public_email)
        .bind(query.external)
        .bind(query.exclude_external)
        .bind(query.active)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let users = rows
        .into_iter()
        .map(|(id, username, name, public_email, external, blocked)| {
            let mut user = public_account(&app, id, &username, name, public_email, blocked);
            if admin {
                user["external"] = json!(external);
            }
            user
        })
        .collect();
    page.response(&app.origin, &uri, users, total as u64)
}

fn work_information(user: &Value, language: Option<&str>) -> Value {
    let present = |field: &str| user[field].as_str().filter(|v| !v.trim().is_empty());
    match (present("job_title"), present("organization")) {
        (Some(title), Some(company)) => {
            let joiner = if language == Some("ru") {
                " в "
            } else {
                " at "
            };
            Value::String(format!("{title}{joiner}{company}"))
        }
        (Some(text), None) | (None, Some(text)) => Value::String(text.to_owned()),
        (None, None) => Value::Null,
    }
}

fn local_time(timezone: Option<&str>, now: DateTime<Utc>) -> Option<String> {
    let name = timezone.filter(|name| !name.trim().is_empty())?;
    let zone = super::pipeline_schedules::parse_timezone(name).unwrap_or(chrono_tz::UTC);
    Some(now.with_timezone(&zone).format("%-I:%M %p").to_string())
}

#[derive(FromRow)]
struct CurrentAccount {
    api_id: i64,
    created_at: DateTime<Utc>,
    current_sign_in_at: Option<DateTime<Utc>>,
    name: String,
    primary_email: Option<String>,
    account_confirmed_at: Option<DateTime<Utc>>,
    selected_commit_email: Option<String>,
    public_email: Option<String>,
    instance_admin: bool,
    resource_bot: bool,
    imported: bool,
    projects_limit: i32,
    color_scheme_id: Option<i64>,
    can_create_group: bool,
    can_create_project: bool,
    external: Option<bool>,
    use_primary_commit_email: bool,
    profile_details: Option<SqlJson<Profile>>,
    last_sign_in_at: Option<DateTime<Utc>>,
    sign_ins_tracked_from_creation: bool,
    last_activity_on: Option<chrono::NaiveDate>,
    activity_due: bool,
    two_factor_enabled: bool,
}

pub(super) async fn current(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Value>> {
    let actor = crate::access::profile_actor(&app.db, &headers)
        .await
        .map_err(|error| match error.0 {
            StatusCode::UNAUTHORIZED => WebError(error.0, "401 Unauthorized"),
            _ => error,
        })?;
    let account: CurrentAccount = sqlx::query_as(&format!(
        "SELECT api_id,created_at,current_sign_in_at,coalesce(display_name,username) AS name,primary_email,selected_commit_email,
                {PUBLIC_EMAIL} AS public_email,account_confirmed_at,instance_admin,resource_bot,projects_limit,color_scheme_id,can_create_group,forge_personal_project_allowed(username) AS can_create_project,external,use_primary_commit_email,profile_details,
                EXISTS(SELECT FROM gitlab_account_imports WHERE username=$1) AS imported,
                last_sign_in_at,sign_ins_tracked_from_creation,
                last_activity_on,
                (last_activity_on IS DISTINCT FROM (statement_timestamp() AT TIME ZONE 'UTC')::date
                 AND current_setting('transaction_read_only')='off') AS activity_due,
                EXISTS(SELECT FROM account_totp WHERE id=u.api_id AND last_counter IS NOT NULL) AS two_factor_enabled
         FROM accounts u WHERE username=$1"
    ))
    .bind(&actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    // A first self read already includes today's persisted day on CE.
    // Avoid a write statement on ordinary same-day reads or read-only connections.
    let day = if account.activity_due {
        let saved: Option<chrono::NaiveDate> = sqlx::query_scalar(
            "UPDATE accounts SET last_activity_on=(statement_timestamp() AT TIME ZONE 'UTC')::date
             WHERE api_id=$1 AND username=$2 AND NOT blocked AND last_activity_on IS DISTINCT FROM
                   (statement_timestamp() AT TIME ZONE 'UTC')::date RETURNING last_activity_on",
        )
        .bind(account.api_id)
        .bind(&actor)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?;
        if saved.is_some() {
            saved
        } else {
            // Another request may already have advanced the day.
            sqlx::query_scalar(
                "SELECT last_activity_on FROM accounts WHERE api_id=$1 AND username=$2 AND NOT blocked",
            )
            .bind(account.api_id)
            .bind(&actor)
            .fetch_optional(&app.db)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?
        }
    } else {
        account.last_activity_on
    };
    let mut user = basic(&app, account.api_id, &actor);
    user["last_activity_on"] = json!(day);
    user["created_at"] = Value::String(
        account
            .created_at
            .to_rfc3339_opts(SecondsFormat::Millis, true),
    );
    if account.instance_admin {
        user["is_admin"] = Value::Bool(true);
    }
    if let Some(scheme) = account.color_scheme_id {
        user["color_scheme_id"] = json!(scheme);
    }
    // Previous installations and imported accounts may lack an account confirmation event.
    if let Some(confirmed) = account.account_confirmed_at {
        user["confirmed_at"] = json!(confirmed.to_rfc3339_opts(SecondsFormat::Millis, true));
    }
    // Imported snapshots do not include prior sign-ins.
    if !account.imported || account.current_sign_in_at.is_some() {
        user["current_sign_in_at"] = json!(
            account
                .current_sign_in_at
                .map(|t| t.to_rfc3339_opts(SecondsFormat::Millis, true))
        );
    }
    // Unknown histories stay absent until a real prior sign-in is available.
    if account.last_sign_in_at.is_some()
        || (account.sign_ins_tracked_from_creation
            && !account.imported
            && account.current_sign_in_at.is_none())
    {
        user["last_sign_in_at"] = json!(
            account
                .last_sign_in_at
                .map(|t| t.to_rfc3339_opts(SecondsFormat::Millis, true))
        );
    }
    // Native accounts have no linked login providers. CE exports omit these
    // associations, so leave their status unknown for every imported mapping.
    if !account.imported && !account.resource_bot {
        user["identities"] = json!([]);
        // Report the native setting only on the current user's own profile.
        user["two_factor_enabled"] = Value::Bool(account.two_factor_enabled);
    }
    user["bot"] = Value::Bool(account.resource_bot);
    user["projects_limit"] = json!(account.projects_limit);
    user["can_create_group"] = json!(account.can_create_group);
    user["can_create_project"] = json!(account.can_create_project);
    user["external"] = json!(account.external);
    user["name"] = Value::String(account.name);
    user["public_email"] = json!(account.public_email);
    user["commit_email"] = Value::String(crate::commit_identity::effective_email(
        &actor,
        account
            .selected_commit_email
            .as_deref()
            .or(account.primary_email.as_deref()),
        account.use_primary_commit_email,
    ));
    if let Some(email) = account.primary_email {
        user["email"] = Value::String(email);
    }
    let mut profile = account.profile_details.map(|p| p.0).unwrap_or_default();
    profile.private_profile.get_or_insert(false);
    profile
        .preferred_language
        .get_or_insert_with(|| "en".into());
    user["local_time"] = json!(local_time(profile.timezone.as_deref(), Utc::now()));
    profile.fill_entity(&mut user, true);
    user["theme_id"] = json!(profile.appearance.unwrap_or_default().theme_id());
    Ok(profile_response(
        user,
        profile.preferred_language.as_deref(),
    ))
}

// CE user_details defaults these fields to empty strings. A missing profile
// omits keys and a partial profile can set them to null. Only full reads
// apply the defaults, leaving stored data, directory entries and writes alone.
fn profile_response(mut user: Value, viewer_language: Option<&str>) -> Json<Value> {
    for field in [
        "github",
        "linkedin",
        "twitter",
        "discord",
        "bio",
        "location",
        "website_url",
        "organization",
        "job_title",
    ] {
        if user[field].is_null() {
            user[field] = json!("");
        }
    }
    user["work_information"] = work_information(&user, viewer_language);
    Json(user)
}

#[derive(FromRow)]
struct VisibleAccount {
    username: String,
    name: String,
    email: Option<String>,
    public_email: Option<String>,
    admin: Option<bool>,
    blocked: bool,
    projects_limit: i32,
    can_create_group: bool,
    can_create_project: bool,
    external: Option<bool>,
    profile_details: Option<SqlJson<Profile>>,
}

#[derive(FromRow)]
struct ProfileRead {
    viewer_language: Option<String>,
    #[sqlx(flatten)]
    account: VisibleAccount,
    created_at: Option<chrono::DateTime<chrono::Utc>>,
}

pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> WebResult<Json<Value>> {
    let viewer = identify_v4(&app.db, &headers).await?;
    let profile: ProfileRead = sqlx::query_as(&format!(
        "SELECT me.profile_details->>'preferred_language' AS viewer_language,
         u.username,coalesce(u.display_name,u.username) AS name,
         CASE WHEN me.instance_admin OR me.api_id=u.api_id OR (
             u.primary_email IS NOT NULL AND u.primary_email_verified_at IS NOT NULL
             AND NOT u.blocked AND NOT coalesce((u.profile_details->>'private_profile')::boolean,false)
         ) THEN u.created_at END AS created_at,
         CASE WHEN me.instance_admin THEN u.primary_email END AS email,
         {PUBLIC_EMAIL} AS public_email,
         CASE WHEN me.instance_admin THEN u.instance_admin END AS admin,u.blocked,u.projects_limit,u.can_create_group,forge_personal_project_allowed(u.username) AS can_create_project,u.external,u.profile_details
         FROM accounts u JOIN accounts me ON me.username=$2 WHERE u.api_id=$1"
    ))
    .bind(id)
    .bind(&viewer)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let mut user = visible_account(&app, id, profile.account);
    if let Some(created) = profile.created_at {
        user["created_at"] =
            Value::String(created.to_rfc3339_opts(chrono::SecondsFormat::Millis, true));
    }
    Ok(profile_response(user, profile.viewer_language.as_deref()))
}

pub(super) async fn admin_account(
    app: &App,
    db: &mut sqlx::PgConnection,
    id: i64,
) -> WebResult<Value> {
    let account: VisibleAccount = sqlx::query_as(&format!(
        "SELECT username,coalesce(display_name,username) AS name,primary_email AS email,
                   {PUBLIC_EMAIL} AS public_email,instance_admin AS admin,external,profile_details,blocked,
                   projects_limit,can_create_group,forge_personal_project_allowed(username) AS can_create_project
         FROM accounts u WHERE api_id=$1"
    )).bind(id).fetch_optional(db).await.map_err(internal)?.ok_or_else(missing)?;
    Ok(visible_account(app, id, account))
}

fn visible_account(app: &App, id: i64, account: VisibleAccount) -> Value {
    let mut user = public_account(
        app,
        id,
        &account.username,
        account.name,
        account.public_email,
        account.blocked,
    );
    if let Some(email) = account.email {
        user["email"] = Value::String(email);
    }
    if let Some(admin) = account.admin {
        user["is_admin"] = Value::Bool(admin);
        user["projects_limit"] = json!(account.projects_limit);
        user["can_create_group"] = json!(account.can_create_group);
        user["can_create_project"] = json!(account.can_create_project);
        user["external"] = json!(account.external);
    }
    if let Some(profile) = account.profile_details {
        profile.fill_entity(&mut user, account.admin.is_some());
    }
    user
}

pub(super) async fn avatar(State(app): State<App>, Path(id): Path<i64>) -> WebResult<Response> {
    let (name, content_type, content): (String, Option<String>, Option<Vec<u8>>) = sqlx::query_as(
        "SELECT a.username,v.content_type,v.content FROM accounts a
         LEFT JOIN account_avatars v USING(username) WHERE a.api_id=$1",
    )
    .bind(id)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if let (Some(content_type), Some(content)) = (content_type, content) {
        return Ok(avatar_response(content_type.as_str(), content));
    }
    let initial = name
        .chars()
        .next()
        .filter(char::is_ascii_alphanumeric)
        .map(|c| c.to_ascii_uppercase())
        .unwrap_or('?');
    const COLORS: [&str; 6] = [
        "#31544b", "#354c72", "#76512e", "#685077", "#3b6470", "#784657",
    ];
    let color = COLORS[id.rem_euclid(COLORS.len() as i64) as usize];
    let svg = format!(
        r#"<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80" viewBox="0 0 80 80"><rect width="80" height="80" rx="16" fill="{color}"/><text x="40" y="54" text-anchor="middle" fill="white" font-family="sans-serif" font-size="40">{initial}</text></svg>"#
    );
    Ok(avatar_response("image/svg+xml", svg))
}

fn avatar_response(content_type: &str, body: impl IntoResponse) -> Response {
    (
        [
            (header::CONTENT_TYPE, content_type),
            (header::CACHE_CONTROL, "public, no-cache"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            (header::CONTENT_SECURITY_POLICY, "default-src 'none'"),
        ],
        body,
    )
        .into_response()
}

#[cfg(test)]
mod local_time_tests {
    use super::{DateTime, Utc, local_time};

    #[test]
    fn current_profile_time_uses_saved_zone_and_daylight_saving() {
        let summer = "2021-07-20T22:30:45Z".parse::<DateTime<Utc>>().unwrap();
        let winter = "2021-01-20T22:30:45Z".parse::<DateTime<Utc>>().unwrap();
        for empty in [None, Some(""), Some(" ")] {
            assert_eq!(local_time(empty, summer), None);
        }
        let check = |zone, at, expected| {
            assert_eq!(local_time(Some(zone), at).as_deref(), Some(expected));
        };
        check("America/Los_Angeles", summer, "3:30 PM");
        check("America/Los_Angeles", winter, "2:30 PM");
        check("Pacific Time (US & Canada)", summer, "3:30 PM");
        check("Asia/Kathmandu", summer, "4:15 AM");
        check("Foo/Bar", summer, "10:30 PM");
        check("UTC", "2021-07-21T00:05:00Z".parse().unwrap(), "12:05 AM");
        check("UTC", "2021-07-21T12:05:00Z".parse().unwrap(), "12:05 PM");
    }
}
