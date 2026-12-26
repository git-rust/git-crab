//! Passwordless WebAuthn, with single-use, browser-bound ceremony state.
use super::{
    PASSWORD_WORK, cookie_values, issue_session, same_origin,
    view::{self, Language},
};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_token, internal, lock_token, missing},
    web::stock_settings,
};
use argon2::{
    Argon2,
    password_hash::{PasswordVerifier, phc::PasswordHash},
};
use axum::{
    Form,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use serde::Deserialize;
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::Postgres;
use std::{
    collections::HashMap,
    sync::Mutex,
    time::{Duration, Instant},
};
use uuid::Uuid;
use webauthn_rs::prelude::*;

const MANAGE: &str = "/-/profile/two_factor_auth";
const LOGIN: &str = "/users/passkeys/sign_in";
enum Ceremony {
    Register {
        state: PasskeyRegistration,
        actor: String,
        session: [u8; 32],
    },
    Login {
        state: DiscoverableAuthentication,
        /// The page that starts the browser prompt takes these once.
        options: Option<String>,
    },
}
#[derive(Default)]
pub struct Challenges(Mutex<HashMap<[u8; 32], (Instant, Ceremony)>>);
impl Challenges {
    fn insert(&self, ceremony: Ceremony) -> WebResult<String> {
        let secret = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
        let mut map = self.0.lock().map_err(internal)?;
        let now = Instant::now();
        map.retain(|_, (expiry, _)| *expiry > now);
        if map.len() >= 4096 {
            return Err(WebError(StatusCode::TOO_MANY_REQUESTS, "Try again shortly"));
        }
        map.insert(
            Sha256::digest(secret.as_bytes()).into(),
            (now + Duration::from_secs(300), ceremony),
        );
        Ok(secret)
    }
    fn key(headers: &HeaderMap) -> Option<[u8; 32]> {
        cookie_values(headers, "forge_webauthn")
            .next()
            .map(|secret| Sha256::digest(secret.as_bytes()).into())
    }
    fn take_login_options(&self, headers: &HeaderMap) -> WebResult<Option<String>> {
        let Some(key) = Self::key(headers) else {
            return Ok(None);
        };
        let mut map = self.0.lock().map_err(internal)?;
        Ok(match map.get_mut(&key) {
            Some((expires, Ceremony::Login { options, .. })) if *expires > Instant::now() => {
                options.take()
            }
            _ => None,
        })
    }
    fn take(&self, headers: &HeaderMap) -> WebResult<Ceremony> {
        let key = Self::key(headers).ok_or_else(invalid)?;
        self.0
            .lock()
            .map_err(internal)?
            .remove(&key)
            .filter(|(expires, _)| *expires > Instant::now())
            .map(|(_, ceremony)| ceremony)
            .ok_or_else(invalid)
    }
}
fn invalid() -> WebError {
    WebError(
        StatusCode::UNPROCESSABLE_ENTITY,
        "Passkey verification could not be completed. Start again.",
    )
}
fn origin_check(app: &App, h: &HeaderMap) -> WebResult<()> {
    if same_origin(app, h) {
        Ok(())
    } else {
        Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ))
    }
}
fn relying_party(app: &App) -> Option<Webauthn> {
    let host = app.origin.domain()?;
    if app.origin.scheme() != "https" && host != "localhost" {
        return None;
    }
    WebauthnBuilder::new(host, &app.origin)
        .ok()?
        .rp_name("GitCrab")
        .build()
        .ok()
}
// CE's authentication/webauthn/util.js uses atob on the challenge and credential IDs.
// The Rust WebAuthn library serializes those binary fields as unpadded base64url.
fn browser_options(options: impl serde::Serialize) -> WebResult<serde_json::Value> {
    fn encode(value: &mut serde_json::Value) -> WebResult<()> {
        let bytes = URL_SAFE_NO_PAD
            .decode(value.as_str().ok_or_else(invalid)?)
            .map_err(internal)?;
        *value = json!(STANDARD.encode(bytes));
        Ok(())
    }
    let mut options = serde_json::to_value(options).map_err(internal)?;
    encode(&mut options["challenge"])?;
    if let Some(user) = options.get_mut("user") {
        encode(&mut user["id"])?;
    }
    for key in ["excludeCredentials", "allowCredentials"] {
        if let Some(ids) = options
            .get_mut(key)
            .and_then(serde_json::Value::as_array_mut)
        {
            for credential in ids {
                encode(&mut credential["id"])?;
            }
        }
    }
    Ok(options)
}

// CE converts ArrayBuffers with btoa. Only normalize the encoding of binary
// fields. webauthn-rs parses and verifies the unchanged credential bytes.
fn credential<T: serde::de::DeserializeOwned>(input: &str) -> WebResult<T> {
    let mut data: serde_json::Value =
        crate::v4::input::json_object(input.as_bytes()).ok_or_else(invalid)?;
    if !data
        .get("response")
        .is_some_and(serde_json::Value::is_object)
    {
        return Err(invalid());
    }
    for path in [
        "/rawId",
        "/response/clientDataJSON",
        "/response/attestationObject",
        "/response/authenticatorData",
        "/response/signature",
        "/response/userHandle",
    ] {
        if let Some(serde_json::Value::String(value)) = data.pointer_mut(path)
            && let Ok(bytes) = STANDARD.decode(value.as_bytes())
        {
            *value = URL_SAFE_NO_PAD.encode(bytes);
        }
    }
    T::deserialize(data).map_err(|_| invalid())
}

fn challenge_cookie(app: &App, mut response: Response, secret: &str) -> Response {
    let secure = if app.origin.scheme() == "https" {
        "; Secure"
    } else {
        ""
    };
    response.headers_mut().append(
        header::SET_COOKIE,
        format!("forge_webauthn={secret}; Path=/; HttpOnly; SameSite=Strict; Max-Age=300{secure}")
            .parse()
            .expect("hex challenge cookie"),
    );
    response
}
fn unavailable(app: &App, h: &HeaderMap) -> Response {
    view::login_notice(
        Language::preferred(h),
        &super::login_csrf::Form::new(app, h),
        "Use the configured HTTPS domain or localhost to use passkeys.",
        StatusCode::OK,
    )
}
#[derive(Deserialize)]
pub struct LoginPage {
    remember_me: Option<String>,
}
/// Shows the challenge that a sign-in POST created, once. Any later load, such as a
/// language change, offers to try again and leaves starting the ceremony to the user.
pub async fn login_page(
    State(app): State<App>,
    h: HeaderMap,
    Query(query): Query<LoginPage>,
) -> WebResult<Response> {
    let Some(remember) = query.remember_me else {
        return Ok(Redirect::to("/users/sign_in").into_response());
    };
    let flag = u8::from(remember == "1").to_string();
    let lang = Language::preferred(&h);
    let title = lang.text("Sign in with passkey", "Вход с ключом доступа");
    let (body, notice, head) = match app.passkeys.take_login_options(&h)? {
        Some(options) => (
            format!(
                r#"<div id="js-passkey-authentication" data-path="{LOGIN}" data-remember-me="{flag}"></div>"#
            ),
            String::new(),
            format!(
                r#"<meta name="webauthn-options" content="{}">"#,
                view::escape(&options)
            ),
        ),
        None => (
            include_str!("../../web/login/passkey-retry.html")
                .replace("{{title}}", title)
                .replace("{{remember}}", &flag)
                .replace("{{try-again}}", lang.text("Try again", "Попробовать снова"))
                .replace(
                    "{{back}}",
                    lang.text("Back to sign-in", "Вернуться ко входу"),
                ),
            view::flash(
                lang.text(
                    "Passkey sign-in was not completed.",
                    "Вход с ключом доступа не завершён.",
                ),
                true,
            ),
            String::new(),
        ),
    };
    Ok(view::response(
        StatusCode::OK,
        view::frame(view::Page::Passkey, lang, &body, title, &notice, &head),
    ))
}
#[derive(Default, Deserialize)]
pub struct Assertion {
    #[serde(default)]
    device_response: String,
    #[serde(default)]
    remember_me: String,
}
pub async fn authenticate(
    State(app): State<App>,
    h: HeaderMap,
    Form(form): Form<Assertion>,
) -> WebResult<Response> {
    origin_check(&app, &h)?;
    let Some(rp) = relying_party(&app) else {
        return Ok(unavailable(&app, &h));
    };
    let remember = form.remember_me == "1";
    if form.device_response.is_empty() {
        let (options, state) = rp.start_discoverable_authentication().map_err(internal)?;
        let options = browser_options(options.public_key)?.to_string();
        let secret = app.passkeys.insert(Ceremony::Login {
            state,
            options: Some(options),
        })?;
        let page = format!("{LOGIN}?remember_me={}", u8::from(remember));
        return Ok(challenge_cookie(
            &app,
            Redirect::to(&page).into_response(),
            &secret,
        ));
    }
    let Ceremony::Login { state, .. } = app.passkeys.take(&h)? else {
        return Err(invalid());
    };
    let credential: PublicKeyCredential = credential(&form.device_response)?;
    let (handle, id) = rp
        .identify_discoverable_authentication(&credential)
        .map_err(|_| invalid())?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let user: String = sqlx::query_scalar(
        "SELECT username FROM accounts WHERE webauthn_handle=$1 FOR NO KEY UPDATE",
    )
    .bind(handle)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(invalid)?;
    let (stored,count):(sqlx::types::Json<Passkey>,i64)=sqlx::query_as("SELECT passkey,sign_count FROM account_passkeys WHERE username=$1 AND credential_id=$2 FOR UPDATE").bind(&user).bind(id).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(invalid)?;
    let mut stored = stored.0;
    let result = rp
        .finish_discoverable_authentication_v2(&credential, state, &stored)
        .map_err(|_| invalid())?;
    let new_count = i64::from(result.counter());
    if !result.user_verified() || ((new_count != 0 || count != 0) && new_count <= count) {
        return Err(invalid());
    }
    if super::account_lock::locked(&mut tx, &user).await? {
        return Ok(super::account_lock::locked_login_redirect(&app));
    }
    stored.update_credential(&result);
    sqlx::query("UPDATE account_passkeys SET passkey=$3,sign_count=$4,last_used_at=clock_timestamp() WHERE username=$1 AND credential_id=$2").bind(&user).bind(id).bind(sqlx::types::Json(stored)).bind(new_count).execute(&mut *tx).await.map_err(internal)?;
    super::account_lock::clear(&mut tx, &user).await?;
    issue_session(&app, &h, &user, remember, tx).await
}

pub async fn manage(State(app): State<App>, h: HeaderMap) -> WebResult<Response> {
    let (user, _) = authenticated_token(&app.db, &h).await?;
    let passkeys = management_content(&app, &user).await?;
    stock_settings::render(
        &app,
        &h,
        &user,
        stock_settings::TWO_FACTOR_AUTH,
        stock_settings::Body {
            assets: super::two_factor_settings::ASSETS,
            ..stock_settings::Body::html(&passkeys)
        },
    )
    .await
}

pub(super) async fn management_content(app: &App, user: &str) -> WebResult<String> {
    let rows:Vec<(i64,String,String,Option<String>)>=sqlx::query_as("SELECT id,name,created_at::date::text,last_used_at::date::text FROM account_passkeys WHERE username=$1 ORDER BY id").bind(user).fetch_all(&app.db).await.map_err(internal)?;
    let mut content = String::new();
    let count = rows.len();
    let (modal, button) = if count > 1 {
        ("Delete passkey", "Delete passkey")
    } else {
        (
            "Delete passkey and disable passkey sign-in?",
            "Disable passkey sign-in",
        )
    };
    if rows.is_empty() {
        content.push_str(r#"<tr><td colspan="4">No passkeys added.</td></tr>"#);
    }
    for (id, name, created, last) in rows {
        content.push_str(&format!(r#"<tr>
<td data-label="Name">{}</td><td data-label="Added on">{created}</td>
<td data-label="Last used">{}</td><td data-label="Actions" class="!gl-py-3">
<div class="js-two-factor-action-confirm" data-path="/-/profile/passkeys/{id}"
data-modal-title="{modal}" data-button-text="{button}" data-icon="remove"
data-password-required="true" data-messages='["Are you sure you want to delete this passkey?","Enter your password to continue."]'></div></td></tr>"#,view::escape(&name),last.unwrap_or_default()));
    }
    Ok(format!(
        include_str!("../../web/settings/passkeys.html"),
        rows = content,
        count = count,
        status = if count > 0 { "Active" } else { "Inactive" },
        sprite = stock_settings::SPRITE
    ))
}

pub async fn enroll(State(app): State<App>, h: HeaderMap) -> WebResult<Response> {
    let (actor, session) = authenticated_token(&app.db, &h).await?;
    let Some(rp) = relying_party(&app) else {
        return Ok(unavailable(&app, &h));
    };
    let (handle, name): (Uuid, String) = sqlx::query_as(
        "SELECT webauthn_handle,coalesce(display_name,username) FROM accounts WHERE username=$1",
    )
    .bind(&actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    let ids: Vec<Vec<u8>> =
        sqlx::query_scalar("SELECT credential_id FROM account_passkeys WHERE username=$1")
            .bind(&actor)
            .fetch_all(&app.db)
            .await
            .map_err(internal)?;
    let (options, state) = rp
        .start_passkey_registration(handle, &actor, &name, Some(ids))
        .map_err(internal)?;
    let mut options = browser_options(options.public_key)?;
    options["authenticatorSelection"]["residentKey"] = json!("required");
    options["authenticatorSelection"]["requireResidentKey"] = json!(true);
    let html = include_str!("../../web/settings/new_passkey.html");
    let page = stock_settings::render(
        &app,
        &h,
        &actor,
        stock_settings::PASSKEY,
        stock_settings::Body {
            webauthn: Some(options),
            assets: super::two_factor_settings::ASSETS,
            breadcrumb: Some(("Add passkey", "/-/profile/passkeys/new")),
            ..stock_settings::Body::html(html)
        },
    )
    .await?;
    let secret = app.passkeys.insert(Ceremony::Register {
        state,
        actor,
        session,
    })?;
    Ok(challenge_cookie(&app, page, &secret))
}

#[derive(Deserialize)]
pub struct Enrollment {
    #[serde(rename = "device_registration[device_response]")]
    response: String,
    #[serde(rename = "device_registration[name]")]
    name: String,
    current_password: String,
}
async fn verified_password(app: &App, user: &str, password: String) -> WebResult<String> {
    if password.len() > 1024 {
        return Err(invalid());
    }
    let full_hash: Option<String> =
        sqlx::query_scalar("SELECT password_hash FROM accounts WHERE username=$1")
            .bind(user)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
    let hash = full_hash.ok_or_else(invalid)?;
    let permit = PASSWORD_WORK
        .try_acquire()
        .map_err(|_| WebError(StatusCode::TOO_MANY_REQUESTS, "Please retry shortly"))?;
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        PasswordHash::new(&hash)
            .ok()
            .and_then(|h| {
                Argon2::default()
                    .verify_password(password.as_bytes(), &h)
                    .ok()
            })
            .map(|()| hash)
            .ok_or(WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "You must provide a valid current password.",
            ))
    })
    .await
    .map_err(internal)?
}
async fn lock_credential_owner(
    app: &App,
    user: &str,
    password: String,
    digest: &[u8; 32],
) -> WebResult<sqlx::Transaction<'static, Postgres>> {
    let hash = verified_password(app, user, password).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let active =
        sqlx::query("SELECT FROM accounts WHERE username=$1 AND password_hash=$2 FOR UPDATE")
            .bind(user)
            .bind(hash)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?;
    if active.is_none() {
        return Err(invalid());
    }
    // Recheck the authorizing credential before writing the passkey or sessions.
    lock_token(&mut tx, user, digest).await?;
    Ok(tx)
}
pub async fn create(
    State(app): State<App>,
    h: HeaderMap,
    Form(form): Form<Enrollment>,
) -> WebResult<Response> {
    origin_check(&app, &h)?;
    let (user, digest) = authenticated_token(&app.db, &h).await?;
    let Ceremony::Register {
        state,
        actor,
        session,
    } = app.passkeys.take(&h)?
    else {
        return Err(invalid());
    };
    if actor != user || digest != session {
        return Err(invalid());
    }
    let name = form.name.trim();
    if name.is_empty() || name.chars().count() > 255 || name.chars().any(char::is_control) {
        return Err(invalid());
    }
    let rp = relying_party(&app).ok_or_else(invalid)?;
    let credential: RegisterPublicKeyCredential = credential(&form.response)?;
    let key = rp
        .finish_passkey_registration(&credential, &state)
        .map_err(|_| invalid())?;
    let mut tx = lock_credential_owner(&app, &user, form.current_password, &digest).await?;
    let rows=sqlx::query("INSERT INTO account_passkeys(username,credential_id,passkey,name) VALUES ($1,$2,$3,$4) ON CONFLICT(credential_id) DO NOTHING")
        .bind(user).bind(key.cred_id().as_slice()).bind(sqlx::types::Json(&key)).bind(name).execute(&mut *tx).await.map_err(internal)?.rows_affected();
    if rows != 1 {
        return Err(invalid());
    }
    tx.commit().await.map_err(internal)?;
    Ok(Redirect::to(MANAGE).into_response())
}
#[derive(Deserialize)]
pub struct Remove {
    current_password: String,
}
pub async fn delete(
    State(app): State<App>,
    Path(id): Path<i64>,
    h: HeaderMap,
    Form(form): Form<Remove>,
) -> WebResult<Response> {
    origin_check(&app, &h)?;
    let (user, digest) = authenticated_token(&app.db, &h).await?;
    let mut tx = lock_credential_owner(&app, &user, form.current_password, &digest).await?;
    let rows = sqlx::query("DELETE FROM account_passkeys WHERE username=$1 AND id=$2")
        .bind(&user)
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?
        .rows_affected();
    if rows != 1 {
        return Err(missing());
    }
    sqlx::query("DELETE FROM browser_sessions WHERE username=$1 AND digest<>$2")
        .bind(&user)
        .bind(digest.as_slice())
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    super::remember::revoke_all(&mut tx, &user)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Redirect::to(MANAGE).into_response())
}
