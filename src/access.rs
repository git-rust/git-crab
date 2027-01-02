pub(crate) mod granular;

use anyhow::{Result, bail};
use axum::{
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use std::io::Write;
use uuid::Uuid;

pub(crate) const PERSONAL_TOKEN_SCOPES: &[&str] = &[
    "api",
    "read_api",
    "read_repository",
    "write_repository",
    "read_registry",
    "write_registry",
    "self_rotate",
];

pub type WebResult<T> = Result<T, WebError>;

#[derive(Debug)]
pub struct WebError(pub StatusCode, pub &'static str);
impl IntoResponse for WebError {
    fn into_response(self) -> Response {
        let mut response = (self.0, self.1).into_response();
        if self.0 == StatusCode::UNAUTHORIZED {
            response.headers_mut().insert(
                header::WWW_AUTHENTICATE,
                "Basic realm=\"Git\"".parse().unwrap(),
            );
        }
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
        response
    }
}
pub fn internal(error: impl std::fmt::Display) -> WebError {
    eprintln!("server error: {error}");
    WebError(StatusCode::INTERNAL_SERVER_ERROR, "Internal error")
}
pub fn missing() -> WebError {
    WebError(StatusCode::NOT_FOUND, "Not found")
}

pub fn valid_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    (1..=64).contains(&bytes.len())
        && bytes[0].is_ascii_lowercase()
        && bytes
            .iter()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'-' | b'_'))
}

pub(crate) fn random_credential(prefix: &str) -> (String, [u8; 32]) {
    let secret = format!(
        "{prefix}{}{}",
        Uuid::new_v4().simple(),
        Uuid::new_v4().simple()
    );
    let digest = Sha256::digest(secret.as_bytes()).into();
    (secret, digest)
}

pub async fn set_admin(db: &PgPool, user: &str, enabled: bool) -> Result<()> {
    let result = sqlx::query("UPDATE accounts SET instance_admin=$2 WHERE username=$1")
        .bind(user)
        .bind(enabled)
        .execute(db)
        .await?;
    anyhow::ensure!(result.rows_affected() == 1, "unknown account");
    Ok(())
}

pub async fn issue_token(db: &PgPool, user: &str, replace: bool) -> Result<()> {
    if !valid_name(user) {
        bail!("invalid username, expected [a-z][a-z0-9_-]{{0,63}}");
    }
    let (token, digest) = random_credential("fg_");
    let statement = if replace {
        "UPDATE accounts SET token_digest=$2 WHERE username=$1"
    } else {
        "INSERT INTO accounts (username, token_digest) VALUES ($1,$2) ON CONFLICT DO NOTHING"
    };
    if sqlx::query(statement)
        .bind(user)
        .bind(digest.as_slice())
        .execute(db)
        .await?
        .rows_affected()
        != 1
    {
        bail!(
            "could not {} account {user}",
            if replace {
                "rotate token for"
            } else {
                "create"
            }
        );
    }
    // The operator CLI returns the credential once on stdout. Keep it out
    // of diagnostics and propagate pipe failures without printing the value.
    let mut output = std::io::stdout().lock();
    writeln!(output, "{token}")?;
    output.flush()?;
    Ok(())
}

pub async fn identify(db: &PgPool, headers: &HeaderMap) -> WebResult<String> {
    authenticated_token(db, headers)
        .await
        .map(|(actor, _)| actor)
}

pub(crate) async fn authenticated_token(
    db: &PgPool,
    headers: &HeaderMap,
) -> WebResult<(String, [u8; 32])> {
    authenticate_basic(db, headers, Some(&["api"])).await
}

pub(crate) async fn git_token(
    db: &PgPool,
    headers: &HeaderMap,
    write: bool,
) -> WebResult<(String, [u8; 32])> {
    let scopes: &[&str] = if write {
        &["api", "write_repository"]
    } else {
        &["api", "read_api", "write_repository", "read_repository"]
    };
    if let Some((scheme, encoded)) = headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split_once(' '))
        && let Ok((name, digest)) = basic_digest(scheme, encoded)
        && name == "oauth2"
        && let Some(actor) = oauth_owner(db, &digest, Some(scopes)).await?
    {
        return Ok((actor, digest));
    }
    authenticate_basic(db, headers, Some(scopes)).await
}

async fn authenticate_basic(
    db: &PgPool,
    headers: &HeaderMap,
    scopes: Option<&[&str]>,
) -> WebResult<(String, [u8; 32])> {
    let denied = || WebError(StatusCode::UNAUTHORIZED, "Credentials required");
    let auth = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .ok_or_else(denied)?;
    let (scheme, encoded) = auth.split_once(' ').ok_or_else(denied)?;
    if scheme == "ForgeSession" {
        let digest: [u8; 32] = Sha256::digest(encoded.as_bytes()).into();
        let user = sqlx::query_scalar(
            "WITH eligible AS (
            SELECT s.username FROM browser_sessions s JOIN accounts a USING(username)
            WHERE s.digest=$1 AND s.expires_at>statement_timestamp() AND NOT a.blocked
              AND (a.login_locked_until IS NULL OR a.login_locked_until<=statement_timestamp())
        ), touched AS (
            UPDATE browser_sessions SET last_seen_at=statement_timestamp()
            WHERE digest=$1 AND username IN (SELECT username FROM eligible)
              AND (last_seen_at IS NULL OR last_seen_at < statement_timestamp()-interval '1 minute')
        ) SELECT username FROM eligible",
        )
        .bind(digest.as_slice())
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(denied)?;
        return Ok((user, digest));
    }
    let (user, digest) = basic_digest(scheme, encoded)?;
    let mut conn = db.acquire().await.map_err(internal)?;
    let actor = credential_owner(&mut conn, &digest, Some(&user), scopes)
        .await?
        .ok_or_else(denied)?;
    Ok((actor, digest))
}

// The cutover listener accepts API credentials only. It never refreshes
// sessions or updates last-used timestamps while a write fence is active.
tokio::task_local! { static FROZEN_READ: (); }

pub(crate) async fn validation_actor(db: &PgPool, headers: &HeaderMap) -> WebResult<String> {
    if headers
        .get(header::AUTHORIZATION)
        .and_then(|h| h.to_str().ok())
        .is_some_and(|s| s.starts_with("ForgeSession "))
    {
        return Err(WebError(
            StatusCode::UNAUTHORIZED,
            "API credentials required",
        ));
    }
    FROZEN_READ
        .scope((), READ_API_REQUEST.scope((), identify_v4(db, headers)))
        .await
}

tokio::task_local! { static CREDENTIAL_PEER: std::net::IpAddr; }

pub(crate) fn peer_address() -> Option<String> {
    CREDENTIAL_PEER.try_with(ToString::to_string).ok()
}

pub(crate) async fn credential_peer(
    request: axum::extract::Request,
    next: axum::middleware::Next,
) -> Response {
    let peer = request
        .extensions()
        .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
        .map(|address| address.0.ip().to_canonical());
    match peer {
        Some(peer) => CREDENTIAL_PEER.scope(peer, next.run(request)).await,
        None => next.run(request).await,
    }
}

async fn credential_owner(
    db: &mut PgConnection,
    digest: &[u8; 32],
    username: Option<&str>,
    scopes: Option<&[&str]>,
) -> WebResult<Option<String>> {
    let ip = peer_address();
    let track_usage = FROZEN_READ.try_with(|_| ()).is_err();
    type Credential = (
        String,
        bool,
        Option<i64>,
        Option<sqlx::types::Json<Vec<granular::Grant>>>,
        bool,
    );
    let result: Option<Credential> = sqlx::query_as(
        "WITH credential AS MATERIALIZED (
           SELECT t.id,t.username,t.granular_scopes,a.blocked,
              (t.granular_scopes IS NULL AND ($3::text[] IS NULL OR t.scopes && $3)) AS allowed
           FROM personal_access_tokens t JOIN accounts a ON a.username=t.username
           WHERE t.digest=$1 AND ($2::text IS NULL OR t.username=$2)
             AND t.revoked_at IS NULL AND t.expires_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
             AND (NOT a.resource_bot OR EXISTS(SELECT FROM resource_token_bots b WHERE b.username=t.username))
         ), touched AS MATERIALIZED (
           SELECT forge_touch_personal_token(id,$4) FROM credential WHERE allowed AND NOT blocked AND $5
         ) SELECT username,true,NULL::bigint,NULL::jsonb,blocked FROM accounts
           WHERE token_digest=$1 AND NOT resource_bot AND ($2::text IS NULL OR username=$2)
           UNION ALL SELECT c.username,c.allowed,c.id,c.granular_scopes,c.blocked FROM credential c LEFT JOIN touched ON true LIMIT 1",
    ).bind(digest.as_slice()).bind(username).bind(scopes).bind(&ip).bind(track_usage)
    .fetch_optional(&mut *db).await.map_err(internal)?;
    match result {
        None => Ok(None),
        Some((_, _, _, _, true)) => Err(WebError(
            StatusCode::FORBIDDEN,
            "403 Forbidden - Your account has been blocked.",
        )),
        Some((user, true, _, _, false)) => Ok(Some(user)),
        Some((user, false, Some(id), Some(grants), false))
            if granular::allows(db, &user, &grants, scopes).await? =>
        {
            if track_usage {
                sqlx::query("SELECT forge_touch_personal_token($1,$2)")
                    .bind(id)
                    .bind(ip)
                    .execute(db)
                    .await
                    .map_err(internal)?;
            }
            Ok(Some(user))
        }
        Some(_) => Err(WebError(StatusCode::FORBIDDEN, "Insufficient token scope")),
    }
}

async fn oauth_grant<'c>(
    db: impl sqlx::PgExecutor<'c>,
    digest: &[u8; 32],
) -> WebResult<Option<(String, Vec<String>)>> {
    sqlx::query_as("SELECT username,scopes FROM oauth_grants JOIN accounts USING(username) WHERE NOT blocked AND digest=$1 AND expires_at>statement_timestamp()")
        .bind(digest.as_slice()).fetch_optional(db).await.map_err(internal)
}

async fn oauth_owner(
    db: &PgPool,
    digest: &[u8; 32],
    scopes: Option<&[&str]>,
) -> WebResult<Option<String>> {
    let Some((actor, granted)) = oauth_grant(db, digest).await? else {
        return Ok(None);
    };
    if scopes.is_some_and(|required| {
        !granted
            .iter()
            .any(|scope| required.contains(&scope.as_str()))
    }) {
        return Err(WebError(StatusCode::FORBIDDEN, "Insufficient token scope"));
    }
    Ok(Some(actor))
}

fn basic_digest(scheme: &str, encoded: &str) -> WebResult<(String, [u8; 32])> {
    let denied = || WebError(StatusCode::UNAUTHORIZED, "Credentials required");
    if !scheme.eq_ignore_ascii_case("basic") || encoded.len() > 512 {
        return Err(denied());
    }
    let decoded = STANDARD.decode(encoded).map_err(|_| denied())?;
    let (user, token) = std::str::from_utf8(&decoded)
        .ok()
        .and_then(|s| s.split_once(':'))
        .ok_or_else(denied)?;
    if !valid_name(user) {
        return Err(denied());
    }
    let digest: [u8; 32] = Sha256::digest(token.as_bytes()).into();
    Ok((user.to_owned(), digest))
}

pub(crate) struct RegistryCredential {
    pub actor: String,
    pub pull: bool,
    pub push: bool,
    pub delete: bool,
    pub project_id: Option<Uuid>,
}

pub(crate) async fn registry_token(
    db: &mut sqlx::PgConnection,
    headers: &HeaderMap,
) -> WebResult<RegistryCredential> {
    let (scheme, encoded) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split_once(' '))
        .ok_or(WebError(StatusCode::UNAUTHORIZED, "Credentials required"))?;
    let (user, digest) = basic_digest(scheme, encoded)?;
    if user == "gitlab-ci-token" {
        let job: Option<(String, Uuid)> = sqlx::query_as(
            "SELECT coalesce(j.retry_actor,c.actor),c.project_id FROM ci_jobs j
             JOIN ci_pipelines c ON c.id=j.pipeline_id
             JOIN project_access a ON a.id=c.project_id AND a.actor=coalesce(j.retry_actor,c.actor) AND NOT EXISTS(SELECT FROM accounts account WHERE account.username=a.actor AND account.blocked)
             WHERE j.job_token_digest=$1 AND j.status='running' AND j.deadline_at>clock_timestamp()",
        )
        .bind(digest.as_slice())
        .fetch_optional(&mut *db)
        .await
        .map_err(internal)?;
        if let Some((actor, project_id)) = job {
            return Ok(RegistryCredential {
                actor,
                pull: true,
                push: true,
                delete: true,
                project_id: Some(project_id),
            });
        }
    }
    if user == "oauth2"
        && let Some((actor, scopes)) = oauth_grant(&mut *db, &digest).await?
    {
        let has = |allowed: &[&str]| scopes.iter().any(|scope| allowed.contains(&scope.as_str()));
        let pull = has(&["api", "read_api", "read_registry"]);
        let push = has(&["api", "write_registry"]);
        if !pull && !push {
            return Err(WebError(StatusCode::FORBIDDEN, "Insufficient token scope"));
        }
        return Ok(RegistryCredential {
            actor,
            pull,
            push,
            delete: push && has(&["api"]),
            project_id: None,
        });
    }
    let pull = registry_scope(db, &user, &digest, &["api", "read_api", "read_registry"]).await?;
    let push = registry_scope(db, &user, &digest, &["api", "write_registry"]).await?;
    if !pull && !push {
        return Err(WebError(StatusCode::FORBIDDEN, "Insufficient token scope"));
    }
    let delete = push && registry_scope(db, &user, &digest, &["api"]).await?;
    Ok(RegistryCredential {
        actor: user,
        pull,
        push,
        delete,
        project_id: None,
    })
}

async fn registry_scope(
    db: &mut sqlx::PgConnection,
    user: &str,
    digest: &[u8; 32],
    scopes: &[&str],
) -> WebResult<bool> {
    match credential_owner(db, digest, Some(user), Some(scopes)).await {
        Ok(Some(_)) => Ok(true),
        Ok(None) => Err(WebError(StatusCode::UNAUTHORIZED, "Invalid access token")),
        Err(WebError(StatusCode::FORBIDDEN, _)) => Ok(false),
        Err(error) => Err(error),
    }
}

/// Check a CI credential for the Git read transport and resolve its saved checkout.
pub(crate) async fn job_checkout(
    db: &PgPool,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
) -> WebResult<Option<(Uuid, String, Uuid)>> {
    let Some((scheme, encoded)) = headers
        .get(header::AUTHORIZATION)
        .and_then(|h| h.to_str().ok())
        .and_then(|h| h.split_once(' '))
    else {
        return Ok(None);
    };
    if !scheme.eq_ignore_ascii_case("basic") {
        return Ok(None);
    }
    let (user, digest) = basic_digest(scheme, encoded)?;
    if user != "gitlab-ci-token" {
        return Ok(None);
    }
    let grant = sqlx::query_as("SELECT c.project_id,coalesce(j.retry_actor,c.actor),c.checkout_id FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
        JOIN project_access a ON a.id=c.project_id AND a.actor=coalesce(j.retry_actor,c.actor) AND NOT EXISTS(SELECT FROM accounts account WHERE account.username=a.actor AND account.blocked)
        WHERE j.job_token_digest=$1 AND j.status='running' AND j.deadline_at>now() AND c.project_id=forge_project_for_route($2,$3)
        AND forge_repository_code_enabled(c.project_id)")
        .bind(digest.as_slice()).bind(owner).bind(name).fetch_optional(db).await.map_err(internal)?;
    Ok(grant)
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Permission {
    Guest,
    Plan,
    Read,
    Write,
    Maintain,
    Manage,
}

impl Permission {
    pub fn level(self) -> u8 {
        match self {
            Self::Guest => 10,
            Self::Plan => 15,
            Self::Read => 20,
            Self::Write => 30,
            Self::Maintain => 40,
            Self::Manage => 50,
        }
    }

    pub fn from_role(role: &str) -> WebResult<Self> {
        match role {
            "owner" => Ok(Self::Manage),
            "maintainer" => Ok(Self::Maintain),
            "writer" => Ok(Self::Write),
            "reader" => Ok(Self::Read),
            "guest" => Ok(Self::Guest),
            "planner" => Ok(Self::Plan),
            _ => Err(internal("unknown project role")),
        }
    }
}

pub async fn identify_v4(db: &PgPool, headers: &HeaderMap) -> WebResult<String> {
    authenticated_v4(db, headers).await.map(|(actor, _)| actor)
}

// The v4 router scopes GET/HEAD requests. GraphQL scopes query-only batches.
tokio::task_local! { pub(crate) static READ_API_REQUEST: (); }

pub(crate) async fn authenticated_v4(
    db: &PgPool,
    headers: &HeaderMap,
) -> WebResult<(String, [u8; 32])> {
    let scopes: &[&str] = if READ_API_REQUEST.try_with(|_| ()).is_ok() {
        &["api", "read_api"]
    } else {
        &["api"]
    };
    authenticate_v4_with_scopes(db, headers, Some(scopes)).await
}

pub(crate) async fn profile_actor(db: &PgPool, headers: &HeaderMap) -> WebResult<String> {
    authenticate_v4_with_scopes(db, headers, Some(&["api", "read_api", "read_user"]))
        .await
        .map(|(actor, _)| actor)
}

// Only the personal-token self operations use this policy. They subsequently require
// a personal-token row matching the authenticated username and digest.
pub(crate) async fn authenticated_v4_any_scope(
    db: &PgPool,
    headers: &HeaderMap,
) -> WebResult<(String, [u8; 32])> {
    authenticate_v4_with_scopes(db, headers, None).await
}

pub(crate) fn v4_header_token(headers: &HeaderMap) -> WebResult<Option<&str>> {
    let denied = || WebError(StatusCode::UNAUTHORIZED, "Invalid access token");
    let token = if let Some(value) = headers.get("private-token") {
        value.to_str().map_err(|_| denied())?
    } else if let Some((scheme, value)) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split_once(' '))
        && scheme.eq_ignore_ascii_case("bearer")
    {
        value
    } else {
        return Ok(None);
    };
    if token.is_empty() || token.len() > 512 {
        return Err(denied());
    }
    Ok(Some(token))
}

async fn authenticate_v4_with_scopes(
    db: &PgPool,
    headers: &HeaderMap,
    scopes: Option<&[&str]>,
) -> WebResult<(String, [u8; 32])> {
    let denied = || WebError(StatusCode::UNAUTHORIZED, "Invalid access token");
    let Some(token) = v4_header_token(headers)? else {
        return authenticate_basic(db, headers, scopes).await;
    };
    let digest: [u8; 32] = Sha256::digest(token.as_bytes()).into();
    let actor = if !headers.contains_key("private-token") && token.starts_with("gloas-") {
        oauth_owner(db, &digest, scopes).await?
    } else {
        let mut conn = db.acquire().await.map_err(internal)?;
        credential_owner(&mut conn, &digest, None, scopes).await?
    }
    .ok_or_else(denied)?;
    Ok((actor, digest))
}

pub(crate) async fn lock_token(
    conn: &mut sqlx::PgConnection,
    user: &str,
    digest: &[u8; 32],
) -> WebResult<()> {
    let row: Option<Vec<u8>> = sqlx::query_scalar(
        "SELECT token_digest FROM accounts WHERE username=$1 AND NOT resource_bot AND NOT blocked FOR SHARE",
    )
    .bind(user)
    .fetch_optional(&mut *conn)
    .await
    .map_err(internal)?;
    if row.as_deref() != Some(digest) {
        let session = sqlx::query("SELECT FROM browser_sessions s JOIN accounts a USING(username)
            WHERE s.username=$1 AND NOT a.blocked AND s.digest=$2 AND s.expires_at>clock_timestamp()
              AND (a.login_locked_until IS NULL OR a.login_locked_until<=clock_timestamp()) FOR SHARE OF s")
            .bind(user).bind(digest.as_slice()).fetch_optional(&mut *conn).await.map_err(internal)?;
        if session.is_none() {
            let personal = sqlx::query("SELECT FROM personal_access_tokens t JOIN accounts a ON a.username=t.username
                WHERE t.username=$1 AND NOT a.blocked AND t.digest=$2 AND t.revoked_at IS NULL
                AND t.expires_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
                AND (NOT a.resource_bot OR EXISTS(SELECT FROM resource_token_bots b WHERE b.username=t.username)) FOR SHARE OF t")
                .bind(user).bind(digest.as_slice()).fetch_optional(&mut *conn).await.map_err(internal)?;
            if personal.is_none() {
                sqlx::query("SELECT FROM oauth_grants JOIN accounts USING(username) WHERE NOT blocked AND username=$1 AND digest=$2 AND expires_at>statement_timestamp() FOR SHARE")
                    .bind(user).bind(digest.as_slice()).fetch_optional(conn).await.map_err(internal)?
                    .ok_or(WebError(StatusCode::UNAUTHORIZED, "Invalid or expired credential"))?;
            }
        }
    }
    Ok(())
}

/// Git reads may also come from visitors to a published public repository.
pub async fn readable_git_project(
    db: &PgPool,
    user: &str,
    owner: &str,
    name: &str,
    wiki: bool,
) -> WebResult<Uuid> {
    let scope = if wiki {
        "forge_readable_projects"
    } else {
        "forge_visible_projects"
    };
    let project: Option<(Uuid, bool)> = sqlx::query_as(&format!(
        "SELECT id, ($4 OR forge_repository_code_readable(id,$1))
        FROM {scope}($1) WHERE id=forge_project_for_route($2,$3)"
    ))
    .bind(user)
    .bind(owner)
    .bind(name)
    .bind(wiki)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    match project {
        Some((id, true)) => Ok(id),
        _ if user.is_empty() => Err(WebError(StatusCode::UNAUTHORIZED, "Credentials required")),
        Some((_, false)) => Err(repository_forbidden()),
        None => Err(missing()),
    }
}

fn repository_forbidden() -> WebError {
    WebError(StatusCode::FORBIDDEN, "Repository access is unavailable")
}

pub(crate) async fn require_git_code<'c>(
    db: impl sqlx::PgExecutor<'c>,
    project: Uuid,
    actor: &str,
    required: Permission,
) -> WebResult<()> {
    let allowed: bool = sqlx::query_scalar(
        "SELECT CASE WHEN $3 THEN forge_repository_code_enabled($1)
                     ELSE forge_repository_code_readable($1,$2) END",
    )
    .bind(project)
    .bind(actor)
    .bind(required >= Permission::Write)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    if !allowed {
        return Err(repository_forbidden());
    }
    Ok(())
}

pub(crate) async fn lock_git_repository(
    db: &mut sqlx::PgConnection,
    project: Uuid,
) -> WebResult<()> {
    sqlx::query("SET LOCAL lock_timeout='10s'")
        .execute(&mut *db)
        .await
        .map_err(internal)?;
    sqlx::query("SELECT id FROM forge_projects WHERE id=$1 AND ready FOR SHARE")
        .bind(project)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    Ok(())
}

pub async fn authorize(
    db: &PgPool,
    user: &str,
    owner: &str,
    name: &str,
    required: Permission,
) -> WebResult<(Uuid, Permission)> {
    authorize_repository(db, user, owner, name, required, false).await
}

pub(crate) async fn authorize_repository(
    db: &PgPool,
    user: &str,
    owner: &str,
    name: &str,
    required: Permission,
    lfs: bool,
) -> WebResult<(Uuid, Permission)> {
    // Match CE's hidden-project response before testing write permission.
    let row: Option<(Uuid, String)> = sqlx::query_as(
        "SELECT id,role FROM project_access WHERE actor=$1 AND id=forge_project_for_route($2,$3)
        AND (NOT $4 OR forge_lfs_enabled(id))",
    )
    .bind(user)
    .bind(owner)
    .bind(name)
    .bind(lfs)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    let (id, role) = row.ok_or_else(missing)?;
    let granted = Permission::from_role(&role)?;
    if required >= Permission::Write {
        crate::v4::lifecycle::writable(&mut *db.acquire().await.map_err(internal)?, id).await?;
    }
    if granted >= required {
        Ok((id, granted))
    } else {
        Err(WebError(
            StatusCode::FORBIDDEN,
            "Insufficient project permissions",
        ))
    }
}
