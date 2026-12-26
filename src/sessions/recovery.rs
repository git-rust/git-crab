//! Recovery uses a single active digest per account. Email leaves via the local
//! sendmail-compatible transport. The bearer token never enters the database.
use super::{
    PASSWORD_WORK, cookie, credential_cookie, same_origin,
    view::{self, Language},
};
use crate::{
    App,
    access::{WebError, WebResult, internal},
};
use argon2::{Argon2, password_hash::PasswordHasher};
use axum::{
    Form,
    extract::{Query, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{process::Stdio, time::Duration};
use tokio::{io::AsyncWriteExt, process::Command};
use uuid::Uuid;

const PATH: &str = "/users/password";
const EDIT: &str = "/users/password/edit";
const SENT: &str = "/users/password/new?notice=sent";
const RETRY_COOKIE: &str = "forge_password_reset";
const RETRY_SECONDS: u32 = 600;

#[derive(Deserialize, Default)]
pub struct Request {
    #[serde(rename = "user[email]", default)]
    email: String,
    #[serde(rename = "user[reset_password_token]", default)]
    token: String,
    #[serde(rename = "user[password]", default)]
    password: String,
    #[serde(rename = "user[password_confirmation]", default)]
    confirmation: String,
    #[serde(default, rename = "_method")]
    method: String,
}

fn request_form(lang: Language, message: &str, status: StatusCode) -> Response {
    let title = lang.text("Reset password", "Сбросить пароль");
    let body = include_str!("../../web/login/request-password.html")
        .replace("{{email}}", lang.text("Email", "Электронная почта"))
        .replace(
            "{{email-rule}}",
            lang.text(
                "Please provide a valid email address.",
                "Укажите действительный адрес электронной почты.",
            ),
        )
        .replace(
            "{{description}}",
            lang.text(
                "Requires the primary email address of your GitCrab account.",
                "Укажите основной адрес электронной почты GitCrab.",
            ),
        )
        .replace("{{title}}", title)
        .replace("{{sign-in-link}}", &view::sign_in_link(lang));
    let notice = view::flash(message, !status.is_success());
    view::response(
        status,
        view::frame(view::Page::RequestPassword, lang, &body, title, &notice, ""),
    )
}

#[derive(Deserialize)]
pub struct RequestQuery {
    notice: Option<String>,
}

pub async fn new(headers: HeaderMap, Query(query): Query<RequestQuery>) -> Response {
    let lang = Language::preferred(&headers);
    let message = match query.notice.as_deref() {
        Some("sent") => lang.text(
            "If your email address exists in our database, you will receive a password recovery link in a few minutes.",
            "Если адрес зарегистрирован, вы получите ссылку для восстановления пароля.",
        ),
        _ => "",
    };
    request_form(lang, message, StatusCode::OK)
}

#[derive(Deserialize)]
pub struct TokenQuery {
    reset_password_token: Option<String>,
}

pub(super) fn valid_token(token: &str) -> bool {
    token.len() == 64 && token.bytes().all(|b| b.is_ascii_hexdigit())
}
fn edit_form(lang: Language, token: &str, message: &str, status: StatusCode) -> Response {
    let title = lang.text("Change your password", "Изменить пароль");
    let notice = view::flash(message, true);
    let body = include_str!("../../web/login/reset-password.html")
        .replace(
            "{{new-password}}",
            lang.text("New password", "Новый пароль"),
        )
        .replace(
            "{{confirmation}}",
            lang.text("Confirm new password", "Подтвердите новый пароль"),
        )
        .replace(
            "{{required}}",
            lang.text("This field is required.", "Обязательное поле."),
        )
        .replace("{{token}}", &view::escape(token))
        .replace("{{title}}", title)
        .replace("{{sign-in-link}}", &view::sign_in_link(lang));
    let mut response = view::response(
        status,
        view::frame(view::Page::ResetPassword, lang, &body, title, &notice, ""),
    );
    response
        .headers_mut()
        .insert(header::REFERRER_POLICY, "strict-origin".parse().unwrap());
    response
}
fn expired(lang: Language) -> Response {
    request_form(
        lang,
        lang.text(
            "Reset password token is invalid or has expired.",
            "Ссылка недействительна или срок её действия истёк.",
        ),
        StatusCode::UNPROCESSABLE_ENTITY,
    )
}
pub async fn edit(headers: HeaderMap, Query(q): Query<TokenQuery>) -> Response {
    let lang = Language::preferred(&headers);
    match q.reset_password_token.as_deref().filter(|v| valid_token(v)) {
        Some(token) => edit_form(lang, token, "", StatusCode::OK),
        None => match credential_cookie(&headers, RETRY_COOKIE) {
            Some(token) => edit_form(
                lang,
                token,
                lang.text(
                    "Enter matching passwords between 12 and 1024 bytes.",
                    "Введите одинаковые пароли длиной от 12 до 1024 байт.",
                ),
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
            None => expired(lang),
        },
    }
}

/// Every submission ends in a GET, so reloading the page never repeats it. The browser keeps
/// the token of a rejected password in a cookie, outside the address and the referrer.
fn redirect(app: &App, location: &'static str, retry: Option<&str>) -> Response {
    let ttl = if retry.is_some() { RETRY_SECONDS } else { 0 };
    let mut saved = HeaderValue::from_str(&cookie(
        app,
        RETRY_COOKIE,
        retry.unwrap_or_default(),
        PATH,
        ttl,
    ))
    .expect("hex password reset cookie");
    saved.set_sensitive(true);
    (
        StatusCode::SEE_OTHER,
        [
            (header::LOCATION, HeaderValue::from_static(location)),
            (header::CACHE_CONTROL, HeaderValue::from_static("no-store")),
            (header::SET_COOKIE, saved),
        ],
    )
        .into_response()
}

async fn deliver(app: &App, email: &str, token: &str) -> anyhow::Result<()> {
    let mut link = app.origin.join("users/password/edit")?;
    link.query_pairs_mut()
        .append_pair("reset_password_token", token);
    let host = app.origin.host_str().unwrap_or("localhost");
    let mail = format!(
        "From: GitCrab <noreply@{host}>\nTo: {email}\nSubject: Reset password instructions\nContent-Type: text/plain; charset=utf-8\n\nA password reset was requested for your account.\n\n{link}\n\nIf you did not request it, you can ignore this email.\n"
    );
    send_mail(&mail).await
}

pub(crate) async fn send_mail(mail: &str) -> anyhow::Result<()> {
    anyhow::ensure!(
        matches!(mail_attempt(mail).await, MailResult::Accepted),
        "mail handoff failed"
    );
    Ok(())
}

pub(crate) enum MailResult {
    Accepted,
    Rejected,
    Uncertain,
}

// A sendmail exit code is a definitive local acknowledgement. A hung or
// interrupted child may already have handed off the complete message.
pub(crate) async fn mail_attempt(mail: &str) -> MailResult {
    let program = std::env::var_os("FORGE_SENDMAIL").unwrap_or_else(|| "/usr/sbin/sendmail".into());
    let Ok(mut child) = Command::new(program)
        .args(["-i", "-t"])
        .kill_on_drop(true)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    else {
        return MailResult::Rejected;
    };
    let mut stdin = child.stdin.take().expect("piped stdin");
    let result = tokio::time::timeout(Duration::from_secs(15), async {
        let written = stdin.write_all(mail.as_bytes()).await;
        drop(stdin);
        match child.wait().await {
            Ok(status) if status.success() && written.is_ok() => MailResult::Accepted,
            Ok(status) if status.code().is_some_and(|code| code != 0) => MailResult::Rejected,
            _ => MailResult::Uncertain,
        }
    })
    .await;
    result.unwrap_or(MailResult::Uncertain)
}

pub(crate) async fn request_reset(app: &App, email: &str) -> WebResult<()> {
    if email.is_empty()
        || email.len() > 254
        || email
            .chars()
            .any(|c| c.is_control() || c.is_whitespace() || matches!(c, ',' | ';' | '<' | '>'))
    {
        return Ok(());
    }
    let token = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let digest = Sha256::digest(token.as_bytes());
    let address: Option<String> = sqlx::query_scalar("WITH recipient AS (
        SELECT username,primary_email FROM accounts WHERE lower(primary_email)=lower($1) AND password_hash IS NOT NULL FOR SHARE
    ), issued AS (INSERT INTO account_password_resets(username,token_digest)
        SELECT username,$2 FROM recipient ON CONFLICT(username) DO UPDATE SET token_digest=EXCLUDED.token_digest,requested_at=clock_timestamp()
        WHERE account_password_resets.requested_at <= clock_timestamp()-interval '1 minute' RETURNING username)
        SELECT primary_email FROM recipient JOIN issued USING(username)")
        .bind(email).bind(digest.as_slice()).fetch_optional(&app.db).await.map_err(internal)?;
    if let Some(address) = address {
        let app = app.clone();
        tokio::spawn(async move {
            if deliver(&app, &address, &token).await.is_err() {
                // Permit an immediate retry after a failed local delivery. Never print the address or token.
                eprintln!(
                    "Password recovery mail delivery failed; verify the configured sendmail transport."
                );
                let _ = sqlx::query("DELETE FROM account_password_resets WHERE token_digest=$1")
                    .bind(digest.as_slice())
                    .execute(&app.db)
                    .await;
            }
        });
    }
    Ok(())
}

pub async fn submit(
    State(app): State<App>,
    headers: HeaderMap,
    Form(input): Form<Request>,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    if input.token.is_empty() && !input.method.eq_ignore_ascii_case("put") {
        request_reset(&app, input.email.trim()).await?;
        return Ok(redirect(&app, SENT, None));
    }
    if !valid_token(&input.token) {
        return Ok(redirect(&app, EDIT, None));
    }
    let digest = Sha256::digest(input.token.as_bytes());
    let account:Option<String>=sqlx::query_scalar("SELECT username FROM account_password_resets WHERE token_digest=$1 AND requested_at>clock_timestamp()-interval '2 days'")
        .bind(digest.as_slice()).fetch_optional(&app.db).await.map_err(internal)?;
    let Some(username) = account else {
        return Ok(redirect(&app, EDIT, None));
    };
    if !(12..=1024).contains(&input.password.len())
        || input.password.chars().count()
            < super::registration::minimum_password_length(&app.db).await?
        || input.password.contains(['\n', '\r', '\0'])
        || input.password != input.confirmation
    {
        return Ok(redirect(&app, EDIT, Some(&input.token)));
    }
    let permit = PASSWORD_WORK
        .try_acquire()
        .map_err(|_| WebError(StatusCode::TOO_MANY_REQUESTS, "Please retry shortly"))?;
    let hash = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        Argon2::default()
            .hash_password(input.password.as_bytes())
            .map(|h| h.to_string())
            .map_err(|_| anyhow::anyhow!("could not hash password"))
    })
    .await
    .map_err(internal)?
    .map_err(internal)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR UPDATE")
        .bind(&username)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let used=sqlx::query("DELETE FROM account_password_resets WHERE username=$1 AND token_digest=$2 AND requested_at>clock_timestamp()-interval '2 days'")
        .bind(&username).bind(digest.as_slice()).execute(&mut *tx).await.map_err(internal)?.rows_affected();
    if used != 1 {
        return Ok(redirect(&app, EDIT, None));
    }
    sqlx::query("UPDATE accounts SET password_hash=$2,pending_primary_email=NULL,primary_email_confirmation=NULL,primary_email_confirmation_expires_at=NULL WHERE username=$1")
        .bind(&username)
        .bind(hash)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    super::account_lock::clear(&mut tx, &username).await?;
    sqlx::query("DELETE FROM browser_sessions WHERE username=$1")
        .bind(&username)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    super::remember::revoke_all(&mut tx, &username)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(redirect(&app, "/users/sign_in", None))
}
