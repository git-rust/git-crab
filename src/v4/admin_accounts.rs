pub(super) mod browser;
mod instance;
mod token_settings;

pub(super) use instance::{PROJECT_LIMIT, instance_routes};
pub(crate) use instance::{require_group_creation, require_project_creation, suspend};

use super::{
    Pagination, bad_request,
    input::{Input, NestedInput},
    profiles,
};
use crate::{
    App,
    access::{
        WebError, WebResult, authenticated_v4, authenticated_v4_any_scope, internal, lock_token,
        missing, random_credential, valid_name,
    },
    sessions::{
        authenticate_browser, lock_browser_account, registration, same_origin, valid_email,
    },
};
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, FromRequest, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Days, NaiveDate, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, QueryBuilder, Transaction};

struct Actor {
    name: String,
    user_id: i64,
    admin: bool,
    digest: [u8; 32],
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Operation {
    Inspect,
    InspectSelf,
    Administer,
    BrowserAdmin,
    ChangeAccountVisibility,
    Revoke,
    RevokeSelf,
}

async fn actor(
    app: &App,
    headers: &HeaderMap,
    operation: Operation,
) -> WebResult<(Actor, Transaction<'static, Postgres>)> {
    let (name, digest) = if operation == Operation::BrowserAdmin {
        authenticate_browser(&app.db, headers).await?
    } else if matches!(operation, Operation::InspectSelf | Operation::RevokeSelf) {
        authenticated_v4_any_scope(&app.db, headers).await?
    } else {
        authenticated_v4(&app.db, headers).await?
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    if matches!(
        operation,
        Operation::Revoke
            | Operation::RevokeSelf
            | Operation::ChangeAccountVisibility
            | Operation::BrowserAdmin
    ) {
        // Serialize revocations and account visibility changes before taking a credential
        // lock. Concurrent administrators may operate on one another's account.
        sqlx::query("SELECT pg_advisory_xact_lock(41033,0)")
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    lock_token(&mut tx, &name, &digest).await?;
    let (admin, user_id): (bool, i64) =
        sqlx::query_as("SELECT instance_admin, api_id FROM accounts WHERE username=$1 FOR SHARE")
            .bind(&name)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    if operation == Operation::BrowserAdmin && !admin {
        return Err(missing());
    }
    if matches!(
        operation,
        Operation::Administer | Operation::ChangeAccountVisibility
    ) && !admin
    {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    Ok((
        Actor {
            name,
            user_id,
            admin,
            digest,
        },
        tx,
    ))
}

pub(super) async fn admin_actor(
    app: &App,
    headers: &HeaderMap,
) -> WebResult<(String, Transaction<'static, Postgres>)> {
    actor(app, headers, Operation::Administer)
        .await
        .map(|(actor, tx)| (actor.name, tx))
}

pub(crate) async fn admin_transaction(
    app: &App,
    headers: &HeaderMap,
) -> WebResult<Transaction<'static, Postgres>> {
    admin_actor(app, headers).await.map(|(_, tx)| tx)
}

pub(super) async fn issue_user_agent_detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (admin, mut tx) = admin_actor(&app, &headers)
        .await
        .map_err(super::project_error)?;
    let project = super::find_from_connection(&mut *tx, &admin, &id, super::VISIBLE_PROJECTS)
        .await
        .map_err(super::project_error)?;
    let ctx = super::issues::Context::with_project(admin, project)?;
    ctx.readable_issue_id(&mut tx, iid).await?;

    // GitCrab stores no issue user agent details. CE distinguishes a missing
    // detail on a readable issue from a missing issue.
    Err(WebError(
        StatusCode::NOT_FOUND,
        "404 UserAgentDetail Not Found",
    ))
}

pub(super) enum UserWriteError {
    Request(WebError),
    InvalidExternal,
    Validation(Value),
}

impl From<WebError> for UserWriteError {
    fn from(error: WebError) -> Self {
        Self::Request(error)
    }
}

impl IntoResponse for UserWriteError {
    fn into_response(self) -> Response {
        match self {
            Self::Request(error) => error.into_response(),
            Self::Validation(errors) => {
                (StatusCode::BAD_REQUEST, Json(json!({"message":errors}))).into_response()
            }
            Self::InvalidExternal => {
                let mut response = (
                    StatusCode::BAD_REQUEST,
                    Json(json!({ "error": "external is invalid" })),
                )
                    .into_response();
                response
                    .headers_mut()
                    .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
                response
            }
        }
    }
}

fn external_flag(input: Option<Value>) -> Result<Option<bool>, UserWriteError> {
    match input {
        None => Ok(None),
        Some(Value::Bool(value)) => Ok(Some(value)),
        Some(Value::String(value)) if value.eq_ignore_ascii_case("true") || value == "1" => {
            Ok(Some(true))
        }
        Some(Value::String(value)) if value.eq_ignore_ascii_case("false") || value == "0" => {
            Ok(Some(false))
        }
        _ => Err(UserWriteError::InvalidExternal),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct NewUser {
    username: String,
    name: String,
    email: String,
    password: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    reset_password: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    force_random_password: bool,
    projects_limit: Option<i32>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    can_create_group: Option<bool>,
    #[serde(default, deserialize_with = "super::boolean")]
    skip_confirmation: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    admin: bool,
    #[serde(default, deserialize_with = "super::present")]
    external: Option<Option<Value>>,
}

pub(super) async fn create_user(
    State(app): State<App>,
    headers: HeaderMap,
    Input(input): Input<NewUser>,
) -> Result<(StatusCode, Json<Value>), UserWriteError> {
    let (me, tx) = actor(&app, &headers, Operation::Administer).await?;
    create(&app, &me, tx, input)
        .await
        .map(|row| (StatusCode::CREATED, Json(row)))
}

async fn create(
    app: &App,
    me: &Actor,
    mut tx: Transaction<'static, Postgres>,
    input: NewUser,
) -> Result<Value, UserWriteError> {
    let external = external_flag(input.external.unwrap_or(Some(Value::Bool(false))))?;
    if input.admin {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Only the instance operator can grant administrator access",
        )
        .into());
    }
    if !input.skip_confirmation {
        return Err(
            bad_request("Email confirmation is not available for API-created accounts").into(),
        );
    }
    validate_limit(input.projects_limit)?;
    let password = match input.password {
        Some(value) if !input.force_random_password && !input.reset_password => value,
        _ if input.force_random_password || input.reset_password => {
            data_encoding::HEXLOWER.encode(&rand::random::<[u8; 32]>())
        }
        _ => return Err(bad_request("Password is required").into()),
    };
    let minimum: i32 =
        sqlx::query_scalar("SELECT minimum_password_length FROM instance_settings FOR SHARE")
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let username = input.username.trim().to_ascii_lowercase();
    let email = input.email.trim();
    let display = input.name.trim();
    if !valid_name(&username)
        || !registration::valid_person_name(display)
        || !valid_email(email)
        || (!input.reset_password
            && !input.force_random_password
            && password.chars().count() < minimum as usize)
        || password.len() > 1024
        || password.contains(['\0', '\n', '\r'])
    {
        return Err(bad_request("Invalid username, name, email or password").into());
    }
    let hash = registration::password_hash(password).await?;
    registration::lock_identity(&mut tx, &username, email).await?;
    let (_, digest) = random_credential("fg_");
    let (id,use_primary):(i64,bool)=sqlx::query_as("INSERT INTO accounts(username,display_name,primary_email,password_hash,token_digest,external,projects_limit,can_create_group,account_confirmed_at)
        SELECT $1,$2,$3,$4,$5,$6,coalesce($7,forge_default_projects_limit()),coalesce($8,forge_default_group_creation()),statement_timestamp() WHERE NOT EXISTS(SELECT FROM account_registrations WHERE username=$1 OR lower(email)=lower($3))
        ON CONFLICT DO NOTHING RETURNING api_id,use_primary_commit_email")
        .bind(&username).bind(display).bind(email).bind(hash).bind(digest.as_slice()).bind(external).bind(input.projects_limit).bind(input.can_create_group).fetch_optional(&mut *tx).await
        .map_err(|err| if err.as_database_error().is_some_and(|e| e.is_unique_violation()) { WebError(StatusCode::CONFLICT,"Username or email has already been taken") } else { internal(err) })?
        .ok_or(WebError(StatusCode::CONFLICT,"Username or email has already been taken"))?;
    instance::audit(&mut tx, me, Some(id), "created", &[]).await?;
    let mut user = profiles::admin_account(app, &mut tx, id).await?;
    user["commit_email"] = Value::String(crate::commit_identity::effective_email(
        &username,
        Some(email),
        use_primary,
    ));
    tx.commit().await.map_err(internal)?;
    if input.reset_password {
        crate::sessions::recovery::request_reset(app, email).await?;
    }
    Ok(user)
}

fn validate_limit(limit: Option<i32>) -> Result<(), UserWriteError> {
    if limit.is_some_and(|v| v < 0) {
        return Err(UserWriteError::Validation(
            json!({"projects_limit":["must be greater than or equal to 0"]}),
        ));
    }
    Ok(())
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub(super) struct UserUpdate {
    #[serde(default, deserialize_with = "super::present")]
    external: Option<Option<Value>>,
    name: Option<String>,
    #[serde(default, deserialize_with = "supplied_scheme")]
    color_scheme_id: Option<i64>,
    projects_limit: Option<i32>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    can_create_group: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    admin: Option<bool>,
}

// Only omission leaves the stored scheme untouched. Explicit null is invalid.
fn supplied_scheme<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<i64>, D::Error> {
    i64::deserialize(d).map(Some)
}

pub(super) async fn update_user(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
    Input(input): Input<UserUpdate>,
) -> Result<Json<Value>, UserWriteError> {
    let (me, mut tx) = actor(&app, &headers, Operation::ChangeAccountVisibility).await?;
    let user = edit(&app, &me, &mut tx, id, input).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(user))
}

async fn edit(
    app: &App,
    me: &Actor,
    conn: &mut PgConnection,
    id: i64,
    input: UserUpdate,
) -> Result<Value, UserWriteError> {
    if input.admin.is_some() {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Only the instance operator can grant administrator access",
        )
        .into());
    }
    validate_limit(input.projects_limit)?;
    let name = input.name.as_deref().map(str::trim);
    if name.is_some_and(|v| !registration::valid_person_name(v)) {
        return Err(bad_request("Invalid name").into());
    }
    let has_external = input.external.is_some();
    let external = external_flag(input.external.flatten())?;
    let mut fields = Vec::new();
    if has_external {
        fields.push("external");
    }
    if let Some(scheme) = input.color_scheme_id {
        if !(1..=7).contains(&scheme) {
            return Err(UserWriteError::Validation(
                json!({"color_scheme_id":[format!("{scheme} is not a valid color scheme")]}),
            ));
        }
        fields.push("color_scheme_id");
    }
    if name.is_some() {
        fields.push("name");
    }
    if input.projects_limit.is_some() {
        fields.push("projects_limit");
    }
    if input.can_create_group.is_some() {
        fields.push("can_create_group");
    }
    if fields.is_empty() {
        return Err(bad_request("Supply account fields").into());
    }
    let saved_scheme: Option<i64> = sqlx::query_scalar("UPDATE accounts SET external=CASE WHEN $2 THEN $3 ELSE external END,
        display_name=coalesce($4,display_name), projects_limit=coalesce($5,projects_limit),can_create_group=coalesce($6,can_create_group),
        color_scheme_id=coalesce($7,color_scheme_id) WHERE api_id=$1 AND NOT resource_bot RETURNING color_scheme_id")
        .bind(id).bind(has_external).bind(external).bind(name).bind(input.projects_limit).bind(input.can_create_group).bind(input.color_scheme_id)
        .fetch_optional(&mut *conn).await.map_err(internal)?.ok_or_else(missing)?;
    instance::audit(conn, me, Some(id), "updated", &fields).await?;
    let mut result = profiles::admin_account(app, conn, id).await?;
    if let Some(scheme) = saved_scheme {
        result["color_scheme_id"] = json!(scheme);
    }
    Ok(result)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct NewToken {
    name: String,
    description: Option<String>,
    scopes: Vec<String>,
    expires_at: Option<NaiveDate>,
}

impl NewToken {
    fn validate(&mut self) -> WebResult<NaiveDate> {
        if self.scopes.is_empty()
            || self
                .scopes
                .iter()
                .any(|scope| !crate::access::PERSONAL_TOKEN_SCOPES.contains(&scope.as_str()))
        {
            return Err(bad_request("Unsupported token scopes"));
        }
        let mut seen = std::collections::HashSet::new();
        self.scopes.retain(|scope| seen.insert(scope.clone()));
        self.validate_metadata()
    }

    fn validate_metadata(&self) -> WebResult<NaiveDate> {
        let name = self.name.trim();
        if name.is_empty()
            || name.chars().count() > 255
            || name.chars().any(char::is_control)
            || self
                .description
                .as_deref()
                .is_some_and(|description| description.chars().count() > 1024)
        {
            return Err(bad_request("Invalid token name or description"));
        }
        let today = Utc::now().date_naive();
        let limit = today
            .checked_add_days(Days::new(365))
            .ok_or_else(|| internal("Invalid date"))?;
        let expiry = self.expires_at.unwrap_or(limit);
        if !(today < expiry && expiry <= limit) {
            return Err(bad_request(
                "Expiration date must be within the next 365 days",
            ));
        }
        Ok(expiry)
    }
}

async fn insert_token(
    conn: &mut PgConnection,
    owner: &str,
    name: &str,
    description: Option<&str>,
    scopes: &[String],
    expiry: NaiveDate,
) -> WebResult<(i64, String)> {
    let (raw, digest) = random_credential("glpat-");
    let id = sqlx::query_scalar(
        "INSERT INTO personal_access_tokens(
            username,name,description,description_provided,digest,scopes,expires_at
         ) VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id",
    )
    .bind(owner)
    .bind(name)
    .bind(description.unwrap_or_default())
    .bind(description.is_some())
    .bind(digest.as_slice())
    .bind(scopes)
    .bind(expiry)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    Ok((id, raw))
}

pub(crate) fn browser_token_routes() -> Router<App> {
    Router::new()
        .route(
            token_settings::INDEX,
            get(token_settings::page).post(create_my_token),
        )
        .route(token_settings::NEW, get(token_settings::page))
        .route(token_settings::GRANULAR_NEW, get(token_settings::page))
        .merge(token_settings::feeds::routes())
        .merge(browser::routes())
        .layer(DefaultBodyLimit::max(16 * 1024))
}

async fn create_my_token(
    State(app): State<App>,
    headers: HeaderMap,
    NestedInput(mut input): NestedInput<NewToken>,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (owner, digest) = authenticate_browser(&app.db, &headers).await?;
    let expiry = match input.validate() {
        Ok(expiry) => expiry,
        Err(WebError(StatusCode::BAD_REQUEST, message)) => {
            return Ok((
                StatusCode::UNPROCESSABLE_ENTITY,
                [(header::CACHE_CONTROL, "no-store")],
                Json(json!({"errors": [message]})),
            )
                .into_response());
        }
        Err(error) => return Err(error),
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &owner, &digest).await?;
    let (_, raw) = insert_token(
        &mut tx,
        &owner,
        input.name.trim(),
        input.description.as_deref(),
        &input.scopes,
        expiry,
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok((
        [(header::CACHE_CONTROL, "no-store")],
        Json(json!({"token": raw})),
    )
        .into_response())
}

pub(super) async fn change_browser_token(
    app: &App,
    headers: &HeaderMap,
    id: i64,
    rotate: bool,
    expires_at: Option<NaiveDate>,
) -> WebResult<Option<String>> {
    if !same_origin(app, headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (owner, digest) = authenticate_browser(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &owner, &digest).await?;
    let old = sqlx::query_as::<_, Token>(&format!(
        "SELECT {FIELDS}, {ACTIVE} AS active {TABLES}
         WHERE t.username=$1 AND t.id=$2 FOR UPDATE OF t"
    ))
    .bind(&owner)
    .bind(id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let replacement = if rotate {
        if old.revoked {
            return Err(bad_request("Token already revoked"));
        }
        let secret = if let Some(grants) = old.granular_scopes {
            issue_granular(
                &mut tx,
                &owner,
                &old.name,
                old.description.as_deref(),
                expires_at.or(Some(old.expires_at)),
                grants.0,
            )
            .await?
        } else {
            let mut input = NewToken {
                name: old.name,
                description: old.description,
                scopes: old.scopes,
                expires_at: expires_at.or(Some(old.expires_at)),
            };
            let expiry = input.validate()?;
            insert_token(
                &mut tx,
                &owner,
                &input.name,
                input.description.as_deref(),
                &input.scopes,
                expiry,
            )
            .await?
            .1
        };
        Some(secret)
    } else {
        None
    };
    sqlx::query("UPDATE personal_access_tokens SET revoked_at=coalesce(revoked_at,clock_timestamp()) WHERE id=$1")
        .bind(id).execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(replacement)
}

pub(super) async fn issue_granular_browser(
    app: &App,
    headers: &HeaderMap,
    name: &str,
    description: Option<&str>,
    expiry: Option<NaiveDate>,
    grants: Vec<crate::access::granular::Grant>,
) -> WebResult<String> {
    if !same_origin(app, headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (owner, digest) = authenticate_browser(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &owner, &digest).await?;
    let token = issue_granular(&mut tx, &owner, name, description, expiry, grants).await?;
    tx.commit().await.map_err(internal)?;
    Ok(token)
}

async fn issue_granular(
    db: &mut PgConnection,
    owner: &str,
    name: &str,
    description: Option<&str>,
    expiry: Option<NaiveDate>,
    grants: Vec<crate::access::granular::Grant>,
) -> WebResult<String> {
    let input = NewToken {
        name: name.into(),
        description: description.map(str::to_owned),
        scopes: vec![],
        expires_at: expiry,
    };
    let expiry = input.validate_metadata()?;
    if grants.is_empty() || grants.len() > 100 {
        return Err(bad_request("Select between one and 100 granular scopes"));
    }
    for grant in &grants {
        crate::access::granular::validate(db, owner, grant).await?;
    }
    let (raw, digest) = random_credential("glpat-");
    sqlx::query(
        "INSERT INTO personal_access_tokens(username,name,description,description_provided,
                    digest,scopes,expires_at,granular_scopes) VALUES($1,$2,$3,$4,$5,'{}',$6,$7)",
    )
    .bind(owner)
    .bind(name.trim())
    .bind(description.unwrap_or_default())
    .bind(description.is_some())
    .bind(digest.as_slice())
    .bind(expiry)
    .bind(sqlx::types::Json(grants))
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(raw)
}

#[derive(sqlx::FromRow)]
pub(super) struct Token {
    pub id: i64,
    user_id: i64,
    pub name: String,
    pub description: Option<String>,
    pub scopes: Vec<String>,
    pub granular_scopes: Option<sqlx::types::Json<Vec<crate::access::granular::Grant>>>,
    pub created_at: DateTime<Utc>,
    pub last_used_at: Option<DateTime<Utc>>,
    pub last_used_ips: Vec<String>,
    pub expires_at: NaiveDate,
    pub revoked: bool,
    pub active: bool,
}
impl Token {
    pub(super) fn json(&self) -> Value {
        json!({"id":self.id,"user_id":self.user_id,"name":self.name,"description":self.description,
            "scopes":self.scopes,"created_at":self.created_at,"last_used_at":self.last_used_at,
            "expires_at":self.expires_at,"active":self.active,"revoked":self.revoked,
            "granular": self.granular_scopes.is_some(), "last_used_ips":self.last_used_ips})
    }
}
pub(super) const ACTIVE: &str =
    "(t.revoked_at IS NULL AND t.expires_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date)";
pub(super) const FIELDS: &str = "t.id,a.api_id AS user_id,t.name,
      CASE WHEN t.description_provided OR a.resource_bot THEN t.description END AS description,
      t.scopes,t.granular_scopes,t.created_at,t.expires_at,t.last_used_at,t.last_used_ips,t.revoked_at IS NOT NULL AS revoked";
const TABLES: &str = "FROM personal_access_tokens t JOIN accounts a ON a.username=t.username";

pub(super) async fn create_token(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<i64>,
    NestedInput(mut input): NestedInput<NewToken>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (_, mut tx) = actor(&app, &headers, Operation::Administer).await?;
    let expiry = input.validate()?;
    let user: String =
        sqlx::query_scalar("SELECT username FROM accounts WHERE api_id=$1 FOR SHARE")
            .bind(id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    let (token_id, raw) = insert_token(
        &mut tx,
        &user,
        input.name.trim(),
        input.description.as_deref(),
        &input.scopes,
        expiry,
    )
    .await?;
    let body = issued_token(&mut tx, token_id, raw).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(body)))
}

pub(super) async fn issue_token(
    tx: &mut PgConnection,
    user: &str,
    name: &str,
    description: &str,
    scopes: &[String],
    expiry: NaiveDate,
) -> WebResult<Value> {
    let (token_id, raw) = insert_token(tx, user, name, Some(description), scopes, expiry).await?;
    issued_token(tx, token_id, raw).await
}

async fn issued_token(conn: &mut PgConnection, token_id: i64, raw: String) -> WebResult<Value> {
    let mut body = sqlx::query_as::<_, Token>(&format!(
        "SELECT {FIELDS}, {ACTIVE} AS active {TABLES} WHERE t.id=$1"
    ))
    .bind(token_id)
    .fetch_one(conn)
    .await
    .map_err(internal)?
    .json();
    body["token"] = json!(raw);
    Ok(body)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum ProfileTokenColumn {
    CreatedAt,
    ExpiresAt,
    LastUsedAt,
    Name,
}

impl ProfileTokenColumn {
    fn sql(self) -> &'static str {
        match self {
            Self::CreatedAt => "t.created_at",
            Self::ExpiresAt => "t.expires_at",
            Self::LastUsedAt => "t.last_used_at",
            Self::Name => "t.name",
        }
    }
}

pub(super) enum ProfileTokenKey {
    CreatedAt(DateTime<Utc>),
    ExpiresAt(NaiveDate),
    LastUsedAt(Option<DateTime<Utc>>),
    Name(String),
}

impl ProfileTokenKey {
    pub(super) fn column(&self) -> ProfileTokenColumn {
        match self {
            Self::CreatedAt(_) => ProfileTokenColumn::CreatedAt,
            Self::ExpiresAt(_) => ProfileTokenColumn::ExpiresAt,
            Self::LastUsedAt(_) => ProfileTokenColumn::LastUsedAt,
            Self::Name(_) => ProfileTokenColumn::Name,
        }
    }
}

pub(super) struct ProfileTokenPage {
    pub after: Option<(ProfileTokenKey, i64)>,
    pub before: Option<(ProfileTokenKey, i64)>,
    pub column: ProfileTokenColumn,
    pub descending: bool,
    pub backwards: bool,
    pub limit: usize,
}

#[derive(Deserialize, Default)]
pub(super) struct Filter {
    #[serde(flatten)]
    pagination: Pagination,
    user_id: Option<i64>,
    #[serde(skip)]
    pub(super) token_id: Option<i64>,
    search: Option<String>,
    state: Option<String>,
    sort: Option<String>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    revoked: Option<bool>,
    #[serde(default, deserialize_with = "filter_timestamp")]
    pub(super) created_before: Option<DateTime<Utc>>,
    #[serde(default, deserialize_with = "filter_timestamp")]
    pub(super) created_after: Option<DateTime<Utc>>,
    #[serde(default, deserialize_with = "filter_timestamp")]
    pub(super) last_used_before: Option<DateTime<Utc>>,
    #[serde(default, deserialize_with = "filter_timestamp")]
    pub(super) last_used_after: Option<DateTime<Utc>>,
    expires_before: Option<NaiveDate>,
    pub(super) expires_after: Option<NaiveDate>,
}

fn filter_timestamp<'de, D>(deserializer: D) -> Result<Option<DateTime<Utc>>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    Option::<String>::deserialize(deserializer)?
        .as_deref()
        .map(super::parse_timestamp)
        .transpose()
        .map_err(serde::de::Error::custom)
}

impl Filter {
    pub(super) fn profile(
        search: Option<String>,
        revoked: Option<bool>,
        expires_before: Option<NaiveDate>,
    ) -> Self {
        Self {
            search,
            revoked,
            expires_before,
            ..Self::default()
        }
    }

    pub(super) async fn profile_tokens(
        &self,
        app: &App,
        owner: &str,
        viewer: &str,
        active: Option<bool>,
        page: Option<ProfileTokenPage>,
    ) -> WebResult<Option<(i64, Vec<Token>)>> {
        let mut tx = super::issues::snapshot(&app.db).await?;
        let count = self
            .relation("SELECT count(*)", Some(owner), active)
            .push(" HAVING EXISTS (SELECT FROM accounts WHERE username=")
            .push_bind(viewer)
            .push(" AND (instance_admin OR username=")
            .push_bind(owner)
            .push("))")
            .build_query_scalar()
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?;
        let rows = match (count, page) {
            (Some(_), Some(page)) => {
                let column = page.column.sql();
                let mut query = self.relation(
                    &format!("SELECT {FIELDS}, {ACTIVE} AS active"),
                    Some(owner),
                    active,
                );
                for (boundary, greater) in [
                    (page.after, !page.descending),
                    (page.before, page.descending),
                ] {
                    if let Some((key, id)) = boundary {
                        let comparator = if greater { ">" } else { "<" };
                        // In ascending order, unused tokens sort after every timestamp.
                        if matches!(&key, ProfileTokenKey::LastUsedAt(None)) {
                            query
                                .push(" AND ((t.last_used_at IS NULL AND t.id")
                                .push(comparator)
                                .push_bind(id)
                                .push(")");
                            if !greater {
                                query.push(" OR t.last_used_at IS NOT NULL");
                            }
                            query.push(")");
                            continue;
                        }
                        let include_unused =
                            greater && matches!(&key, ProfileTokenKey::LastUsedAt(_));
                        query
                            .push(" AND ((")
                            .push(column)
                            .push(",t.id)")
                            .push(comparator)
                            .push("(");
                        match key {
                            ProfileTokenKey::CreatedAt(time) => query.push_bind(time),
                            ProfileTokenKey::ExpiresAt(date) => query.push_bind(date),
                            ProfileTokenKey::LastUsedAt(time) => query.push_bind(time),
                            ProfileTokenKey::Name(name) => query.push_bind(name),
                        };
                        query.push(",").push_bind(id).push(")");
                        if include_unused {
                            query.push(" OR t.last_used_at IS NULL");
                        }
                        query.push(")");
                    }
                }
                let direction = if page.descending != page.backwards {
                    " DESC"
                } else {
                    " ASC"
                };
                query
                    .push(" ORDER BY ")
                    .push(column)
                    .push(direction)
                    .push(",t.id")
                    .push(direction)
                    .push(" LIMIT ")
                    .push_bind(page.limit as i64 + 1)
                    .build_query_as()
                    .fetch_all(&mut *tx)
                    .await
                    .map_err(internal)?
            }
            _ => Vec::new(),
        };
        tx.commit().await.map_err(internal)?;
        Ok(count.map(|count| (count, rows)))
    }

    fn relation<'a>(
        &'a self,
        select: &str,
        owner: Option<&'a str>,
        active: Option<bool>,
    ) -> QueryBuilder<'a, Postgres> {
        let mut query = QueryBuilder::new(format!("{select} {TABLES} WHERE true"));
        if let Some(owner) = owner {
            query.push(" AND t.username=").push_bind(owner);
        }
        if let Some(id) = self.token_id {
            query.push(" AND t.id=").push_bind(id);
        }
        if let Some(user_id) = self.user_id {
            query.push(" AND a.api_id=").push_bind(user_id);
        }
        if let Some(search) = &self.search {
            query
                .push(" AND strpos(lower(t.name),lower(")
                .push_bind(search)
                .push("))>0");
        }
        if let Some(revoked) = self.revoked {
            query
                .push(" AND (t.revoked_at IS NOT NULL)=")
                .push_bind(revoked);
        }
        if let Some(active) = active {
            query.push(" AND ").push(ACTIVE).push("=").push_bind(active);
        }
        for (condition, date) in [
            (" AND t.created_at<=", self.created_before),
            (" AND t.created_at>=", self.created_after),
            (" AND t.last_used_at<=", self.last_used_before),
            (" AND t.last_used_at>=", self.last_used_after),
        ] {
            if let Some(date) = date {
                query.push(condition).push_bind(date);
            }
        }
        if let Some(date) = self.expires_before {
            query.push(" AND t.expires_at<").push_bind(date);
        }
        if let Some(date) = self.expires_after {
            query.push(" AND t.expires_at>=").push_bind(date);
        }
        query
    }

    fn order(&self, admin: bool) -> &'static str {
        match self.sort.as_deref() {
            Some("name_asc") => "t.name ASC,t.id ASC",
            Some("name_desc") => "t.name DESC,t.id DESC",
            Some("created_asc") => "t.created_at ASC,t.id ASC",
            Some("created_desc") => "t.created_at DESC,t.id DESC",
            Some("expires_asc") => expiry_order(false),
            Some("expires_desc") => expiry_order(true),
            Some("last_used_asc") => "t.last_used_at ASC,t.id ASC",
            Some("last_used_desc") => "t.last_used_at DESC,t.id DESC",
            _ if admin => "t.id DESC",
            _ => "t.id ASC",
        }
    }
}

fn expiry_order(descending: bool) -> &'static str {
    if descending {
        "t.expires_at DESC,t.id DESC"
    } else {
        "t.expires_at ASC,t.id ASC"
    }
}

fn unauthorized_token() -> WebError {
    WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized")
}

pub(super) async fn tokens(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<Filter>,
) -> WebResult<Response> {
    let (me, mut tx) = actor(&app, &headers, Operation::Inspect).await?;
    if !me.admin && filter.user_id.is_some_and(|id| id != me.user_id) {
        return Err(unauthorized_token());
    }
    let page = filter.pagination.validate()?;
    let active = match filter.state.as_deref() {
        None | Some("all") => None,
        Some("active") => Some(true),
        Some("inactive") => Some(false),
        _ => return Err(bad_request("Invalid state")),
    };
    let owner = (!me.admin).then_some(me.name.as_str());
    let count: i64 = filter
        .relation("SELECT count(*)", owner, active)
        .build_query_scalar()
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows = filter
        .relation(
            &format!("SELECT {FIELDS}, {ACTIVE} AS active"),
            owner,
            active,
        )
        .push(" ORDER BY ")
        .push(filter.order(me.admin))
        .push(" LIMIT ")
        .push_bind(i64::from(page.size))
        .push(" OFFSET ")
        .push_bind(page.offset() as i64)
        .build_query_as::<Token>()
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut response = page.response(
        &app.origin,
        &uri,
        rows.iter().map(Token::json).collect(),
        count as u64,
    )?;
    if !me.admin && count == 0 {
        response
            .headers_mut()
            .insert("x-total-pages", HeaderValue::from_static("1"));
    }
    Ok(response)
}
async fn find_token(
    tx: &mut PgConnection,
    me: &Actor,
    key: &str,
    operation: Operation,
) -> WebResult<Token> {
    let id = if key == "self" {
        None
    } else {
        Some(key.parse::<i64>().map_err(|_| {
            if me.admin {
                missing()
            } else {
                bad_request("id is invalid")
            }
        })?)
    };
    sqlx::query_as::<_, Token>(&format!(
        "SELECT {FIELDS}, {ACTIVE} AS active {TABLES}
         WHERE CASE WHEN $3::bigint IS NULL THEN t.username=$2 AND t.digest=$4
                    ELSE ($1 OR t.username=$2) AND t.id=$3 END"
    ))
    .bind(me.admin)
    .bind(&me.name)
    .bind(id)
    .bind(me.digest.as_slice())
    .fetch_optional(tx)
    .await
    .map_err(internal)?
    .ok_or_else(|| {
        if id.is_none() {
            bad_request("This endpoint requires token type to be a personal access token")
        } else if !me.admin && operation == Operation::Inspect {
            unauthorized_token()
        } else {
            missing()
        }
    })
}
pub(super) async fn token(
    State(app): State<App>,
    headers: HeaderMap,
    Path(key): Path<String>,
) -> WebResult<Response> {
    use sha2::{Digest, Sha256};

    let operation = if key == "self" {
        Operation::InspectSelf
    } else {
        Operation::Inspect
    };
    let (me, mut tx) = match actor(&app, &headers, operation).await {
        Err(err) if operation == Operation::InspectSelf && err.0 == StatusCode::UNAUTHORIZED => {
            if let Some(secret) = crate::access::v4_header_token(&headers)?
                && sqlx::query_scalar::<_, bool>(
                    "SELECT EXISTS(SELECT FROM personal_access_tokens WHERE digest=$1 AND revoked_at IS NOT NULL)",
                )
                .bind(Sha256::digest(secret.as_bytes()).as_slice())
                .fetch_one(&app.db)
                .await
                .map_err(internal)?
            {
                return Ok((err.0, Json(json!({
                    "error":"invalid_token",
                    "error_description":"Token was revoked. You have to re-authorize from the user."
                }))).into_response());
            }
            return Err(err);
        }
        result => result?,
    };
    let item = find_token(&mut tx, &me, &key, operation).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(item.json()).into_response())
}
pub(super) async fn revoke_token(
    State(app): State<App>,
    headers: HeaderMap,
    Path(key): Path<String>,
) -> WebResult<StatusCode> {
    let operation = if key == "self" {
        Operation::RevokeSelf
    } else {
        Operation::Revoke
    };
    let (me, mut tx) = actor(&app, &headers, operation).await?;
    let item = find_token(&mut tx, &me, &key, operation).await?;
    sqlx::query(
        "UPDATE personal_access_tokens SET revoked_at=coalesce(revoked_at,clock_timestamp())
                 WHERE id=$1 AND ($2 OR username=$3)",
    )
    .bind(item.id)
    .bind(me.admin)
    .bind(&me.name)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct RotateToken {
    expires_at: Option<NaiveDate>,
}

pub(super) async fn rotate_self(
    State(app): State<App>,
    Query(query): Query<RotateToken>,
    request: Request,
) -> Response {
    let (name, digest) = match authenticated_v4_any_scope(&app.db, request.headers()).await {
        Ok(identity) => identity,
        Err(error) => return error.into_response(),
    };
    let input = if request.headers().contains_key(header::CONTENT_TYPE) {
        match Input::<RotateToken>::from_request(request, &app).await {
            Ok(Input(data)) => data,
            Err(rejection) => return rejection,
        }
    } else {
        RotateToken::default()
    };
    rotate_current_token(&app, &name, &digest, input.expires_at.or(query.expires_at))
        .await
        .map(Json)
        .into_response()
}

async fn rotate_current_token(
    app: &App,
    owner: &str,
    digest: &[u8; 32],
    expires_at: Option<NaiveDate>,
) -> WebResult<Value> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    // Keep the account-before-credential lock order used by ordinary token operations.
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR SHARE")
        .bind(owner)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(unauthorized_token)?;
    let token = sqlx::query_as::<_, Token>(&format!(
        "SELECT {FIELDS}, {ACTIVE} AS active {TABLES}
         WHERE t.username=$1 AND t.digest=$2 FOR UPDATE OF t"
    ))
    .bind(owner)
    .bind(digest.as_slice())
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(|| {
        bad_request("This endpoint requires token type to be a personal access token")
    })?;
    if !token.active {
        return Err(unauthorized_token());
    }
    if !token
        .scopes
        .iter()
        .any(|scope| scope == "api" || scope == "self_rotate")
    {
        return Err(WebError(StatusCode::FORBIDDEN, "Insufficient token scope"));
    }

    let today = Utc::now().date_naive();
    let expiry = expires_at.unwrap_or(today + Days::new(7));
    if expiry > today + Days::new(365) {
        return Err(bad_request("Expiration date is more than 365 days away"));
    }
    sqlx::query("UPDATE personal_access_tokens SET revoked_at=clock_timestamp() WHERE id=$1")
        .bind(token.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let (token_id, raw) = insert_token(
        &mut tx,
        owner,
        &token.name,
        token.description.as_deref(),
        &token.scopes,
        expiry,
    )
    .await?;
    let replacement = issued_token(&mut tx, token_id, raw).await?;
    tx.commit().await.map_err(internal)?;
    Ok(replacement)
}
