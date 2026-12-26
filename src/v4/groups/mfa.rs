use super::{Namespace, lock, lookup, require_owner};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::{authenticate_browser, lock_browser_account, redirect_to_login, same_origin},
    v4::bad_request,
    web::accepts_html,
};
use axum::{
    Form, Router,
    extract::{DefaultBodyLimit, FromRequest, Multipart, Path, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::post,
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, Utc};
use hmac::{Hmac, KeyInit, Mac};
use sha2_hmac::Sha256;
use sqlx::{PgConnection, PgPool};
use std::collections::HashMap;

const MAX_FORM_BYTES: usize = 32 * 1024;

pub(crate) fn settings_routes() -> Router<App> {
    Router::new()
        .route(
            "/{group}",
            post(update_root).patch(update_root).put(update_root),
        )
        .route(
            "/{owner}/{project}",
            post(update_nested).patch(update_nested).put(update_nested),
        )
        .layer(DefaultBodyLimit::max(MAX_FORM_BYTES))
}

pub(crate) struct MfaRequirement {
    pub(crate) grace_until: Option<DateTime<Utc>>,
}

pub(crate) async fn mfa_requirement(db: &PgPool, actor: &str) -> WebResult<Option<MfaRequirement>> {
    let row: Option<(Option<DateTime<Utc>>,)> = sqlx::query_as(
        "WITH membership AS (
            SELECT n.id,n.traversal_ids FROM group_members m
            JOIN namespaces n ON n.id=m.namespace_id
            WHERE m.username=$1 AND forge_membership_active(m.expires_at)
         ), policy AS (
            SELECT min(n.two_factor_grace_period) AS hours FROM namespaces n
            WHERE n.require_two_factor_authentication AND EXISTS (
                SELECT FROM membership m
                WHERE n.id=ANY(m.traversal_ids) OR m.id=ANY(n.traversal_ids)
            )
         )
         SELECT a.group_mfa_grace_started_at + make_interval(hours => least(policy.hours,48))
         FROM accounts a CROSS JOIN policy WHERE a.username=$1 AND policy.hours IS NOT NULL",
    )
    .bind(actor)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    Ok(row.map(|(grace_until,)| MfaRequirement { grace_until }))
}

pub(crate) async fn start_mfa_grace(db: &PgPool, actor: &str) -> WebResult<()> {
    sqlx::query(
        "UPDATE accounts SET group_mfa_grace_started_at=clock_timestamp()
         WHERE username=$1 AND group_mfa_grace_started_at IS NULL",
    )
    .bind(actor)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

pub(crate) async fn validate_parent(conn: &mut PgConnection, parent: i64) -> WebResult<()> {
    let allowed: bool = sqlx::query_scalar(
        "SELECT root.allow_mfa_for_subgroups FROM namespaces parent
         JOIN namespaces root ON root.id=parent.traversal_ids[1] WHERE parent.id=$1",
    )
    .bind(parent)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    if !allowed {
        return Err(bad_request(
            "require_two_factor_authentication is forbidden by a top-level group",
        ));
    }
    Ok(())
}

pub(super) fn validate_grace(hours: Option<i32>) -> WebResult<()> {
    if hours.is_some_and(|hours| hours < 0) {
        return Err(bad_request("Delay 2FA enforcement must be non-negative"));
    }
    Ok(())
}

fn form_mac(session: &[u8; 32], group: i64) -> Hmac<Sha256> {
    let mut mac = Hmac::new_from_slice(session).expect("HMAC key length");
    mac.update(b"forge group MFA settings\0");
    mac.update(&group.to_be_bytes());
    mac
}

pub(crate) async fn settings_page(
    app: &App,
    headers: &HeaderMap,
    uri: &axum::http::Uri,
    path: &str,
) -> WebResult<Response> {
    let (actor, session) = match authenticate_browser(&app.db, headers).await {
        Ok(auth) => auth,
        Err(WebError(StatusCode::UNAUTHORIZED, _)) if accepts_html(headers) => {
            return Ok(redirect_to_login(app, uri));
        }
        Err(err) => return Err(err),
    };
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let group = lookup(&mut conn, &actor, path, true).await?;
    if group.full_path != path {
        return Err(missing());
    }
    require_owner(&group).map_err(|_| missing())?;
    let can_set = if let Some(parent) = group.parent_id {
        match validate_parent(&mut conn, parent).await {
            Ok(()) => true,
            Err(WebError(StatusCode::BAD_REQUEST, _)) => false,
            Err(err) => return Err(err),
        }
    } else {
        true
    };
    let csrf = URL_SAFE_NO_PAD.encode(form_mac(&session, group.id).finalize().into_bytes());
    super::settings::page(app, &mut conn, headers, group, &csrf, can_set).await
}

async fn update_root(
    State(app): State<App>,
    Path(path): Path<String>,
    request: Request,
) -> WebResult<Response> {
    update(&app, &path, request).await
}

async fn update_nested(
    State(app): State<App>,
    Path((owner, path)): Path<(String, String)>,
    request: Request,
) -> WebResult<Response> {
    update(&app, &format!("{owner}/{path}"), request).await
}

async fn fields(app: &App, request: Request) -> WebResult<HashMap<String, String>> {
    let multipart = request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split(';').next())
        .is_some_and(|media| media.trim().eq_ignore_ascii_case("multipart/form-data"));
    if !multipart {
        let Form(values) = Form::<Vec<(String, String)>>::from_request(request, app)
            .await
            .map_err(|error| WebError(error.status(), "Invalid group settings form"))?;
        return Ok(values.into_iter().collect());
    }
    let mut form = Multipart::from_request(request, app)
        .await
        .map_err(|error| WebError(error.status(), "Invalid group settings form"))?;
    let mut values = HashMap::new();
    while let Some(field) = form
        .next_field()
        .await
        .map_err(|_| bad_request("Invalid group settings form"))?
    {
        if let Some(name) = field.name().map(str::to_owned)
            && field.file_name().is_none()
        {
            values.insert(
                name,
                field
                    .text()
                    .await
                    .map_err(|_| bad_request("Invalid group settings form"))?,
            );
        }
    }
    Ok(values)
}

async fn update(app: &App, path: &str, request: Request) -> WebResult<Response> {
    if !crate::namespaces::valid_path(path) {
        return Err(missing());
    }
    let headers = request.headers().clone();
    if !same_origin(app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (actor, session) = authenticate_browser(&app.db, &headers).await?;
    let post = request.method() == axum::http::Method::POST;
    let fields = fields(app, request).await?;
    let field = |key| fields.get(key).map(String::as_str);
    if post && !field("_method").is_some_and(|value| matches!(value, "patch" | "put" | "delete")) {
        return Err(WebError(
            StatusCode::METHOD_NOT_ALLOWED,
            "Expected PATCH, PUT or DELETE",
        ));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock(&mut tx).await?;
    let group = lookup(&mut tx, &actor, path, true).await?;
    if group.full_path != path {
        return Err(missing());
    }
    require_owner(&group).map_err(|_| missing())?;
    lock_browser_account(&mut tx, &actor, &session).await?;
    let token = field("authenticity_token").and_then(|token| URL_SAFE_NO_PAD.decode(token).ok());
    if !token.is_some_and(|token| form_mac(&session, group.id).verify_slice(&token).is_ok()) {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Invalid form authenticity token",
        ));
    }
    if field("_method") == Some("delete")
        || field("group[name]").is_some()
        || field("group[path]").is_some()
        || field("restore").is_some()
        || field("new_parent_group_id").is_some()
    {
        tx.commit().await.map_err(internal)?;
        return super::settings::apply(app, headers, group, &fields).await;
    }
    let project_level = field("group[project_creation_level]");
    let subgroup_level = field("group[subgroup_creation_level]");
    if project_level.is_some() || subgroup_level.is_some() {
        let project = match project_level {
            Some("0") => "noone",
            Some("1") => "maintainer",
            Some("2") => "developer",
            Some("4") => "owner",
            _ => return Err(bad_request("Unsupported project creation level")),
        };
        let subgroup = match subgroup_level {
            Some("0") => "owner",
            Some("1") => "maintainer",
            _ => return Err(bad_request("Unsupported subgroup creation level")),
        };
        sqlx::query("UPDATE namespaces SET project_creation_level=$2,subgroup_creation_level=$3,lfs_enabled=coalesce($4,lfs_enabled) WHERE id=$1")
            .bind(group.id).bind(project).bind(subgroup).bind(field("group[lfs_enabled]").map(|v|v=="1")).execute(&mut *tx).await.map_err(internal)?;
    }
    // A parent may disable editing the two-factor controls in this subgroup.
    // Saving creation permissions alone must preserve its existing MFA policy.
    if project_level.is_none() || field("group[two_factor_grace_period]").is_some() {
        let hours = field("group[two_factor_grace_period]")
            .and_then(|value| value.trim().parse::<i32>().ok())
            .ok_or_else(|| bad_request("Delay 2FA enforcement must be an integer"))?;
        validate_grace(Some(hours))?;
        let required = field("group[require_two_factor_authentication]") == Some("1");
        if required && let Some(parent) = group.parent_id {
            validate_parent(&mut tx, parent).await?;
        }
        let allow = field("group[allow_mfa_for_subgroups]")
            .filter(|_| group.parent_id.is_none())
            .map(|value| value == "1");
        change_policy(&mut tx, &group, required, hours, allow).await?;
    }
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::FOUND,
        [(
            header::LOCATION,
            format!("/groups/{}/-/edit#js-permissions-settings", group.full_path),
        )],
    )
        .into_response())
}

async fn change_policy(
    conn: &mut PgConnection,
    group: &Namespace,
    required: bool,
    hours: i32,
    allow: Option<bool>,
) -> WebResult<()> {
    sqlx::query(
        "UPDATE namespaces SET require_two_factor_authentication=$2,two_factor_grace_period=$3,
             allow_mfa_for_subgroups=coalesce($4,allow_mfa_for_subgroups) WHERE id=$1",
    )
    .bind(group.id)
    .bind(required)
    .bind(hours)
    .bind(allow)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    if allow == Some(false) && group.allow_mfa_for_subgroups {
        sqlx::query(
            "UPDATE namespaces SET require_two_factor_authentication=false
             WHERE id<>$1 AND traversal_ids @> ARRAY[$1] AND require_two_factor_authentication",
        )
        .bind(group.id)
        .execute(conn)
        .await
        .map_err(internal)?;
    }
    Ok(())
}
