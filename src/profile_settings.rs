mod appearance;
mod notifications;
mod preferences;
mod primary_email;
mod stock;

pub(crate) use appearance::Appearance;

use crate::{
    App,
    access::{WebError, WebResult, authenticated_token, identify, internal, lock_token, missing},
    import_accounts::Profile,
    sessions::{
        authenticate_browser, browser_session_digest, has_browser_authorization,
        lock_browser_account, redirect_to_login, same_origin,
    },
    v4::user_status::{Changes, StatusChange},
    web::{accepts_html, escape},
};
use axum::{
    Form, Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, FromRequest, Multipart, OriginalUri, Path, Request, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{delete, get},
};
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection, types::Json as SqlJson};
use std::collections::HashMap;

const PATH: &str = "/-/user_settings/profile";
const AVATAR: &str = "/-/profile/avatar";
const NOTIFICATIONS: &str = "/-/profile/notifications";
const SAVED: &str = "Profile was successfully updated";

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route(
            PATH,
            get(show)
                .put(update)
                .post(update)
                .layer(DefaultBodyLimit::max(256 * 1024)),
        )
        .route(
            preferences::PATH,
            get(show)
                .put(preferences::update)
                .post(preferences::update)
                .layer(DefaultBodyLimit::max(4096)),
        )
        .route(
            NOTIFICATIONS,
            get(show)
                .put(update_notifications)
                .post(update_notifications),
        )
        .route(
            notifications::ADDRESS_SCRIPT,
            get(notifications::address_script),
        )
        .route(
            "/-/profile/notifications/groups/{*group}",
            axum::routing::put(update_group_notifications).post(update_group_notifications),
        )
        .route(
            "/-/profile/groups/{*group}",
            axum::routing::put(update_group_notifications)
                .patch(update_group_notifications)
                .post(update_group_notifications),
        )
        .route(
            primary_email::CONFIRM,
            get(primary_email::confirm).head(|| async { StatusCode::METHOD_NOT_ALLOWED }),
        )
        .route(AVATAR, delete(remove_avatar).post(remove_avatar))
}

#[derive(FromRow)]
struct Account {
    api_id: i64,
    name: String,
    verified_emails: Vec<String>,
    public_email: Option<String>,
    primary_email: Option<String>,
    pending_primary_email: Option<String>,
    commit_email: Option<String>,
    notification_email: Option<String>,
    notified_of_own_activity: bool,
    profile_details: Option<SqlJson<Profile>>,
    has_avatar: bool,
}

async fn load(app: &App, actor: &str) -> WebResult<Account> {
    sqlx::query_as(
        "SELECT api_id, coalesce(display_name,username) AS name, public_email, primary_email,
                CASE WHEN primary_email_confirmation_expires_at>statement_timestamp() THEN pending_primary_email END AS pending_primary_email,
                CASE WHEN use_primary_commit_email THEN coalesce(selected_commit_email,primary_email) END AS commit_email,
                notification_email,notified_of_own_activity,
                array_remove(ARRAY[primary_email],NULL) || ARRAY(
                    SELECT email FROM account_secondary_emails WHERE username=$1 AND confirmed_at IS NOT NULL ORDER BY id
                ) AS verified_emails,
                profile_details, EXISTS(SELECT FROM account_avatars WHERE username=$1) AS has_avatar
         FROM accounts WHERE username=$1",
    )
    .bind(actor)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn show(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    method: Method,
) -> WebResult<Response> {
    let actor = match identify(&app.db, &headers).await {
        Ok(actor) => actor,
        Err(WebError(StatusCode::UNAUTHORIZED, _)) if accepts_html(&headers) => {
            return Ok(redirect_to_login(&app, &uri));
        }
        Err(error) => return Err(error),
    };
    if uri.path() == preferences::PATH {
        return preferences::show(&app, &headers, &actor).await;
    }
    if uri.path() == NOTIFICATIONS {
        let account = load(&app, &actor).await?;
        let browser = has_browser_authorization(&headers);
        let page = uri
            .query()
            .and_then(|query| {
                url::form_urlencoded::parse(query.as_bytes())
                    .find(|(key, _)| key == "page")
                    .and_then(|(_, value)| value.parse::<u32>().ok())
            })
            .unwrap_or(1)
            .max(1);
        let notice = if browser && method == Method::GET {
            take_flash(&app, &headers, &actor, NOTIFICATIONS)
                .await?
                .map_or_else(String::new, |(error, text)| stock::flash(error, &text))
        } else {
            String::new()
        };
        return notifications::render(
            &app,
            &headers,
            &actor,
            browser.then_some(&account),
            page,
            &notice,
        )
        .await;
    }
    let notice = if method == Method::GET {
        take_flash(&app, &headers, &actor, PATH).await?
    } else {
        None
    };
    let notice = notice.as_ref().map(|(error, text)| (*error, text.as_str()));
    page(&app, &headers, &actor, notice).await
}

struct Avatar {
    content_type: &'static str,
    content: Bytes,
}

impl Avatar {
    fn parse(content: Bytes) -> Result<Self, String> {
        if content.len() > 200 * 1024 {
            return Err("The maximum avatar file size allowed is 200 KiB.".into());
        }
        let content_type = match content.as_ref() {
            [137, 80, 78, 71, 13, 10, 26, 10, ..] => "image/png",
            [255, 216, 255, ..] => "image/jpeg",
            [b'G', b'I', b'F', b'8', b'7' | b'9', b'a', ..] => "image/gif",
            [b'B', b'M', ..] => "image/bmp",
            [b'I', b'I', 42, 0, ..] | [b'M', b'M', 0, 42, ..] => "image/tiff",
            [0, 0, 1, 0, ..] => "image/vnd.microsoft.icon",
            [
                b'R',
                b'I',
                b'F',
                b'F',
                _,
                _,
                _,
                _,
                b'W',
                b'E',
                b'B',
                b'P',
                ..,
            ] => "image/webp",
            _ => return Err("Avatar file format is not supported.".into()),
        };
        Ok(Self {
            content_type,
            content,
        })
    }
}

struct ProfileUpdate {
    name: Option<String>,
    profile: Profile,
    public_email: Option<String>,
    status: Option<StatusChange>,
    avatar: Option<Avatar>,
    commit_email: Option<String>,
}

fn parse(fields: &mut HashMap<String, String>) -> Result<ProfileUpdate, String> {
    let mut field = |name| fields.remove(name);
    let name = field("user[name]").map(|value| value.trim().to_owned());
    if let Some(name) = name.as_deref() {
        if name.is_empty() {
            return Err("Name can't be blank".into());
        }
        if name.chars().count() > 255 {
            return Err("Name is too long (maximum is 255 characters)".into());
        }
        if name.chars().any(char::is_control) {
            return Err("Name contains an invalid character".into());
        }
    }
    let mut checkbox = |name| match field(name).as_deref() {
        None => Ok(None),
        Some("0" | "false") => Ok(Some(false)),
        Some("1" | "true") => Ok(Some(true)),
        Some(_) => Err("Invalid profile preference".to_owned()),
    };
    let private_profile = checkbox("user[private_profile]")?;
    let include_private_contributions = checkbox("user[include_private_contributions]")?;
    let achievements_enabled = checkbox("user[achievements_enabled]")?;
    let timezone = field("user[timezone]");
    if timezone
        .as_deref()
        .is_some_and(|zone| !zone.is_empty() && zone.parse::<chrono_tz::Tz>().is_err())
    {
        return Err("Time zone is invalid".into());
    }
    let profile = Profile {
        bio: field("user[bio]"),
        location: field("user[location]"),
        website_url: field("user[website_url]"),
        organization: field("user[company]"),
        job_title: field("user[job_title]"),
        pronouns: field("user[pronouns]"),
        pronunciation: field("user[pronunciation]"),
        linkedin: field("user[linkedin]"),
        twitter: field("user[twitter]"),
        discord: field("user[discord]"),
        bluesky: field("user[bluesky]"),
        mastodon: field("user[mastodon]"),
        github: field("user[github]"),
        orcid: field("user[orcid]"),
        private_profile,
        timezone,
        include_private_contributions,
        achievements_enabled,
        ..Profile::default()
    };
    if let Some(error) = profile.validation_error() {
        return Err(error);
    }
    let public_email = field("user[public_email]");
    let commit_email = field("user[commit_email]");
    let status = parse_status(fields)?;
    Ok(ProfileUpdate {
        name,
        profile,
        public_email,
        commit_email,
        status,
        avatar: None,
    })
}

fn parse_status(fields: &mut HashMap<String, String>) -> Result<Option<StatusChange>, String> {
    let mut field = |key| {
        fields
            .remove(key)
            .map(|value| (!value.is_empty()).then_some(value))
    };
    Changes {
        emoji: field("user[status][emoji]"),
        message: field("user[status][message]"),
        availability: field("user[status][availability]"),
        clear_status_after: field("user[status][clear_status_after]"),
    }
    .validate(true)
    .map_err(|error| {
        error["error"]
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| {
                let messages = ["emoji", "message"].into_iter().filter_map(|field| {
                    error["message"][field][0]
                        .as_str()
                        .map(|message| format!("Status {field} {message}"))
                });
                messages.collect::<Vec<_>>().join(", ")
            })
    })
}

async fn form_fields(
    app: &App,
    request: Request,
) -> WebResult<(HashMap<String, String>, Option<Bytes>)> {
    let multipart = request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| {
            value.split(';').next().is_some_and(|media_type| {
                media_type
                    .trim()
                    .eq_ignore_ascii_case("multipart/form-data")
            })
        });
    let invalid = |_| WebError(StatusCode::BAD_REQUEST, "Invalid profile form");
    if !multipart {
        let Form(fields) = Form::<Vec<(String, String)>>::from_request(request, app)
            .await
            .map_err(|error| WebError(error.status(), "Invalid profile form"))?;
        return Ok((fields.into_iter().collect(), None));
    }

    let mut form = Multipart::from_request(request, app)
        .await
        .map_err(|error| WebError(error.status(), "Invalid profile form"))?;
    let mut fields = HashMap::new();
    let mut avatar = None;
    while let Some(field) = form.next_field().await.map_err(invalid)? {
        match (field.name(), field.file_name()) {
            (Some("user[avatar]"), Some(filename)) if !filename.is_empty() => {
                if avatar.is_some() {
                    return Err(WebError(StatusCode::BAD_REQUEST, "Expected one avatar"));
                }
                avatar = Some(field.bytes().await.map_err(invalid)?);
            }
            (Some(name), None) => {
                let name = name.to_owned();
                fields.insert(
                    name,
                    field.text().await.map_err(invalid)?.replace("\r\n", "\n"),
                );
            }
            _ => {}
        }
    }
    Ok((fields, avatar))
}

async fn update(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    // The checked Rails checkbox follows its hidden unchecked value.
    let (mut fields, avatar) = form_fields(&app, request).await?;
    let avatar_changed = avatar.is_some();
    let wants_json = headers
        .get(header::ACCEPT)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| {
            value
                .split(',')
                .any(|mime| mime.split(';').next().unwrap_or_default().trim() == "application/json")
        });
    let redirect = !wants_json && browser_session_digest(&headers).is_some();
    let (actor, digest) = if avatar_changed
        || ["user[public_email]", "user[email]", "user[commit_email]"]
            .iter()
            .any(|key| fields.contains_key(*key))
        || fields.keys().any(|key| key.starts_with("user[status]["))
    {
        authenticate_browser(&app.db, &headers).await?
    } else {
        authenticated_token(&app.db, &headers).await?
    };
    if method == Method::POST
        && !fields
            .get("_method")
            .is_some_and(|value| value.eq_ignore_ascii_case("put"))
    {
        return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Expected PUT"));
    }
    let update = parse(&mut fields).and_then(|mut update| {
        update.avatar = avatar.map(Avatar::parse).transpose()?;
        Ok(update)
    });
    let result = match update {
        Ok(update) => match save(
            &app,
            &actor,
            &digest,
            update,
            fields.remove("user[email]"),
            fields
                .remove("user[validation_password]")
                .unwrap_or_default(),
            redirect,
        )
        .await
        {
            Ok(()) => Ok(SAVED),
            Err(WebError(StatusCode::UNPROCESSABLE_ENTITY, message)) => Err(message.into()),
            Err(error) => return Err(error),
        },
        Err(error) => Err(error),
    };
    if wants_json {
        let data = match result {
            Ok(message) if avatar_changed => json!({"message": message, "avatar_changed": true}),
            Ok(message) => json!({"message": message}),
            Err(message) => json!({"status": "error", "message": message}),
        };
        return Ok(([(header::CACHE_CONTROL, "no-store")], Json(data)).into_response());
    }

    let notice = match &result {
        Ok(message) => (false, *message),
        Err(message) => (true, message.as_str()),
    };
    if redirect {
        if notice.0 {
            let mut connection = app.db.acquire().await.map_err(internal)?;
            set_flash(&mut connection, &actor, &digest, PATH, notice).await?;
        }
        return Ok((
            StatusCode::FOUND,
            [
                (header::LOCATION, PATH),
                (header::CACHE_CONTROL, "no-store"),
            ],
        )
            .into_response());
    }
    page(&app, &headers, &actor, Some(notice)).await
}

async fn save(
    app: &App,
    actor: &str,
    digest: &[u8; 32],
    update: ProfileUpdate,
    email: Option<String>,
    password: String,
    redirect: bool,
) -> WebResult<()> {
    let primary_change = match email {
        Some(email) => primary_email::Change::prepare(&app.db, actor, email, password).await?,
        None => None,
    };
    let mut details = serde_json::to_value(update.profile).map_err(internal)?;
    let fields = details
        .as_object_mut()
        .expect("Profile serializes as an object");
    fields.retain(|_, value| !value.is_null());
    let details: Option<Value> = (!fields.is_empty()).then_some(details);

    let mut tx = app.db.begin().await.map_err(internal)?;
    if let Some(change) = &primary_change {
        change.lock(&mut tx, actor).await?;
    }
    // Acquire the write lock before lock_token takes its account share lock.
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR NO KEY UPDATE")
        .bind(actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    lock_token(&mut tx, actor, digest).await?;
    let mail = match primary_change {
        Some(change) => change.apply(&mut tx, actor).await?,
        None => None,
    };
    if let Some(email) = update.commit_email {
        let changed = sqlx::query(
            "UPDATE accounts SET
            use_primary_commit_email=$2<>'_private',
            selected_commit_email=CASE WHEN $2 NOT IN ('','_private') THEN $2 END
            WHERE username=$1 AND ($2 IN ('','_private') OR forge_verified_email($1,$2))",
        )
        .bind(actor)
        .bind(email)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
        if changed.rows_affected() == 0 {
            return Err(WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Commit email must be an email you have verified",
            ));
        }
    }
    let updated = sqlx::query(
        "UPDATE accounts SET display_name=coalesce($2,display_name),
            profile_details=CASE WHEN $3::jsonb IS NULL THEN profile_details
                ELSE coalesce(profile_details,'{}'::jsonb) || $3 END,
            public_email=coalesce($4,public_email)
         WHERE username=$1 AND ($4::text IS NULL OR $4='' OR forge_verified_email($1,$4))",
    )
    .bind(actor)
    .bind(update.name)
    .bind(details.map(SqlJson))
    .bind(update.public_email)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if updated.rows_affected() == 0 {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Public email must be an email you have verified",
        ));
    }
    if let Some(status) = update.status {
        status.apply(&mut tx, actor).await?;
    }
    if let Some(avatar) = update.avatar {
        sqlx::query("INSERT INTO account_avatars(username,content_type,content) VALUES($1,$2,$3)
                     ON CONFLICT(username) DO UPDATE SET content_type=EXCLUDED.content_type,content=EXCLUDED.content")
            .bind(actor)
            .bind(avatar.content_type)
            .bind(avatar.content.as_ref())
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    if redirect {
        set_flash(&mut tx, actor, digest, PATH, (false, SAVED)).await?;
    }
    tx.commit().await.map_err(internal)?;
    if let Some(mail) = mail {
        mail.send(app.clone());
    }
    Ok(())
}

async fn take_flash(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    path: &str,
) -> WebResult<Option<(bool, String)>> {
    let Some(digest) = browser_session_digest(headers) else {
        return Ok(None);
    };
    let value = sqlx::query_scalar::<_, SqlJson<(bool, String)>>(
        "WITH pending AS (
            SELECT profile_flash FROM browser_sessions
            WHERE digest=$1 AND username=$2 AND expires_at>statement_timestamp()
              AND profile_flash IS NOT NULL AND coalesce(profile_flash->>2,$4)=$3 FOR UPDATE
         )
         UPDATE browser_sessions SET profile_flash=NULL FROM pending
         WHERE digest=$1 RETURNING jsonb_build_array(pending.profile_flash->0,pending.profile_flash->1)",
    )
    .bind(digest.as_slice())
    .bind(actor)
    .bind(path)
    .bind(PATH)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    Ok(value.map(|SqlJson(notice)| notice))
}

async fn set_flash(
    db: &mut PgConnection,
    actor: &str,
    digest: &[u8; 32],
    path: &str,
    notice: (bool, &str),
) -> WebResult<()> {
    sqlx::query(
        "UPDATE browser_sessions SET profile_flash=$3
         WHERE digest=$1 AND username=$2 AND expires_at>statement_timestamp()",
    )
    .bind(digest.as_slice())
    .bind(actor)
    .bind(SqlJson((notice.0, notice.1, path)))
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn remove_avatar(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (actor, digest) = authenticate_browser(&app.db, &headers).await?;
    if method == Method::POST {
        let (fields, _) = form_fields(&app, request).await?;
        if !fields
            .get("_method")
            .is_some_and(|value| value.eq_ignore_ascii_case("delete"))
        {
            return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Expected DELETE"));
        }
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &actor, &digest).await?;
    sqlx::query("DELETE FROM account_avatars WHERE username=$1")
        .bind(&actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(settings_redirect(PATH))
}

fn settings_redirect(path: &'static str) -> Response {
    (
        StatusCode::FOUND,
        [
            (header::LOCATION, path),
            (header::CACHE_CONTROL, "no-store"),
        ],
    )
        .into_response()
}

fn email_options(account: &Account, selected: Option<&str>) -> String {
    account
        .verified_emails
        .iter()
        .map(|email| {
            let selected = if Some(email.as_str()) == selected {
                " selected"
            } else {
                ""
            };
            let email = escape(email);
            format!(r#"<option value="{email}"{selected}>{email}</option>"#)
        })
        .collect()
}

fn email_fields(headers: &HeaderMap, account: &Account) -> String {
    if !has_browser_authorization(headers) {
        return String::new();
    }
    let pending = account
        .pending_primary_email
        .as_deref()
        .map_or_else(String::new, |email| {
            format!(
                r#"<p class="form-text" role="status">Confirmation pending for {}.</p>"#,
                escape(email)
            )
        });
    format!(
        include_str!("../web/settings/profile_email_fields.html"),
        email = escape(account.primary_email.as_deref().unwrap_or_default()),
        pending = pending,
        public_email = format_args!(
            include_str!("../web/settings/profile_public_email.html"),
            options = email_options(account, account.public_email.as_deref()),
        ),
        commit_options = email_options(account, account.commit_email.as_deref()),
        private_selected = if account.commit_email.is_none() {
            " selected"
        } else {
            ""
        },
    )
}

async fn update_notifications(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (actor, digest) = authenticate_browser(&app.db, &headers).await?;
    let (fields, _) = form_fields(&app, request).await?;
    if method == Method::POST
        && fields
            .get("_method")
            .is_none_or(|value| !value.eq_ignore_ascii_case("put"))
    {
        return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Expected PUT"));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &actor, &digest).await?;
    if let Some(email) = fields.get("user[notification_email]")
        && !crate::v4::notification_settings::save_address(&mut tx, &actor, email.trim()).await?
    {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Notification email must be an email you have verified",
        ));
    }
    if let Some(own) = fields.get("user[notified_of_own_activity]") {
        let enabled = match own.as_str() {
            "1" | "true" => true,
            "0" | "false" => false,
            _ => {
                return Err(WebError(
                    StatusCode::UNPROCESSABLE_ENTITY,
                    "Invalid notification preference",
                ));
            }
        };
        sqlx::query("UPDATE accounts SET notified_of_own_activity=$2 WHERE username=$1")
            .bind(&actor)
            .bind(enabled)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    finish_notifications(tx, &actor, &digest, "Notification settings saved").await
}

async fn update_group_notifications(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(group): Path<String>,
    request: Request,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (actor, digest) = authenticate_browser(&app.db, &headers).await?;
    let group = if uri.path().starts_with("/-/profile/groups/") {
        group.strip_suffix("/notifications").ok_or_else(missing)?
    } else {
        &group
    };
    let (fields, _) = form_fields(&app, request).await?;
    if method == Method::POST
        && fields
            .get("_method")
            .is_none_or(|value| !value.eq_ignore_ascii_case("put"))
    {
        return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Expected PUT"));
    }
    let address = fields
        .get("notification_setting[notification_email]")
        .ok_or(WebError(StatusCode::BAD_REQUEST, "Email is required"))?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &actor, &digest).await?;
    let Some(name) = crate::v4::notification_settings::save_group_address(
        &mut tx,
        &actor,
        group,
        address.trim(),
    )
    .await?
    else {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Notification email must be an email you have verified",
        ));
    };
    finish_notifications(
        tx,
        &actor,
        &digest,
        &format!("Notification settings for {name} saved"),
    )
    .await
}

async fn finish_notifications(
    mut tx: sqlx::Transaction<'_, sqlx::Postgres>,
    actor: &str,
    digest: &[u8; 32],
    message: &str,
) -> WebResult<Response> {
    set_flash(&mut tx, actor, digest, NOTIFICATIONS, (false, message)).await?;
    tx.commit().await.map_err(internal)?;
    Ok(settings_redirect(NOTIFICATIONS))
}

async fn page(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    notice: Option<(bool, &str)>,
) -> WebResult<Response> {
    let account = load(app, actor).await?;
    let browser = has_browser_authorization(headers);
    let status = crate::v4::user_status::read(app, actor).await?;
    let email_fields = email_fields(headers, &account);
    let empty_profile = Profile::default();
    let profile = account
        .profile_details
        .as_ref()
        .map_or(&empty_profile, |details| &details.0);
    let text = |value: &Option<String>| escape(value.as_deref().unwrap_or_default());
    let notice = notice.map_or_else(String::new, |(error, message)| stock::flash(error, message));
    let (avatar_controls, avatar_crop) = stock::avatar_controls(app, browser, account.has_avatar);
    let content = format!(
        include_str!("../web/settings/profile.html"),
        avatar_url = if account.has_avatar {
            format!("/api/v4/users/{}/avatar", account.api_id)
        } else {
            "/assets/no_avatar-849f9c04a3a0d0cea2424ae97b27447dc64a7dbfae83c036c45b403392f0e8ba.png"
                .to_owned()
        },
        avatar_description = if account.has_avatar {
            "You can change your avatar here"
        } else {
            "You can upload your avatar here"
        },
        avatar_controls = avatar_controls,
        avatar_crop = avatar_crop,
        status_control = stock::status_fields(&status),
        full_name = escape(&account.name),
        id = account.api_id,
        pronouns = text(&profile.pronouns),
        pronunciation = text(&profile.pronunciation),
        email_fields = email_fields,
        timezone = text(&profile.timezone),
        timezones = stock::timezones(),
        private_contributions_checked = if profile.include_private_contributions == Some(true) {
            "checked"
        } else {
            ""
        },
        achievements_checked = if profile.achievements_enabled != Some(false) {
            "checked"
        } else {
            ""
        },
        website_url = text(&profile.website_url),
        location = text(&profile.location),
        job_title = text(&profile.job_title),
        company = text(&profile.organization),
        bio = text(&profile.bio),
        linkedin = text(&profile.linkedin),
        twitter = text(&profile.twitter),
        discord = text(&profile.discord),
        bluesky = text(&profile.bluesky),
        mastodon = text(&profile.mastodon),
        github = text(&profile.github),
        orcid = text(&profile.orcid),
        private_checked = if profile.private_profile == Some(true) {
            "checked"
        } else {
            ""
        },
    );
    stock::render(app, headers, actor, &content, &notice).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_clear_values_and_ignores_read_only_fields() {
        let mut fields = [
            ("user[id]", "42"),
            ("user[preferred_language]", "ru"),
            ("user[name]", "  Ada Lovelace  "),
            ("user[company]", ""),
            ("user[private_profile]", "0"),
            ("user[private_profile]", "1"),
        ]
        .into_iter()
        .map(|(key, value)| (key.into(), value.into()))
        .collect();
        let ProfileUpdate { name, profile, .. } = parse(&mut fields).unwrap();
        assert_eq!(name.as_deref(), Some("Ada Lovelace"));
        assert_eq!(profile.organization.as_deref(), Some(""));
        assert_eq!(profile.private_profile, Some(true));
        assert!(profile.preferred_language.is_none());
        assert!(profile.bio.is_none());
    }

    #[test]
    fn profile_status_preserves_an_unedited_expiry() {
        let mut absent = HashMap::new();
        assert!(matches!(parse_status(&mut absent), Ok(None)));

        let mut unchanged = HashMap::from([("user[status][message]".into(), "Busy".into())]);
        let mut cleared = unchanged.clone();
        cleared.insert("user[status][clear_status_after]".into(), String::new());
        assert!(matches!(
            parse_status(&mut unchanged),
            Ok(Some(StatusChange::Set {
                preserve_expiry: true,
                ..
            }))
        ));
        assert!(matches!(
            parse_status(&mut cleared),
            Ok(Some(StatusChange::Set {
                expiry: None,
                preserve_expiry: false,
                ..
            }))
        ));
    }

    #[test]
    fn validates_socials_and_profile_limits() {
        let mut fields = HashMap::from([
            ("user[discord]".into(), "12345678901234567".into()),
            (
                "user[bluesky]".into(),
                "did:plc:ewvi7nxzyoun6zhxrhs64oiz".into(),
            ),
            ("user[mastodon]".into(), "@ada@example.org".into()),
            ("user[orcid]".into(), "0000-0002-1825-0097".into()),
        ]);
        assert!(parse(&mut fields).is_ok());
        for (key, value) in [
            ("user[website_url]", "invalid.example".into()),
            ("user[discord]", "not-an-id".into()),
            ("user[bluesky]", "ada.bsky.social".into()),
            ("user[mastodon]", "@example.org".into()),
            ("user[orcid]", "0000-0002-1825-009".into()),
            ("user[pronunciation]", "é".repeat(256)),
        ] {
            assert!(parse(&mut HashMap::from([(key.into(), value)])).is_err());
        }
    }
}
