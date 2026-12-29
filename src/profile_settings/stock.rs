use crate::{
    App,
    access::WebResult,
    web::{
        escape,
        stock_settings::{self, Body, PROFILE, SPRITE},
    },
};
use axum::{http::HeaderMap, response::Response};
use chrono::{Offset, Utc};
use serde_json::{Value, json};

const CROPPER_STYLE: &str = "/assets/lazy_bundles/cropper-ace23d4acfd06e21f41aee8a0dc434fdd7597117f8c0dc585956bcac13a8739e.css";
const CROPPER_MODAL: &str = "/assets/webpack/bootstrapModal.17ee9138.chunk.js";

pub(super) fn avatar_controls(app: &App, browser: bool, has_avatar: bool) -> (String, String) {
    if !browser
        || !app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(CROPPER_STYLE) && assets.contains(CROPPER_MODAL))
    {
        return (r#"<input type="file" id="user_avatar" name="user[avatar]" class="js-user-avatar-input hidden" disabled>"#.to_owned(), String::new());
    }
    let remove = if has_avatar {
        r#"<a class="gl-button btn btn-danger btn-secondary gl-mt-3" href="/-/profile/avatar" data-method="delete" rel="nofollow" data-confirm="Avatar will be removed. Are you sure?">Remove avatar</a>"#
    } else {
        ""
    };
    (
        format!(
            include_str!("../../web/settings/profile_stock_avatar.html"),
            remove = remove
        ),
        format!(
            include_str!("../../web/settings/profile_stock_avatar_crop.html"),
            cropper_style = CROPPER_STYLE,
            icons = SPRITE
        ),
    )
}

pub(super) fn timezones() -> String {
    let now = Utc::now();
    let mut zones = chrono_tz::TZ_VARIANTS.map(|zone| {
        let offset = now.with_timezone(&zone).offset().fix().local_minus_utc();
        (offset, zone.name())
    });
    zones.sort_unstable();
    let mut options = vec![json!({"identifier":"", "name":"Default time zone", "offset":0})];
    options.extend(zones.into_iter().map(|(offset, id)| {
        let name = id.replace('_', " ");
        json!({"identifier":id, "name":name, "offset":offset})
    }));
    escape(&Value::Array(options).to_string())
}

pub(super) fn status_fields(status: &Value) -> String {
    [
        ("emoji", "emoji", "emoji"),
        ("message", "message", "message"),
        ("availability", "availability", "availability"),
        ("clear_status_after", "clearStatusAfter", "clear_status_at"),
    ]
    .into_iter()
    .map(|(field, js_name, key)| {
        let value = escape(status[key].as_str().unwrap_or_default());
        format!(r#"<input type="hidden" name="user[status][{field}]" data-js-name="{js_name}" value="{value}">"#)
    })
    .collect()
}

pub(super) fn flash(error: bool, message: &str) -> String {
    let (variant, icon, key) = if error {
        ("danger", "error", "alert")
    } else {
        ("info", "information-o", "notice")
    };
    let message = escape(message);
    format!(
        r#"<div class="gl-alert gl-alert-{variant} flash-{key}" data-testid="alert-{variant}" role="alert">
  <div class="gl-alert-icon-container"><svg class="gl-alert-icon s16" aria-hidden="true"><use href="{SPRITE}#{icon}"></use></svg></div>
  <button type="button" class="btn btn-default btn-sm gl-button btn-default-tertiary btn-icon js-close gl-dismiss-btn" aria-label="Dismiss"><svg class="s16" aria-hidden="true"><use href="{SPRITE}#close"></use></svg></button>
  <div class="gl-alert-content" role="alert"><div class="gl-alert-body">{message}</div></div></div>"#
    )
}

pub(super) async fn render(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    content: &str,
    notice: &str,
) -> WebResult<Response> {
    stock_settings::render(
        app,
        headers,
        actor,
        PROFILE,
        Body {
            notice,
            ..Body::html(content)
        },
    )
    .await
}
