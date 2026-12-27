pub(crate) mod account_lock;
pub(crate) mod active;
pub(crate) mod group_mfa;
mod login_csrf;
pub mod passkeys;
pub mod recovery;
pub mod registration;
mod remember;
mod totp;
mod totp_login;
pub(crate) mod two_factor_settings;
mod view;

pub(crate) fn page_locale(headers: &axum::http::HeaderMap) -> &'static str {
    view::Language::preferred(headers).text("en", "ru")
}
pub(crate) use view::set_language_cookie;
pub use view::{asset, page};

use crate::{
    App,
    access::{WebError, WebResult, authenticated_token, internal, lock_token, valid_name},
};
use anyhow::{Context, Result, ensure};
use argon2::{
    Argon2,
    password_hash::{PasswordHasher, PasswordVerifier, phc::PasswordHash},
};
use axum::{
    Form,
    extract::{Request, State},
    http::{HeaderMap, HeaderValue, Method, StatusCode, Uri, header},
    middleware::Next,
    response::{IntoResponse, Redirect, Response},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use std::{
    io::{IsTerminal, Read},
    sync::LazyLock,
};
use tokio::sync::Semaphore;
use uuid::Uuid;

const SESSION_TTL: i32 = 12 * 3600;
const COOKIE: &str = "forge_session";
const RETURN_COOKIE: &str = "forge_return_to";
const MAX_RETURN_PATH: usize = 2048;
static PASSWORD_WORK: Semaphore = Semaphore::const_new(4);
// Unknown accounts do the same costly hash verification as known accounts.
static DUMMY: LazyLock<String> = LazyLock::new(|| {
    Argon2::default()
        .hash_password(Uuid::new_v4().as_bytes())
        .expect("hash dummy password")
        .to_string()
});

pub async fn set_password(db: &PgPool, user: &str) -> Result<()> {
    ensure!(valid_name(user), "invalid account name");
    ensure!(
        !std::io::stdin().is_terminal(),
        "supply the password on standard input from a pipe or a file"
    );
    let mut raw = Vec::new();
    std::io::stdin().take(1027).read_to_end(&mut raw)?;
    if raw.last() == Some(&b'\n') {
        raw.pop();
        if raw.last() == Some(&b'\r') {
            raw.pop();
        }
    }
    ensure!(
        (12..=1024).contains(&raw.len())
            && !raw.contains(&0)
            && !raw.contains(&b'\n')
            && !raw.contains(&b'\r'),
        "expected one password of 12 to 1024 bytes"
    );
    std::str::from_utf8(&raw).context("password must be UTF-8")?;
    let hash = Argon2::default()
        .hash_password(&raw)
        .map_err(|e| anyhow::anyhow!("cannot set password: {e}"))?
        .to_string();
    let mut tx = db.begin().await?;
    ensure!(
        sqlx::query("UPDATE accounts SET password_hash=$2,pending_primary_email=NULL,primary_email_confirmation=NULL,primary_email_confirmation_expires_at=NULL WHERE username=$1")
            .bind(user)
            .bind(hash)
            .execute(&mut *tx)
            .await?
            .rows_affected()
            == 1,
        "unknown account"
    );
    sqlx::query("DELETE FROM browser_sessions WHERE username=$1")
        .bind(user)
        .execute(&mut *tx)
        .await?;
    remember::revoke_all(&mut tx, user).await?;
    account_lock::clear(&mut tx, user)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
    tx.commit().await?;
    Ok(())
}

pub(crate) async fn verify_current_password(
    hash: Option<String>,
    password: String,
) -> WebResult<bool> {
    if password.is_empty() || password.len() > 1024 {
        return Ok(false);
    }
    let permit = PASSWORD_WORK
        .try_acquire()
        .map_err(|_| WebError(StatusCode::TOO_MANY_REQUESTS, "Please retry shortly"))?;
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let password_hash = hash.as_deref().unwrap_or(DUMMY.as_str());
        let valid = PasswordHash::new(password_hash).ok().is_some_and(|hash| {
            Argon2::default()
                .verify_password(password.as_bytes(), &hash)
                .is_ok()
        });
        hash.is_some() && valid
    })
    .await
    .map_err(internal)
}

pub(crate) fn same_origin(app: &App, headers: &HeaderMap) -> bool {
    let expected = app.origin.origin().ascii_serialization();
    headers.get(header::ORIGIN).and_then(|v| v.to_str().ok()) == Some(expected.as_str())
}

fn cookie_values<'a>(headers: &'a HeaderMap, name: &'a str) -> impl Iterator<Item = &'a str> {
    headers
        .get_all(header::COOKIE)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|s| s.split(';'))
        .filter_map(|kv| kv.trim().split_once('='))
        .filter_map(move |(k, v)| (k == name).then_some(v))
}

pub(crate) fn has_session_cookie(headers: &HeaderMap) -> bool {
    cookie_values(headers, COOKIE).next().is_some()
}

fn credential_cookie<'a>(headers: &'a HeaderMap, name: &'a str) -> Option<&'a str> {
    cookie_values(headers, name)
        .find(|value| value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
}

fn session_cookie(headers: &HeaderMap) -> Option<&str> {
    credential_cookie(headers, COOKIE)
}

pub(crate) fn browser_session_digest(headers: &HeaderMap) -> Option<[u8; 32]> {
    let value = headers.get(header::AUTHORIZATION)?.to_str().ok()?;
    let secret = value.strip_prefix("ForgeSession ")?;
    Some(Sha256::digest(secret.as_bytes()).into())
}

pub async fn browser(State(app): State<App>, mut req: Request, next: Next) -> Response {
    // The session scheme is supplied only by this middleware on the web and JSON routes.
    let explicit = req.headers().get(header::AUTHORIZATION);
    if explicit.and_then(|v| v.to_str().ok()).is_some_and(|h| {
        h.split_ascii_whitespace()
            .next()
            .is_some_and(|s| s.eq_ignore_ascii_case("ForgeSession"))
    }) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let mut restored = None;
    // RFC 8058 one-click unsubscribe authenticates the delivery token alone.
    // With no-referrer, the browser's confirmation POST can have a null Origin.
    let delivery_post =
        req.method() == Method::POST && crate::web::is_unsubscribe(req.uri().path());
    if explicit.is_none()
        && !delivery_post
        && !matches!(req.uri().path(), "/oauth/token" | "/oauth/revoke")
        && !req.headers().contains_key("private-token")
        && !req.uri().path().contains(".git/")
    {
        let safe = matches!(*req.method(), Method::GET | Method::HEAD | Method::OPTIONS);
        let session = session_cookie(req.headers());
        if session.is_none()
            && safe
            && !req.uri().path().starts_with("/assets/")
            && let Some(secret) = remember::secret(req.headers())
        {
            match remember::resume(&app, req.headers(), secret).await {
                Ok(session) => restored = session,
                Err(error) => return error.into_response(),
            }
        }
        if let Some(secret) = session.or(restored.as_deref()) {
            if !safe && !same_origin(&app, req.headers()) {
                return StatusCode::FORBIDDEN.into_response();
            }
            if !req.uri().path().starts_with("/assets/") {
                match account_lock::observe_session(&app, req.headers(), secret).await {
                    Ok(true) => return locked_browser_response(&app, &req),
                    Ok(false) => {}
                    Err(error) => return error.into_response(),
                }
            }
            let html = crate::web::accepts_html(req.headers());
            match group_mfa::gate(&app, req.uri().path(), html, secret).await {
                Ok(Some(mut response)) => {
                    restore_session_cookie(&app, &mut response, restored.as_deref());
                    return response;
                }
                Ok(None) => {}
                Err(error) => return error.into_response(),
            }
            let mut auth = HeaderValue::from_str(&format!("ForgeSession {secret}"))
                .expect("hex session token");
            auth.set_sensitive(true);
            req.headers_mut().insert(header::AUTHORIZATION, auth);
        }
    }
    let mut response = next.run(req).await;
    restore_session_cookie(&app, &mut response, restored.as_deref());
    response
}

fn restore_session_cookie(app: &App, response: &mut Response, restored: Option<&str>) {
    if let Some(secret) = restored {
        response.headers_mut().append(
            header::SET_COOKIE,
            HeaderValue::from_str(&cookie(app, COOKIE, secret, "/", SESSION_TTL as u32))
                .expect("hex session token"),
        );
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    }
}

fn locked_browser_response(app: &App, req: &Request) -> Response {
    let html = crate::web::accepts_html(req.headers());
    let mut response = if html && !req.uri().path().starts_with("/api/") {
        account_lock::locked_login_redirect(app)
    } else {
        (
            StatusCode::UNAUTHORIZED,
            [(header::CACHE_CONTROL, "no-store")],
        )
            .into_response()
    };
    for (name, value) in [
        (COOKIE, cookie(app, COOKIE, "", "/", 0)),
        ("forge_remember", remember::header(app, "")),
    ] {
        response
            .headers_mut()
            .append(header::SET_COOKIE, value.parse().expect(name));
    }
    response
}

fn cookie(app: &App, name: &str, value: &str, path: &str, ttl: u32) -> String {
    let secure = if app.origin.scheme() == "https" {
        "; Secure"
    } else {
        ""
    };
    format!("{name}={value}; Path={path}; Max-Age={ttl}; HttpOnly; SameSite=Lax{secure}")
}

fn return_path(value: &str) -> Option<&str> {
    if value.len() > MAX_RETURN_PATH || !value.starts_with('/') || value.starts_with("//") {
        return None;
    }
    let uri: Uri = value.parse().ok()?;
    if uri.path().contains('\\') || uri.path_and_query()?.as_str() != value {
        return None;
    }
    Some(value)
}

pub fn redirect_to_login(app: &App, uri: &Uri) -> Response {
    let mut response = (
        StatusCode::FOUND,
        [
            (header::CACHE_CONTROL, "no-store"),
            (header::LOCATION, "/users/sign_in"),
        ],
    )
        .into_response();
    if let Some(path) = uri
        .path_and_query()
        .and_then(|value| return_path(value.as_str()))
    {
        let value = URL_SAFE_NO_PAD.encode(path);
        response.headers_mut().append(
            header::SET_COOKIE,
            HeaderValue::from_str(&cookie(app, RETURN_COOKIE, &value, "/users", 600))
                .expect("base64 return path"),
        );
    }
    response
}

#[derive(Deserialize)]
pub struct Login {
    #[serde(default)]
    authenticity_token: String,
    #[serde(rename = "user[login]", default)]
    username: String,
    #[serde(rename = "user[password]", default)]
    password: String,
    #[serde(rename = "user[remember_me]", default)]
    remember_me: Option<String>,
    #[serde(rename = "user[otp_attempt]", default)]
    otp_attempt: Option<String>,
    #[serde(default)]
    two_factor_method: Option<String>,
}
impl Login {
    fn remember(&self) -> bool {
        self.remember_me.as_deref() == Some("1")
    }
}

pub(crate) fn has_browser_authorization(headers: &HeaderMap) -> bool {
    // Only the browser middleware can supply this scheme.
    headers
        .get(header::AUTHORIZATION)
        .is_some_and(|value| value.as_bytes().starts_with(b"ForgeSession "))
}

pub(crate) async fn authenticate_browser(
    db: &PgPool,
    headers: &HeaderMap,
) -> WebResult<(String, [u8; 32])> {
    if !has_browser_authorization(headers) {
        return Err(WebError(
            StatusCode::UNAUTHORIZED,
            "Browser session required",
        ));
    }
    authenticated_token(db, headers).await
}

pub(crate) async fn lock_browser_account(
    conn: &mut PgConnection,
    username: &str,
    digest: &[u8; 32],
) -> WebResult<()> {
    // Account mutations and recovery lock the account before touching sessions.
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR NO KEY UPDATE")
        .bind(username)
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
    lock_token(conn, username, digest).await
}

async fn signed_in(app: &App, headers: &HeaderMap) -> WebResult<bool> {
    match authenticate_browser(&app.db, headers).await {
        Ok(_) => Ok(true),
        Err(WebError(StatusCode::UNAUTHORIZED, _)) => Ok(false),
        Err(error) => Err(error),
    }
}

fn signed_in_redirect() -> Response {
    (
        StatusCode::FOUND,
        [(header::LOCATION, "/"), (header::CACHE_CONTROL, "no-store")],
    )
        .into_response()
}
pub(crate) fn valid_email(email: &str) -> bool {
    email.len() <= 254
        && email.split_once('@').is_some_and(|(local, domain)| {
            !local.is_empty() && !domain.is_empty() && !domain.contains('@')
        })
        && email
            .bytes()
            .all(|b| b.is_ascii_graphic() && !b",;<>():[]\\\"".contains(&b))
        && !email.starts_with('-')
}

/// Only a locally provisioned, trusted primary address can identify an account.
pub async fn set_primary_email(db: &PgPool, user: &str, email: &str) -> Result<()> {
    let email = email.trim();
    ensure!(
        valid_name(user) && valid_email(email),
        "invalid primary email"
    );
    let mut tx = db.begin().await?;
    registration::lock_identity(&mut tx, user, email)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
    ensure!(
        sqlx::query(
            "UPDATE accounts SET primary_email=$2,pending_primary_email=NULL,
               primary_email_confirmation=NULL,primary_email_confirmation_expires_at=NULL,
               public_email=CASE WHEN public_email=primary_email AND public_email <> $2 THEN '' ELSE public_email END,
               selected_commit_email=CASE WHEN selected_commit_email=primary_email AND selected_commit_email<>$2
                   THEN NULL ELSE selected_commit_email END,
               notification_email=CASE WHEN notification_email=primary_email AND notification_email<>$2
                   THEN NULL ELSE notification_email END
             WHERE username=$1",
        )
        .bind(user)
        .bind(email)
        .execute(&mut *tx)
        .await?
        .rows_affected()
            == 1,
        "unknown account"
    );
    tx.commit().await?;
    Ok(())
}

pub async fn login(
    State(app): State<App>,
    headers: HeaderMap,
    Form(input): Form<Login>,
) -> Response {
    let request_id = Uuid::new_v4();
    let mut response = match password_login(&app, &headers, input, request_id).await {
        Ok(response) => response,
        Err(error) => {
            if error.0.is_server_error() {
                login_audit("password_login", request_id, "error", None);
            }
            error.into_response()
        }
    };
    response.headers_mut().insert(
        "x-request-id",
        request_id.to_string().parse().expect("UUID header value"),
    );
    response
}

fn login_audit(kind: &str, request_id: Uuid, outcome: &str, user_id: Option<i64>) {
    let mut event = serde_json::json!({
        "event": kind,
        "time": chrono::Utc::now(),
        "outcome": outcome,
        "correlation_id": request_id,
    });
    if let Some(user_id) = user_id {
        event["user_id"] = user_id.into();
    }
    eprintln!("{event}");
}

async fn password_login(
    app: &App,
    headers: &HeaderMap,
    input: Login,
    request_id: Uuid,
) -> WebResult<Response> {
    if !same_origin(app, headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin login is required",
        ));
    }
    if signed_in(app, headers).await? {
        return Ok(signed_in_redirect());
    }
    let language = view::Language::preferred(headers);
    let form = login_csrf::Form::new(app, headers);
    if !form.accepts(&input.authenticity_token) {
        return Ok(view::login_notice(
            language,
            &form,
            language.text(
                "This sign-in form has expired. Please try again.",
                "Срок действия формы входа истёк. Попробуйте ещё раз.",
            ),
            StatusCode::UNPROCESSABLE_ENTITY,
        ));
    }
    if let Some(attempt) = input.otp_attempt.as_deref() {
        return totp_login::verify(
            app,
            headers,
            language,
            &form,
            attempt,
            input.two_factor_method.as_deref() == Some("recovery"),
            request_id,
        )
        .await;
    }
    if input.username.len() > 254 || input.password.len() > 1024 {
        return Ok(view::form(language, &form, Some(&input)));
    }
    let permit = PASSWORD_WORK
        .try_acquire()
        .map_err(|_| WebError(StatusCode::TOO_MANY_REQUESTS, "Please retry shortly"))?;
    let saved: Option<(String, String, bool)> = sqlx::query_as(
        "SELECT username,password_hash,false AS pending FROM accounts WHERE (username=lower($1) OR lower(primary_email)=lower($1)) AND password_hash IS NOT NULL
         UNION ALL SELECT username,password_hash,true FROM account_registrations WHERE username=lower($1) OR lower(email)=lower($1) ORDER BY pending LIMIT 1",
    )
    .bind(input.username.trim())
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    let mut input = input;
    let password = std::mem::take(&mut input.password);
    let (saved, verified) = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let hash = saved
            .as_ref()
            .map(|(_, h, _)| h.as_str())
            .unwrap_or_else(|| DUMMY.as_str());
        let parsed = PasswordHash::new(hash).map_err(|_| "invalid stored password hash")?;
        match Argon2::default().verify_password(password.as_bytes(), &parsed) {
            Ok(()) => Ok((saved, true)),
            Err(argon2::password_hash::Error::PasswordInvalid) => Ok((saved, false)),
            Err(_) => Err("password verification failed"),
        }
    })
    .await
    .map_err(internal)?
    .map_err(internal)?;
    let invalid = || {
        login_audit("password_login", request_id, "invalid_credentials", None);
        view::form(language, &form, Some(&input))
    };
    let Some((username, hash, pending)) = saved else {
        return Ok(invalid());
    };
    if pending {
        if !verified {
            return Ok(invalid());
        }
        return Ok(view::login_notice(
            language,
            &form,
            language.text(
                "Your account is pending approval from your GitCrab administrator and hence blocked. Please contact your GitCrab administrator if you think this is an error.",
                "Ваша учётная запись ожидает одобрения администратором GitCrab.",
            ),
            StatusCode::UNPROCESSABLE_ENTITY,
        ));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    // Lock in the same order as password rotation and in-flight protected writes.
    let user_id: Option<i64> = sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1 AND password_hash=$2 AND (username=lower($3) OR lower(primary_email)=lower($3)) FOR NO KEY UPDATE")
        .bind(&username)
        .bind(&hash)
        .bind(input.username.trim())
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?;
    let Some(user_id) = user_id else {
        return Ok(invalid());
    };
    if account_lock::locked(&mut tx, &username).await? {
        if verified && totp::enabled_id(&mut tx, user_id).await? {
            return Ok(account_lock::locked_login_redirect(app));
        }
        return Ok(invalid());
    }
    if !verified {
        let mail = account_lock::failure(&mut tx, &username).await?;
        tx.commit().await.map_err(internal)?;
        if let Some(mail) = mail {
            mail.deliver(app);
        }
        return Ok(invalid());
    }
    if totp::enabled_id(&mut tx, user_id).await? {
        let response =
            totp_login::start(app, headers, user_id, &hash, input.remember(), tx).await?;
        login_audit(
            "password_login",
            request_id,
            "two_factor_required",
            Some(user_id),
        );
        return Ok(response);
    }
    account_lock::clear(&mut tx, &username).await?;
    let response = issue_session(app, headers, &username, input.remember(), tx).await?;
    login_audit("password_login", request_id, "success", Some(user_id));
    Ok(response)
}

async fn issue_session(
    app: &App,
    headers: &HeaderMap,
    username: &str,
    remember: bool,
    mut tx: sqlx::Transaction<'_, sqlx::Postgres>,
) -> WebResult<Response> {
    let (secret, digest) = session_secret();
    sqlx::query("DELETE FROM browser_sessions WHERE expires_at<=now() OR digest=$1")
        .bind(session_cookie(headers).map(|s| Sha256::digest(s.as_bytes()).to_vec()))
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    sqlx::query("DELETE FROM browser_remember_tokens WHERE expires_at<=statement_timestamp()")
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if let Some(previous) = remember::secret(headers) {
        remember::remove(&mut tx, previous).await?;
    }
    let remembered = if remember {
        Some(remember::issue(&mut tx, username).await?)
    } else {
        None
    };
    insert_session(&mut tx, headers, username, &digest, SESSION_TTL).await?;
    // Only completed interactive sign-ins pass here. A remembered session
    // renewal uses insert_session directly. CE persists at most once an hour.
    // Both assignments see the same old row. Only a known first sign-in
    // uses this event's timestamp for both fields, as in Devise Trackable.
    let language: Option<String> = sqlx::query_scalar(
        "WITH sign_in AS (
            UPDATE accounts SET
                last_sign_in_at=CASE
                    WHEN current_sign_in_at IS NOT NULL THEN current_sign_in_at
                    WHEN sign_ins_tracked_from_creation AND NOT EXISTS (
                        SELECT FROM gitlab_account_imports WHERE username=$1
                    ) THEN statement_timestamp()
                END,
                current_sign_in_at=statement_timestamp()
            WHERE username=$1 AND (current_sign_in_at IS NULL
                OR current_sign_in_at <= statement_timestamp() - interval '1 hour')
         )
         SELECT profile_details->>'preferred_language' FROM accounts WHERE username=$1",
    )
    .bind(username)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    totp_login::clear(app, headers, &mut tx).await?;
    tx.commit().await.map_err(internal)?;
    let saved_path = cookie_values(headers, RETURN_COOKIE).next();
    let destination = saved_path
        .filter(|value| value.len() <= (MAX_RETURN_PATH * 4).div_ceil(3))
        .and_then(|value| URL_SAFE_NO_PAD.decode(value).ok())
        .and_then(|value| String::from_utf8(value).ok());
    let mut response = (
        [
            (
                header::SET_COOKIE,
                cookie(app, COOKIE, &secret, "/", SESSION_TTL as u32),
            ),
            (header::CACHE_CONTROL, "no-store".into()),
        ],
        Redirect::to(destination.as_deref().and_then(return_path).unwrap_or("/")),
    )
        .into_response();
    if let Some(language) = language {
        set_language_cookie(&mut response, &language);
    }
    if remembered.is_some() || remember::secret(headers).is_some() {
        response.headers_mut().append(
            header::SET_COOKIE,
            HeaderValue::from_str(&remember::header(
                app,
                remembered.as_deref().unwrap_or_default(),
            ))
            .expect("hex remember token"),
        );
    }
    clear_return_cookie(app, headers, &mut response);
    login_csrf::clear(app, headers, &mut response);
    totp_login::clear_cookie(app, headers, &mut response);
    Ok(response)
}

fn session_secret() -> (String, [u8; 32]) {
    let secret = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let digest = Sha256::digest(secret.as_bytes()).into();
    (secret, digest)
}

async fn insert_session(
    db: &mut PgConnection,
    headers: &HeaderMap,
    username: &str,
    digest: &[u8; 32],
    ttl: i32,
) -> WebResult<()> {
    let agent = headers
        .get(header::USER_AGENT)
        .and_then(|value| value.to_str().ok())
        .map(|value| value.chars().take(512).collect::<String>());
    sqlx::query("INSERT INTO browser_sessions (digest,username,expires_at,ip_address,user_agent,last_seen_at)
        VALUES ($1,$2,now()+make_interval(secs => $3),$4,$5,statement_timestamp())")
        .bind(digest.as_slice()).bind(username).bind(f64::from(ttl)).bind(crate::access::peer_address())
        .bind(agent).execute(db).await.map_err(internal)?;
    Ok(())
}

pub async fn logout(State(app): State<App>, headers: HeaderMap) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin logout is required",
        ));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    if let Some(secret) = session_cookie(&headers) {
        sqlx::query("DELETE FROM browser_sessions WHERE digest=$1")
            .bind(Sha256::digest(secret.as_bytes()).as_slice())
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    if let Some(remembered) = remember::secret(&headers) {
        remember::remove(&mut tx, remembered).await?;
    }
    totp_login::clear(&app, &headers, &mut tx).await?;
    tx.commit().await.map_err(internal)?;
    let mut response = (
        [
            (header::SET_COOKIE, cookie(&app, COOKIE, "", "/", 0)),
            (header::CACHE_CONTROL, "no-store".into()),
        ],
        Redirect::to("/users/sign_in"),
    )
        .into_response();
    response.headers_mut().append(
        header::SET_COOKIE,
        HeaderValue::from_str(&remember::header(&app, "")).expect("remember cookie"),
    );
    clear_return_cookie(&app, &headers, &mut response);
    login_csrf::clear(&app, &headers, &mut response);
    totp_login::clear_cookie(&app, &headers, &mut response);
    Ok(response)
}

fn clear_return_cookie(app: &App, headers: &HeaderMap, response: &mut Response) {
    if cookie_values(headers, RETURN_COOKIE).next().is_some() {
        response.headers_mut().append(
            header::SET_COOKIE,
            HeaderValue::from_str(&cookie(app, RETURN_COOKIE, "", "/users", 0))
                .expect("fixed cookie attributes"),
        );
    }
}

#[cfg(test)]
mod tests {
    use super::return_path;

    #[test]
    fn login_returns_to_local_paths_only() {
        let local = "/team/sub/demo/-/blob/main/file?ref_type=heads";
        assert_eq!(return_path(local), Some(local));
        for value in [
            "https://other.test/",
            "//other.test/",
            "/\\other.test/",
            "/a#fragment",
            "/a\r\n/",
        ] {
            assert_eq!(return_path(value), None);
        }
        assert_eq!(return_path(&format!("/{}", "x".repeat(2048))), None);
    }
}
