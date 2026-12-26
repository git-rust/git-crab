use super::{
    cookie, cookie_values, login_csrf, recovery, same_origin, session_secret, signed_in,
    signed_in_redirect, valid_email,
    view::{self, Language},
};
use crate::{
    App,
    access::{WebError, WebResult, internal, peer_address},
};
use axum::{
    Form, Router,
    extract::{Query, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
    routing::get,
};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use sqlx::PgConnection;

const LIMIT: i32 = 10;
const LOCK_SECONDS: f64 = 600.0;
const SIGN_IN: &str = "/users/sign_in";
const UNLOCK: &str = "/users/unlock";
const EXPIRED_FORM: &str = "/users/unlock/new?notice=expired";
const NOTICE: &str = "forge_unlock_notice";
const RESEND_FORM: &[u8] = b"POST /users/unlock\0";

pub(super) async fn locked(conn: &mut PgConnection, user: &str) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT blocked OR coalesce(login_locked_until>statement_timestamp(),false) FROM accounts WHERE username=$1",
    )
    .bind(user)
    .fetch_optional(conn)
    .await
    .map(|state| state.unwrap_or(false))
    .map_err(internal)
}

pub(super) async fn failure(conn: &mut PgConnection, user: &str) -> WebResult<Option<UnlockMail>> {
    // Login and recovery serialize on the account row before modifying authentication state.
    let updated: Option<(i32, Option<String>)> = sqlx::query_as(
        "UPDATE accounts SET login_failed_attempts=CASE WHEN login_locked_until IS NULL
            THEN login_failed_attempts+1 ELSE 1 END,login_locked_until=NULL,login_unlock_digest=NULL
         WHERE username=$1 AND NOT resource_bot
            AND (login_locked_until IS NULL OR login_locked_until <= statement_timestamp())
         RETURNING login_failed_attempts,primary_email",
    )
    .bind(user)
    .fetch_optional(&mut *conn)
    .await
    .map_err(internal)?;
    let Some((_, email)) = updated.filter(|(attempts, _)| *attempts >= LIMIT) else {
        return Ok(None);
    };

    let mail = email
        .filter(|email| valid_email(email))
        .map(UnlockMail::new);
    sqlx::query(
        "UPDATE accounts SET login_locked_until=statement_timestamp()+make_interval(secs=>$2),
            login_unlock_digest=$3 WHERE username=$1",
    )
    .bind(user)
    .bind(LOCK_SECONDS)
    .bind(mail.as_ref().map(|message| message.digest.as_slice()))
    .execute(conn)
    .await
    .map_err(internal)?;
    Ok(mail)
}

pub(super) async fn clear(conn: &mut PgConnection, user: &str) -> WebResult<()> {
    sqlx::query(
        "UPDATE accounts SET login_failed_attempts=0,login_locked_until=NULL,login_unlock_digest=NULL
         WHERE username=$1 AND (login_failed_attempts<>0 OR login_locked_until IS NOT NULL)",
    )
    .bind(user)
    .execute(conn)
    .await
    .map_err(internal)?;
    Ok(())
}

pub(super) async fn observe_session(
    app: &App,
    headers: &HeaderMap,
    secret: &str,
) -> WebResult<bool> {
    let digest = Sha256::digest(secret.as_bytes());
    let remembered = super::remember::secret(headers).map(|token| Sha256::digest(token.as_bytes()));
    // As in CE, presenting a session during a lock signs out that device. Idle sessions
    // can still resume after unlock. Lock the account before changing its credentials.
    sqlx::query_scalar(
        "WITH account AS (
            SELECT a.username FROM browser_sessions s JOIN accounts a USING(username)
            WHERE s.digest=$1 AND s.expires_at>statement_timestamp()
              AND a.login_locked_until>statement_timestamp() FOR SHARE OF a
         ), revoked AS (
            DELETE FROM browser_sessions s USING account a
            WHERE s.digest=$1 AND s.username=a.username RETURNING s.username
         ), forgotten AS (
            DELETE FROM browser_remember_tokens r USING revoked s
            WHERE r.digest=$2 AND r.username=s.username
         ) SELECT EXISTS(SELECT FROM revoked)",
    )
    .bind(digest.as_slice())
    .bind(remembered.as_ref().map(|digest| digest.as_slice()))
    .fetch_one(&app.db)
    .await
    .map_err(internal)
}

pub(super) struct UnlockMail {
    email: String,
    token: String,
    digest: [u8; 32],
}

impl UnlockMail {
    fn new(email: String) -> Self {
        let (token, digest) = session_secret();
        Self {
            email,
            token,
            digest,
        }
    }

    pub(super) fn deliver(self, app: &App) {
        let mut link = app.origin.clone();
        link.set_path(UNLOCK);
        link.set_query(None);
        link.query_pairs_mut()
            .append_pair("unlock_token", &self.token);
        let host = app.origin.host_str().unwrap_or("localhost");
        let message = format!(
            "From: GitCrab <noreply@{host}>\nTo: {}\nSubject: Unlock instructions\nContent-Type: text/plain; charset=utf-8\n\nYour GitCrab account was locked after unsuccessful sign-in attempts. It unlocks automatically after ten minutes. To unlock it now, open:\n\n{link}\n",
            self.email,
        );
        tokio::spawn(async move {
            if recovery::send_mail(&message).await.is_err() {
                eprintln!(
                    "Account unlock mail delivery failed. Verify the configured sendmail transport."
                );
            }
        });
    }
}

pub(super) fn notify_bad_otp(app: &App, user: &str) {
    let app = app.clone();
    let user = user.to_owned();
    let ip = peer_address().unwrap_or_default();
    tokio::spawn(async move {
        let address: Option<String> = match sqlx::query_scalar::<_, Option<String>>(
            "SELECT coalesce(nullif(notification_email,''),primary_email) FROM accounts WHERE username=$1",
        )
        .bind(user)
        .fetch_optional(&app.db)
        .await
        {
            Ok(address) => address.flatten(),
            Err(_) => {
                eprintln!("Could not find the recipient of an incorrect two-factor sign-in notice.");
                return;
            }
        };
        if let Some(email) = address.filter(|email| valid_email(email)) {
            let host = app.origin.host_str().unwrap_or("localhost");
            let now = chrono::Utc::now();
            let message = format!(
                "From: GitCrab <noreply@{host}>\nTo: {email}\nSubject: Attempted sign in to {host} using an incorrect verification code\nContent-Type: text/plain; charset=utf-8\n\nAn incorrect verification code was used to try to sign in to your account from {ip} at {now}. If you did not try to sign in, change your password.\n",
            );
            if recovery::send_mail(&message).await.is_err() {
                eprintln!(
                    "Incorrect two-factor sign-in notice delivery failed. Verify the configured sendmail transport."
                );
            }
        }
    });
}

enum Notice {
    Locked,
    Unlocked,
    Sent,
}

impl Notice {
    fn for_cookie(value: &str) -> Option<Self> {
        match value {
            "locked" => Some(Self::Locked),
            "unlocked" => Some(Self::Unlocked),
            "sent" => Some(Self::Sent),
            _ => None,
        }
    }

    fn cookie(self) -> &'static str {
        match self {
            Self::Locked => "locked",
            Self::Unlocked => "unlocked",
            Self::Sent => "sent",
        }
    }

    fn message(self, lang: Language) -> &'static str {
        match self {
            Self::Locked => lang.text("Your account is locked.", "Ваша учётная запись заблокирована."),
            Self::Unlocked => lang.text(
                "Your account has been unlocked successfully. Please sign in to continue.",
                "Учётная запись разблокирована. Войдите, чтобы продолжить.",
            ),
            Self::Sent => lang.text(
                "If your account exists, you will receive an email with instructions for how to unlock it in a few minutes.",
                "Если учётная запись существует, мы отправим инструкции по разблокировке на вашу почту.",
            ),
        }
    }
}

fn notice_cookie(app: &App, value: &str, ttl: u32) -> HeaderValue {
    HeaderValue::from_str(&cookie(app, NOTICE, value, SIGN_IN, ttl)).expect("fixed notice cookie")
}

fn redirect(app: &App, notice: Notice) -> Response {
    (
        StatusCode::FOUND,
        [
            (header::LOCATION, HeaderValue::from_static(SIGN_IN)),
            (header::CACHE_CONTROL, HeaderValue::from_static("no-store")),
            (header::SET_COOKIE, notice_cookie(app, notice.cookie(), 60)),
        ],
    )
        .into_response()
}

pub(super) fn locked_login_redirect(app: &App) -> Response {
    redirect(app, Notice::Locked)
}

pub(super) fn sign_in_notice(
    app: &App,
    headers: &HeaderMap,
    lang: Language,
    csrf: &login_csrf::Form,
) -> Option<Response> {
    let notice = cookie_values(headers, NOTICE).find_map(Notice::for_cookie)?;
    let mut response = view::login_notice(lang, csrf, notice.message(lang), StatusCode::OK);
    response
        .headers_mut()
        .append(header::SET_COOKIE, notice_cookie(app, "", 0));
    Some(response)
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/users/unlock/new", get(new))
        .route(UNLOCK, get(unlock).post(resend))
}

fn form(lang: Language, csrf: &login_csrf::Form, issue: &str, status: StatusCode) -> Response {
    let title = lang.text(
        "Resend unlock instructions",
        "Получить инструкции по разблокировке",
    );
    let body = include_str!("../../web/login/unlock-form.html")
        .replace("{{title}}", title)
        .replace("{{email}}", lang.text("Email", "Электронная почта"))
        .replace(
            "{{email-rule}}",
            lang.text(
                "Please provide a valid email address.",
                "Укажите действительный адрес электронной почты.",
            ),
        )
        .replace("{{sign-in-link}}", &view::sign_in_link(lang))
        .replace("{{csrf}}", &csrf.token());
    let notice = view::flash(issue, true);
    let mut response = view::response(
        status,
        view::frame(view::Page::Unlock, lang, &body, title, &notice, ""),
    );
    response.headers_mut().insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("no-referrer"),
    );
    csrf.set_cookie(&mut response);
    response
}

#[derive(Deserialize)]
struct ResendPage {
    notice: Option<String>,
}

async fn new(
    State(app): State<App>,
    headers: HeaderMap,
    Query(query): Query<ResendPage>,
) -> WebResult<Response> {
    if signed_in(&app, &headers).await? {
        return Ok(signed_in_redirect());
    }
    let lang = Language::preferred(&headers);
    let (issue, status) = match query.notice.as_deref() {
        Some("expired") => (
            lang.text(
                "This form has expired. Please try again.",
                "Срок действия формы истёк. Попробуйте ещё раз.",
            ),
            StatusCode::UNPROCESSABLE_ENTITY,
        ),
        _ => ("", StatusCode::OK),
    };
    Ok(form(
        lang,
        &login_csrf::Form::for_action(&app, &headers, RESEND_FORM),
        issue,
        status,
    ))
}

#[derive(Deserialize)]
struct Unlock {
    unlock_token: Option<String>,
}

async fn unlock(
    State(app): State<App>,
    headers: HeaderMap,
    Query(input): Query<Unlock>,
) -> WebResult<Response> {
    if signed_in(&app, &headers).await? {
        return Ok(signed_in_redirect());
    }
    if let Some(token) = input
        .unlock_token
        .filter(|token| recovery::valid_token(token))
    {
        let unlocked = sqlx::query(
            "UPDATE accounts SET login_failed_attempts=0,login_locked_until=NULL,login_unlock_digest=NULL
             WHERE login_unlock_digest=$1",
        )
        .bind(Sha256::digest(token.as_bytes()).as_slice())
        .execute(&app.db)
        .await
        .map_err(internal)?
        .rows_affected();
        if unlocked == 1 {
            let mut response = redirect(&app, Notice::Unlocked);
            response.headers_mut().insert(
                header::REFERRER_POLICY,
                HeaderValue::from_static("no-referrer"),
            );
            return Ok(response);
        }
    }
    let lang = Language::preferred(&headers);
    Ok(form(
        lang,
        &login_csrf::Form::for_action(&app, &headers, RESEND_FORM),
        lang.text(
            "Unlock token is invalid.",
            "Ссылка для разблокировки недействительна.",
        ),
        StatusCode::OK,
    ))
}

#[derive(Deserialize)]
struct Resend {
    #[serde(rename = "user[email]", default)]
    email: String,
    #[serde(default)]
    authenticity_token: String,
}

async fn resend(
    State(app): State<App>,
    headers: HeaderMap,
    Form(input): Form<Resend>,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin unlock request is required",
        ));
    }
    if signed_in(&app, &headers).await? {
        return Ok(signed_in_redirect());
    }
    if !login_csrf::Form::for_action(&app, &headers, RESEND_FORM).accepts(&input.authenticity_token)
    {
        return Ok(Redirect::to(EXPIRED_FORM).into_response());
    }
    let email = input.email.trim();
    if valid_email(email) {
        let mut message = UnlockMail::new(email.to_owned());
        let address: Option<String> = sqlx::query_scalar(
            "UPDATE accounts SET login_unlock_digest=$2 WHERE lower(primary_email)=lower($1)
              AND login_locked_until>statement_timestamp() RETURNING primary_email",
        )
        .bind(email)
        .bind(message.digest.as_slice())
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?;
        if let Some(address) = address.filter(|address| valid_email(address)) {
            message.email = address;
            message.deliver(&app);
        }
    }
    Ok(redirect(&app, Notice::Sent))
}
